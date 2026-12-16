# SPDX-FileCopyrightText: (c) TagStudio Contributors
# SPDX-License-Identifier: GPL-3.0-only

import sqlite3
from collections.abc import Callable
from contextlib import closing
from functools import partial
from pathlib import Path, PurePath
from queue import Empty, Queue
from threading import Event, Thread
from time import monotonic
from typing import TYPE_CHECKING, override
from zipfile import BadZipFile

import structlog
from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QFocusEvent
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QGridLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QPushButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from tagstudio.core.library.alchemy.constants import SQL_FILENAME
from tagstudio.core.library.management import load_management
from tagstudio.core.library.registry import (
    LibraryCleanupPendingError,
    LibraryRecoveryError,
    LibraryRegistryError,
    ResourceOverlapError,
)
from tagstudio.core.library.storage import StorageUsage, read_storage_usage
from tagstudio.core.library.transfer import (
    LegacySource,
    MusePackageInfo,
    ResourceMismatchError,
    ResourceScanError,
    backup_user_data,
    export_legacy,
    export_muse,
    import_legacy,
    import_muse,
    inspect_legacy,
    prepare_user_data_restore,
    read_muse_package_info,
    retire_legacy,
)
from tagstudio.i18n.translations import Translations
from tagstudio.qt.controllers.library_storage import (
    ClearOption,
    LibraryStorageDialog,
    clear_storage,
    format_storage_size,
    plan_storage,
)
from tagstudio.qt.controllers.loading_progress import LoadingProgress, LoadingStep
from tagstudio.qt.utils.thumbnail_queue import wait_for_thumbnail_jobs
from tagstudio.qt.window_sizing import fit_header_text

if TYPE_CHECKING:
    from tagstudio.core.library.registry import LibraryRecord
    from tagstudio.qt.qt_driver import QtDriver

_LIBRARY_WORK_TIMEOUT = 15.0
logger = structlog.get_logger(__name__)


def _(name: str) -> str:
    return Translations[f"managed.{name}"]


def fmt(key: str, /, **kwargs: object) -> str:
    return Translations.format(f"managed.{key}", **kwargs)


def directory(parent: QWidget, title: str, start: Path | None = None) -> Path | None:
    choice = QFileDialog.getExistingDirectory(
        parent, title, str(start or Path.home()), QFileDialog.Option.ShowDirsOnly
    )
    return Path(choice) if choice else None


def question(parent: QWidget, title: str, detail: str, accept: str) -> bool:
    dialog = QMessageBox(QMessageBox.Icon.Warning, title, detail, parent=parent)
    dialog.setTextFormat(Qt.TextFormat.PlainText)
    confirm = dialog.addButton(accept, QMessageBox.ButtonRole.AcceptRole)
    cancel = dialog.addButton(QMessageBox.StandardButton.Cancel)
    dialog.setDefaultButton(cancel)
    dialog.setEscapeButton(cancel)
    dialog.exec()
    return dialog.clickedButton() is confirm


def notice(parent: QWidget, title: str, text: str, *, error: bool = False) -> None:
    dialog = QMessageBox(
        QMessageBox.Icon.Warning if error else QMessageBox.Icon.Information,
        title,
        text,
        QMessageBox.StandardButton.Ok,
        parent,
    )
    dialog.setTextFormat(Qt.TextFormat.PlainText)
    dialog.exec()


class _LibraryNameField(QLineEdit):
    def __init__(self, value: str, parent: QWidget, *, cursor_at_start: bool = False) -> None:
        super().__init__(value, parent)
        self._cursor_at_start = cursor_at_start
        self._first_focus = True
        self._place_cursor()

    def _place_cursor(self) -> None:
        self.deselect()
        if self._cursor_at_start:
            self.home(False)  # noqa: FBT003
        else:
            self.end(False)  # noqa: FBT003

    @override
    def focusInEvent(self, event: QFocusEvent) -> None:
        super().focusInEvent(event)
        if self._first_focus:
            self._first_focus = False
            self._place_cursor()


class LibraryNameDialog(QDialog):
    def __init__(
        self,
        parent: QWidget,
        resource: PurePath,
        current: str | None = None,
        *,
        creating: bool = True,
        initial_name: str | None = None,
    ) -> None:
        super().__init__(parent)
        self.setProperty("tagstudioWindow", "true")
        self.setWindowTitle(_("rename") if current is not None else _("name"))
        self.setMinimumWidth(390)
        # QLabel cannot wrap a single unbroken directory component. Keep long paths
        # selectable and scrollable without forcing the dialog beyond the screen.
        path_text = str(resource)
        title: QLineEdit | QLabel
        if self.fontMetrics().horizontalAdvance(path_text) > self.minimumWidth() - 40:
            title = QLineEdit(path_text, self)
            title.setReadOnly(True)
            title.setCursorPosition(0)
        else:
            title = QLabel(path_text, self)
            title.setTextFormat(Qt.TextFormat.PlainText)
            title.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            title.setWordWrap(True)
        value = current if current is not None else initial_name
        self._creation_prefill: str | None = None
        if value is None and creating:
            folder_name = resource.name or resource.drive.rsplit("\\", 1)[-1].removesuffix(":")
            value = self._creation_prefill = f"{folder_name or _('name')} "
        self.name = _LibraryNameField(
            value if value is not None else f" {resource.name}", self, cursor_at_start=value is None
        )
        self.name.setAccessibleName(_("name"))
        self.name.setFocus()
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel, self
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout = QVBoxLayout(self)
        layout.addWidget(title)
        layout.addWidget(self.name)
        layout.addWidget(buttons)

    def requested_name(self) -> str:
        value = self.name.text()
        # Only consume the convenience space from an unchanged creation default.
        return value.removesuffix(" ") if value == self._creation_prefill else value


class _ProgressDialog(QDialog):
    @override
    def reject(self) -> None:
        """Allow the current on-disk operation to finish before closing."""


def _task[T](
    parent: QWidget, title: str, action: Callable[[], T], *,
    scan_updates: Queue[int] | None = None,
) -> T:
    """Bring existing progress styling to a modal while a disk operation runs."""
    dialog = _ProgressDialog(parent)
    dialog.setProperty("tagstudioWindow", "true")
    dialog.setWindowTitle(title)
    dialog.setWindowFlag(Qt.WindowType.WindowCloseButtonHint, on=False)
    dialog.setMinimumWidth(430)
    layout = QVBoxLayout(dialog)
    progress = LoadingProgress(dialog)
    layout.addWidget(progress)
    token = object()
    progress.begin(token, LoadingStep(title))
    result: Queue[tuple[bool, object]] = Queue()
    collected: list[tuple[bool, object]] = []

    def worker() -> None:
        try:
            result.put((True, action()))
        except BaseException as error:
            result.put((False, error))

    def poll() -> None:
        if scan_updates is not None:
            count = None
            try:
                while True:
                    count = scan_updates.get_nowait()
            except Empty:
                if count is not None:
                    progress.report(token, LoadingStep(fmt("import_files_read", count=count)))
        try:
            collected.append(result.get_nowait())
        except Empty:
            return
        progress.finish(token)
        dialog.accept()

    timer = QTimer(dialog)
    timer.timeout.connect(poll)
    timer.start(30)
    thread = Thread(target=worker, name="MUSE library management")
    thread.start()
    dialog.exec()
    if not collected:
        try:
            collected.append(result.get_nowait())
        except Empty as error:
            # On application shutdown the non-daemon worker can finish its disk transaction.
            raise LibraryRegistryError(
                "task_wait_interrupted", "The library operation's result is not available yet."
            ) from error
    success, value = collected[0]
    if not success:
        assert isinstance(value, BaseException)
        if not isinstance(value, Exception):
            raise LibraryRegistryError(
                "task_wait_interrupted", "The library operation stopped before reporting a result."
            ) from value
        raise value
    return value  # pyright: ignore[reportReturnType]


class ManagedLibraries:
    def __init__(self, driver: QtDriver) -> None:
        self.driver = driver
        self.registry = driver.library_registry

    @property
    def parent(self) -> QWidget:
        return self.driver.main_window

    def show(self) -> None:
        self.retry_deletions()
        LibraryManagerDialog(self).exec()

    def retry_deletions(self) -> None:
        try:
            if self.registry.has_pending_deletions():
                pending = self._run(_("delete_recovering"), self.registry.retry_pending_deletions)
                if pending:
                    raise LibraryCleanupPendingError(pending)
        except (OSError, ValueError, RuntimeError) as error:
            self._error(error)

    def _run[T](self, title: str, action: Callable[[], T]) -> T:
        return _task(self.parent, title, action)

    def show_storage(
        self, record: LibraryRecord, parent: QWidget, *, manage: bool,
        refresh: Callable[[], None],
    ) -> None:
        driver = self.driver
        if driver.cache_maintenance_active:
            raise LibraryRegistryError("busy", "A cache operation is still active.")
        active = (
            driver.lib if driver.lib.library_dir == record.resource_root
            and driver.lib.management_dir == self.registry.management_dir(record)
            else None
        )
        plan = _task(
            parent, _("storage_calculating"),
            partial(plan_storage, self.registry, record, active, manage=manage),
        )
        dialog = LibraryStorageDialog(parent, record.name, plan, manage=manage)
        accepted = dialog.exec() == QDialog.DialogCode.Accepted
        options = dialog.selected_options()
        dialog.deleteLater()
        if not accepted or not options:
            return
        size = format_storage_size(plan.estimated_bytes(options))
        detail = fmt("storage_confirm", name=record.name, size=size)
        if ClearOption.HIDDEN_COVERS in options:
            detail += "\n\n" + _("storage_cover_warning")
        if not question(parent, _("storage_clean"), detail, _("storage_clean")):
            return
        cache = driver.cache_manager if active is not None else None

        def done(failures: int) -> None:
            if active is not None:
                driver.main_window.thumb_layout.refresh_file_icons()
            refresh()
            notice(
                parent, _("storage_manage"),
                fmt("storage_partial", count=failures) if failures else _("storage_done"),
                error=bool(failures),
            )

        driver.run_cache_maintenance(
            _("storage_cleaning"),
            partial(clear_storage, self.registry, record, plan, options, active, cache),
            done,
            pause_previews=active is not None,
            failed=self._error,
        )

    def _error(self, error: Exception) -> None:
        logger.warning("Library management operation failed", exc_info=error)
        if isinstance(error, LibraryRegistryError):
            detail = fmt(error.key, **error.details)
        elif isinstance(error, PermissionError) or getattr(error, "winerror", None) in (32, 33):
            detail = _("error_permission")
        elif isinstance(error, FileNotFoundError):
            detail = _("error_missing")
        elif isinstance(error, sqlite3.Error):
            detail = _("error_database")
        else:
            detail = _("error_unknown")
        notice(self.parent, _("error"), fmt("failure_detail", error=detail), error=True)

    def _with_overlap_confirmation[T](
        self, title: str, action: Callable[..., T], *, scan_updates: Queue[int] | None = None
    ) -> T | None:
        def run(operation: Callable[[], T]) -> T:
            if scan_updates is None:
                return self._run(title, operation)
            return _task(self.parent, title, operation, scan_updates=scan_updates)

        try:
            return run(action)
        except ResourceOverlapError as error:
            if not question(
                self.parent, _("overlap_title"), fmt(error.key, **error.details), title
            ):
                return None
            return run(partial(action, allow_overlap=True))

    def open_resource(self, root: Path, *, allow_new: bool = True) -> bool:
        """Resolve an existing association before inspecting any legacy management data."""

        def inspect_resource() -> tuple[LibraryRecord | None, LegacySource, bool]:
            record = self.registry.find_by_root(root, include_disconnected=True)
            if record is not None:
                return record, LegacySource.NONE, False
            if not root.is_dir():
                raise FileNotFoundError(root)
            kind = inspect_legacy(root)
            unavailable = (
                allow_new
                and kind is LegacySource.NONE
                and any(
                    not self.registry.is_accessible(candidate)
                    for candidate in self.registry.records(include_disconnected=False)
                )
            )
            return None, kind, unavailable

        try:
            registered, kind, unavailable = self._run(_("checking_resources"), inspect_resource)
            if registered is not None:
                if not registered.connected:
                    if not question(
                        self.parent,
                        _("relink"),
                        fmt("relink_detail", name=registered.name),
                        _("relink"),
                    ):
                        return False
                    registered = self._run(
                        _("relink"), partial(self.registry.relink, registered.id)
                    )
                self.driver.open_managed_library(registered)
                return True
            if kind is LegacySource.NONE:
                if not allow_new:
                    raise FileNotFoundError(root / ".TagStudio")
                if unavailable and question(
                    self.parent, _("relocate"), _("consider_relocation"), _("manage")
                ):
                    self.show()
                    return False
                return self._add(root, migrate=False)
            if kind is LegacySource.INVALID:
                if not allow_new:
                    notice(self.parent, _("error"), _("legacy_invalid"), error=True)
                    return False
                if not question(self.parent, _("legacy"), _("legacy_invalid"), _("create")):
                    return False
                return self._add(root, migrate=False)
            choices = QMessageBox(
                QMessageBox.Icon.Question,
                _("legacy"),
                _(f"legacy_{kind.value}"),
                parent=self.parent,
            )
            choices.setTextFormat(Qt.TextFormat.PlainText)
            choices.setInformativeText(str(root / ".TagStudio"))
            convert = choices.addButton(_("import_legacy"), QMessageBox.ButtonRole.AcceptRole)
            fresh = (
                choices.addButton(_("create"), QMessageBox.ButtonRole.ActionRole)
                if allow_new
                else None
            )
            cancel = choices.addButton(QMessageBox.StandardButton.Cancel)
            choices.setDefaultButton(cancel)
            choices.setEscapeButton(cancel)
            choices.exec()
            if choices.clickedButton() is convert:
                return self._add(
                    root, migrate=True, original_upstream=kind is LegacySource.TAGSTUDIO
                )
            if fresh is not None and choices.clickedButton() is fresh:
                return self._add(root, migrate=False)
        except (OSError, ValueError, sqlite3.Error) as error:
            self._error(error)
        return False

    def _add(self, root: Path, *, migrate: bool, original_upstream: bool = False) -> bool:
        name = LibraryNameDialog(self.parent, root, creating=not migrate)
        while name.exec() == QDialog.DialogCode.Accepted:
            operation = _("import_legacy") if migrate else _("create")
            try:
                requested = name.requested_name()
                action = (
                    partial(import_legacy, self.registry, root, requested)
                    if migrate
                    else partial(self.registry.create, requested, root)
                )
                record = self._with_overlap_confirmation(operation, action)
            except (ValueError, OSError, sqlite3.Error) as error:
                self._error(error)
                continue
            if record is None:
                return False
            if migrate:
                if original_upstream and question(
                    self.parent,
                    _("legacy"),
                    fmt("retire_legacy_detail", folder=root / ".TagStudio"),
                    _("retire_legacy"),
                ):
                    try:
                        retained = self._run(
                            _("retire_legacy"), partial(retire_legacy, self.registry, record)
                        )
                        notice(self.parent, _("legacy"), fmt("saved", location=retained))
                    except (ValueError, OSError, sqlite3.Error) as error:
                        self._error(error)
                else:
                    notice(self.parent, _("import_legacy"), _("legacy_preserved"))
            self.driver.open_managed_library(record)
            return True
        return False

    def _quiesce(self, record: LibraryRecord | None = None) -> bool:
        if self.driver.cache_maintenance_active:
            raise LibraryRegistryError("busy", "A cache operation is still active.")
        if self.driver.library_load_active:
            raise LibraryRegistryError("busy_opening", "A library is still opening.")
        current = self.driver.lib.library_dir
        target = record.resource_root if record is not None else None
        was_open = current is not None and (target is None or current == target)
        workers, caches = self.driver.library_workers_for_management(target, close_current=was_open)
        if not (was_open or workers or caches):
            return False

        def wait_for_library_work() -> bool:
            deadline = monotonic() + _LIBRARY_WORK_TIMEOUT
            for worker in workers:
                worker.join(max(0, deadline - monotonic()))
                if worker.is_alive():
                    return False
            for cache in caches:
                if not cache.wait_until_idle(max(0, deadline - monotonic())):
                    return False
            return not was_open or all(
                wait_for_thumbnail_jobs(queue, max(0, deadline - monotonic()))
                for queue in (
                    self.driver.thumb_cache_queue,
                    self.driver.thumb_shell_queue,
                    self.driver.thumb_job_queue,
                )
            )

        if not self._run(_("waiting_for_library"), wait_for_library_work):
            raise LibraryRegistryError(
                "library_work_timeout", "Library background work has not yet finished."
            )
        return was_open

    def rename(self, record: LibraryRecord) -> None:
        dialog = LibraryNameDialog(self.parent, record.resource_root, record.name)
        while dialog.exec() == QDialog.DialogCode.Accepted:
            was_open = self._quiesce(record)
            try:
                requested = dialog.name.text()
                renamed = self._run(
                    _("rename"), partial(self.registry.rename, record.id, requested)
                )
            except (OSError, ValueError, sqlite3.Error) as error:
                self._error(error)
                if was_open:
                    self.driver.open_managed_library(record)
                continue
            if was_open:
                self.driver.open_managed_library(renamed)
            break

    def relocate(self, record: LibraryRecord) -> None:
        root = directory(self.parent, _("relocate"))
        if root is None:
            return
        result = self._run(
            _("relocate"), lambda: self.registry.validate_relocation(record.id, root)
        )
        summary = fmt(
            "relocate_detail",
            total=result.total,
            matched=result.matched,
            missing=result.missing,
            unsafe=result.unsafe,
            folder=root,
        )
        if not question(self.parent, _("relocate"), summary, _("relocate")):
            return
        was_open = self._quiesce(record)
        try:
            relocated = self._run(
                _("relocate"), lambda: self.registry.relocate(record.id, root, confirmed=True)
            )
        except Exception:
            if was_open:
                self.driver.open_managed_library(record)
            raise
        if was_open or relocated.connected:
            self.driver.open_managed_library(relocated)

    def open_record(self, record: LibraryRecord) -> bool:
        if not record.connected:
            if not question(
                self.parent, _("relink"), fmt("relink_detail", name=record.name), _("relink")
            ):
                return False
            record = self._run(_("relink"), partial(self.registry.relink, record.id))
        if not self._run(_("checking_resources"), partial(self.registry.is_accessible, record)):
            self.relocate(record)
            return False
        self.driver.open_managed_library(record)
        return True

    def disconnect(self, record: LibraryRecord) -> None:
        if question(
            self.parent,
            _("disconnect"),
            fmt("disconnect_detail", name=record.name),
            _("disconnect"),
        ):
            was_open = self._quiesce(record)
            try:
                self._run(_("disconnect"), partial(self.registry.disconnect, record.id))
            except Exception:
                if was_open:
                    self.driver.open_managed_library(record)
                raise

    def delete(self, record: LibraryRecord) -> None:
        folder = self.registry.management_dir(record)
        detail = fmt(
            "delete_detail",
            name=record.name,
            folder=folder,
            preserved=self.registry.preserved_files_dir(record),
        )
        if not question(self.parent, _("delete"), detail, _("delete")):
            return
        was_open = self._quiesce(record)
        try:
            self._run(
                _("delete"),
                partial(self.registry.remove, record.id, confirmed=True, expected=record),
            )
        except Exception as error:
            cannot_reopen = isinstance(
                error, (LibraryRecoveryError, LibraryCleanupPendingError)
            ) or (
                isinstance(error, LibraryRegistryError)
                and error.key in {"delete_changed", "task_wait_interrupted"}
            )
            if was_open and not cannot_reopen:
                self.driver.open_managed_library(record)
            raise
        notice(self.parent, _("delete"), fmt("delete_success", name=record.name))

    def export(
        self, record: LibraryRecord, *, upstream: bool = False, backup: bool = False
    ) -> None:
        if upstream:
            destination = record.resource_root / ".TagStudio"
            detail = fmt("export_legacy_detail", folder=destination)
            rules, _filters = load_management(
                record.resource_root, management_dir=self.registry.management_dir(record)
            )
            if rules.mode == "white" and rules.white_folders:
                detail += "\n\n" + _("export_legacy_whitelist_folders")
            if not question(
                self.parent,
                _("export_legacy"),
                detail,
                _("export_legacy"),
            ):
                return
            replacing = destination.exists()
            if replacing and not question(
                self.parent,
                _("export_legacy"),
                fmt("replace_legacy", folder=destination),
                _("export_legacy"),
            ):
                return
            was_open = self._quiesce(record)
            try:
                saved = self._run(
                    _("export_legacy"),
                    lambda: export_legacy(self.registry, record, replace_existing=replacing),
                )
            finally:
                if was_open:
                    self.driver.open_managed_library(record)
            if saved is not None:
                notice(self.parent, _("export_legacy"), fmt("saved", location=saved))
        else:
            title = _("backup") if backup else _("export_muse")
            filename, _filter = QFileDialog.getSaveFileName(
                self.parent, title, str(Path.home() / f"{record.name}.muse.zip"), _("zip_filter")
            )
            if filename:
                cache = question(
                    self.parent, title, _("optional_thumbnails"), _("include_thumbnails")
                )
                was_open = self._quiesce(record)
                try:
                    self._run(
                        title,
                        lambda: export_muse(
                            self.registry, record, Path(filename), include_thumbnails=cache
                        ),
                    )
                finally:
                    if was_open:
                        self.driver.open_managed_library(record)

    def import_package(self) -> bool:
        file, _filter = QFileDialog.getOpenFileName(
            self.parent, _("import_muse"), str(Path.home()), _("zip_filter")
        )
        if not file:
            return False
        package = Path(file)

        def check_package() -> tuple[MusePackageInfo, LibraryRecord | None, Path | None]:
            info = read_muse_package_info(package)
            return info, self.registry.get(info.library_id), info.accessible_resource_root(
                self.registry
            )

        info, duplicate, root = self._run(_("import_muse"), check_package)
        if duplicate is not None and not question(
            self.parent,
            _("import_muse"),
            fmt("duplicate_id", name=duplicate.name),
            _("independent_copy"),
        ):
            return False
        expected_root_identity = info.root_identity if root is not None else None
        if root is None:
            root = directory(self.parent, _("select_resource"))
        requested = info.name
        while root is not None:
            dialog = LibraryNameDialog(self.parent, root, initial_name=requested)
            accepted = dialog.exec() == QDialog.DialogCode.Accepted
            requested = dialog.name.text()
            dialog.deleteLater()
            if not accepted:
                return False
            confirmed = False
            while True:
                scan_updates: Queue[int] = Queue()
                try:
                    record = self._with_overlap_confirmation(
                        _("import_comparing"),
                        partial(
                            import_muse,
                            self.registry,
                            package,
                            requested,
                            root,
                            independent_copy=duplicate is not None,
                            confirm_unmatched=confirmed,
                            expected_info=info,
                            expected_root_identity=expected_root_identity,
                            progress=scan_updates.put,
                        ),
                        scan_updates=scan_updates,
                    )
                except ResourceMismatchError as error:
                    prompt = QMessageBox(
                        QMessageBox.Icon.Warning,
                        _("import_muse"),
                        fmt("import_missing", missing=error.missing, folder=root),
                        parent=self.parent,
                    )
                    prompt.setTextFormat(Qt.TextFormat.PlainText)
                    choose = prompt.addButton(
                        _("select_resource"), QMessageBox.ButtonRole.ActionRole
                    )
                    proceed = prompt.addButton(
                        _("import_anyway"), QMessageBox.ButtonRole.AcceptRole
                    )
                    cancel = prompt.addButton(QMessageBox.StandardButton.Cancel)
                    prompt.setDefaultButton(cancel)
                    prompt.setEscapeButton(cancel)
                    prompt.exec()
                    clicked = prompt.clickedButton()
                    prompt.deleteLater()
                    if clicked is proceed:
                        confirmed = True
                        continue
                    if clicked is choose:
                        root = directory(self.parent, _("select_resource"), root)
                        expected_root_identity = None
                        break
                    return False
                except ResourceScanError as error:
                    logger.warning("Import resource comparison did not finish", exc_info=error)
                    if not question(
                        self.parent,
                        _("import_muse"),
                        fmt("import_scan_incomplete", folder=root),
                        _("select_resource"),
                    ):
                        return False
                    root = directory(self.parent, _("select_resource"), root)
                    expected_root_identity = None
                    break
                except LibraryRegistryError as error:
                    self._error(error)
                    if error.key in {"import_scan_incomplete", "root_internal", "root_duplicate"}:
                        root = directory(self.parent, _("select_resource"), root)
                        expected_root_identity = None
                    break
                except (ValueError, OSError, sqlite3.Error) as error:
                    self._error(error)
                    return False
                if record is None:
                    return False
                self.driver.open_managed_library(record)
                return True
        return False

    def backup_data(self) -> None:
        name, _filter = QFileDialog.getSaveFileName(
            self.parent, _("backup_data"), str(Path.home() / "MUSE-UserData.zip"), _("zip_filter")
        )
        if not name:
            return
        current = self.driver.lib.library_dir
        reopen = (
            self._run(_("reading_libraries"), partial(self.registry.find_by_root, current))
            if current
            else None
        )
        self._quiesce(reopen)
        self.driver.cached_values.sync()
        try:
            self._run(
                _("backup_data"), lambda: backup_user_data(self.registry.user_data, Path(name))
            )
        finally:
            if reopen is not None:
                self.driver.open_managed_library(reopen)
        notice(self.parent, _("backup_data"), fmt("saved", location=name))

    def restore_data(self) -> None:
        name, _filter = QFileDialog.getOpenFileName(
            self.parent, _("restore_data"), str(Path.home()), _("zip_filter")
        )
        if not name or not question(
            self.parent, _("restore_data"), _("restore_detail"), _("restore_data")
        ):
            return
        self._run(
            _("restore_data"),
            lambda: prepare_user_data_restore(self.registry.user_data, Path(name)),
        )
        notice(self.parent, _("restore_data"), _("restore_ready"))


class LibraryManagerDialog(QDialog):
    _STORAGE_COLUMN = 6

    def __init__(self, controller: ManagedLibraries) -> None:
        super().__init__(controller.parent)
        self.setProperty("tagstudioWindow", "true")
        self.setWindowTitle(_("manage"))
        self.resize(1000, 480)
        self.controller = controller
        self.entries = QTreeWidget(self)
        self.entries.setObjectName("library_management_list")
        self.entries.setRootIsDecorated(False)
        self.entries.setUniformRowHeights(True)
        self.entries.setHeaderLabels(
            [_(key) for key in (
                "name", "resources", "data", "files", "format", "state", "storage_column"
            )]
        )
        self.entries.header().setStretchLastSection(False)
        self.entries.setColumnWidth(0, 150)
        self.entries.setColumnWidth(1, 210)
        self.entries.setColumnWidth(2, 230)
        for index in range(3, self._STORAGE_COLUMN + 1):
            self.entries.header().setSectionResizeMode(
                index, QHeaderView.ResizeMode.ResizeToContents
            )
        fit_header_text(self.entries.header())
        self.resize(max(self.width(), self.entries.header().length() + 40), self.height())
        self.entries.itemDoubleClicked.connect(
            lambda _row, column: self._open() if column != self._STORAGE_COLUMN else None
        )
        self.entries.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.entries.customContextMenuRequested.connect(self._storage_menu)
        self._storage_cancel = Event()
        self._records: dict[str, LibraryRecord] = {}
        self._storage_rows: dict[str, QTreeWidgetItem] = {}
        self._storage_results: Queue[tuple[str, StorageUsage | None]] = Queue()
        self._storage_timer = QTimer(self)
        self._storage_timer.setInterval(45)
        self._storage_timer.timeout.connect(self._read_storage_results)
        self.finished.connect(lambda _status: self._storage_cancel.set())
        layout = QVBoxLayout(self)
        layout.addWidget(self.entries)
        controls = QGridLayout()
        layout.addLayout(controls)
        for index, (title, action) in enumerate(
            (
                ("open", self._open),
                ("create", self._create),
                ("rename", self._rename),
                ("relocate", self._relocate),
            )
        ):
            button = QPushButton(_(title), self)
            button.clicked.connect(action)
            controls.addWidget(button, 0, index)
        groups = (
            (
                "import_menu",
                (("import_muse", self._import), ("import_legacy", self._import_legacy)),
            ),
            (
                "export_menu",
                (
                    ("export_muse", self._export_muse),
                    ("export_legacy", self._export_legacy),
                    ("backup", self._backup),
                    ("backup_data", self._backup_data),
                ),
            ),
            (
                "more",
                (
                    ("restore_data", self._restore_data),
                    ("disconnect", self._disconnect),
                    ("delete", self._delete),
                ),
            ),
        )
        for index, (title, actions) in enumerate(groups):
            button = QPushButton(_(title), self)
            menu = QMenu(button)
            for label, action in actions:
                menu.addAction(_(label)).triggered.connect(action)
            button.setMenu(menu)
            controls.addWidget(button, 1, index)
        close = QPushButton(_("close"), self)
        close.clicked.connect(self.reject)
        controls.addWidget(close, 1, 3)
        QTimer.singleShot(0, self, self._populate)

    def _read_rows(self) -> list[tuple[LibraryRecord, list[str]]]:
        registry = self.controller.registry
        rows = []
        for record in registry.records():
            entries = version = "—"
            state = "available" if registry.is_accessible(record) else "missing"
            if not record.connected:
                state = "disconnected"
            managed = registry.directory / record.name
            try:
                db = registry.management_dir(record) / SQL_FILENAME
                with closing(
                    sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=0.15)
                ) as conn:
                    (entries,) = conn.execute("SELECT count(*) FROM entries").fetchone()
                    (version,) = conn.execute(
                        "SELECT value FROM versions WHERE key='CURRENT'"
                    ).fetchone()
            except OSError, sqlite3.Error, TypeError, ValueError:
                state = "data_error"
            rows.append(
                (
                    record,
                    [
                        record.name,
                        str(record.resource_root),
                        str(managed),
                        str(entries),
                        str(version),
                        state,
                    ],
                )
            )
        return rows

    def _populate(self) -> None:
        current = self.entries.currentItem()
        active = current.data(0, Qt.ItemDataRole.UserRole) if current else None
        try:
            rows = _task(self, _("reading_libraries"), self._read_rows)
        except (ValueError, OSError) as error:
            self.controller._error(error)
            return
        self.entries.clear()
        self._records.clear()
        self._storage_rows.clear()
        for record, columns in rows:
            library_id = record.id
            columns[-1] = _(columns[-1])
            columns.append(_("storage_calculating"))
            row = QTreeWidgetItem(columns)
            row.setData(0, Qt.ItemDataRole.UserRole, library_id)
            row.setToolTip(self._STORAGE_COLUMN, _("storage_logical"))
            self._records[library_id] = record
            self._storage_rows[library_id] = row
            for column in (0, 1, 2):
                row.setToolTip(column, row.text(column))
            self.entries.addTopLevelItem(row)
            if library_id == active:
                self.entries.setCurrentItem(row)
        if self.entries.currentItem() is None and self.entries.topLevelItemCount():
            self.entries.setCurrentItem(self.entries.topLevelItem(0))
        self._queue_storage(self._records)

    def _queue_storage(self, records: dict[str, LibraryRecord]) -> None:
        if not self.isVisible() or not records:
            return
        self._storage_cancel.set()
        cancel = self._storage_cancel = Event()
        queue = self._storage_results = Queue()
        targets = tuple(records.values())
        registry = self.controller.registry
        for record in targets:
            self._storage_rows[record.id].setText(self._STORAGE_COLUMN, _("storage_calculating"))

        def calculate() -> None:
            for record in targets:
                if cancel.is_set():
                    break
                try:
                    usage = read_storage_usage(
                        registry.management_dir(record), cancelled=cancel.is_set
                    )
                except (OSError, RuntimeError, ValueError):
                    usage = None
                if not cancel.is_set():
                    queue.put((record.id, usage))
            queue.put(("", None))

        self._storage_timer.start()
        Thread(target=calculate, name="MUSE storage statistics", daemon=True).start()

    def _read_storage_results(self) -> None:
        while True:
            try:
                library_id, usage = self._storage_results.get_nowait()
            except Empty:
                return
            if not library_id:
                self._storage_timer.stop()
                return
            row = self._storage_rows.get(library_id)
            if row is not None:
                text = _("storage_unavailable")
                if usage is not None:
                    text = format_storage_size(usage.total)
                    if usage.unreadable:
                        text = fmt("storage_partial_total", size=text)
                row.setText(self._STORAGE_COLUMN, text)

    def _storage_menu(self, position) -> None:
        row = self.entries.itemAt(position)
        if row is None or self.entries.columnAt(position.x()) != self._STORAGE_COLUMN:
            return
        library_id = row.data(0, Qt.ItemDataRole.UserRole)
        record = self._records.get(library_id)
        if record is None:
            return
        menu = QMenu(self)
        menu.aboutToHide.connect(menu.deleteLater)

        def choose(*, manage: bool) -> None:
            try:
                self.controller.show_storage(
                    record, self, manage=manage,
                    refresh=lambda: self._queue_storage({library_id: record}),
                )
            except (OSError, ValueError, sqlite3.Error) as error:
                self.controller._error(error)

        menu.addAction(_("storage_details")).triggered.connect(
            lambda: choose(manage=False)
        )
        menu.addAction(_("storage_manage")).triggered.connect(
            lambda: choose(manage=True)
        )
        menu.popup(self.entries.viewport().mapToGlobal(position))

    def _on_selection(self, operation: Callable[[LibraryRecord], object]) -> None:
        current = self.entries.currentItem()
        if current is None:
            return
        try:
            library_id = current.data(0, Qt.ItemDataRole.UserRole)
            record = _task(
                self, _("reading_libraries"), partial(self.controller.registry.get, library_id)
            )
            if record is not None and operation(record) is True:
                self.accept()
        except (ValueError, OSError, sqlite3.Error, KeyError) as error:
            self.controller._error(error)
        if self.isVisible():
            self._populate()

    def _create(self) -> None:
        root = directory(self, _("select_resource"))
        if root is not None and self.controller.open_resource(root):
            self.accept()

    def _import(self) -> None:
        try:
            if self.controller.import_package():
                self.accept()
        except (ValueError, OSError, sqlite3.Error) as error:
            self.controller._error(error)

    def _import_legacy(self) -> None:
        root = directory(self, _("select_resource"))
        if root is not None and self.controller.open_resource(root, allow_new=False):
            self.accept()

    def _open(self) -> None:
        self._on_selection(self.controller.open_record)

    def _rename(self) -> None:
        self._on_selection(self.controller.rename)

    def _relocate(self) -> None:
        self._on_selection(self.controller.relocate)

    def _disconnect(self) -> None:
        self._on_selection(self.controller.disconnect)

    def _delete(self) -> None:
        self._on_selection(self.controller.delete)

    def _export_muse(self) -> None:
        self._on_selection(self.controller.export)

    def _export_legacy(self) -> None:
        self._on_selection(lambda record: self.controller.export(record, upstream=True))

    def _backup(self) -> None:
        self._on_selection(lambda record: self.controller.export(record, backup=True))

    def _backup_data(self) -> None:
        try:
            self.controller.backup_data()
        except (ValueError, OSError, sqlite3.Error, KeyError) as error:
            self.controller._error(error)

    def _restore_data(self) -> None:
        try:
            self.controller.restore_data()
        except (ValueError, OSError, sqlite3.Error, KeyError, BadZipFile) as error:
            self.controller._error(error)
