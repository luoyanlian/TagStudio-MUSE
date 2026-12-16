# SPDX-FileCopyrightText: (c) TagStudio Contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Serialize missing-file and imported-difference notices for the open library."""

from contextlib import suppress
from copy import copy
from dataclasses import replace
from pathlib import Path
from threading import Thread
from typing import TYPE_CHECKING

import structlog
from PySide6.QtCore import QObject, Qt, QTimer, Signal, Slot
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QDialogButtonBox,
    QLabel,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
)
from sqlalchemy.exc import SQLAlchemyError

from tagstudio.core.library.alchemy import disconnected, import_delta
from tagstudio.i18n.translations import Translations

if TYPE_CHECKING:
    from tagstudio.qt.qt_driver import QtDriver

log = structlog.get_logger(__name__)


class _Notice(QDialog):
    def __init__(self, parent, title: str, message: str) -> None:
        super().__init__(parent)
        self.setProperty("tagstudioWindow", "true")
        self.setWindowTitle(Translations[title])
        self.choice: QPushButton | None = None
        layout = QVBoxLayout(self)
        text = QLabel(message, self)
        text.setTextFormat(Qt.TextFormat.PlainText)
        text.setWordWrap(True)
        text.setMinimumWidth(300)
        layout.addWidget(text)
        self.buttons = QDialogButtonBox(self)
        layout.addWidget(self.buttons)

    def add(self, label: str, role: QDialogButtonBox.ButtonRole) -> QPushButton:
        button = self.buttons.addButton(Translations[label], role)
        button.clicked.connect(lambda: self._choose(button))
        return button

    def _choose(self, button: QPushButton) -> None:
        self.choice = button
        self.accept()


class ConnectionIssues(QObject):
    _finished = Signal(object, object, object)

    def __init__(self, driver: QtDriver):
        super().__init__(driver)
        self.driver = driver
        self._paths: set[Path] = set()
        self._full = False
        self._show_import = False
        self._verified = False
        self._worker_full = False
        self._worker: Thread | None = None
        self._worker_root: Path | None = None
        self._dialog_open = False
        self._previous = None
        self._exit = None
        self._scan = QTimer(self)
        self._scan.setSingleShot(True)
        self._scan.timeout.connect(self._start)
        self._notice = QTimer(self)
        self._notice.setSingleShot(True)
        self._notice.timeout.connect(self._present)
        self._finished.connect(self._complete, Qt.ConnectionType.QueuedConnection)

    def bind(self) -> None:
        window = self.driver.main_window
        if self._exit is not None:
            return
        self._exit = QPushButton(window.pagination)
        self._exit.clicked.connect(self.exit_filter)
        self._exit.hide()
        window.pagination.add_result_action(self._exit)
        menu = window.menu_bar.tools_menu
        self._missing_action = menu.addAction(Translations["connections.menu"], self.show_missing)
        self._import_action = menu.addAction(
            Translations["connections.import_menu"], self.show_import
        )
        self._import_action.setEnabled(False)
        menu.aboutToShow.connect(self._update_actions)

    def _update_actions(self) -> None:
        self._missing_action.setEnabled(self.driver.lib.library_dir is not None)
        self._import_action.setEnabled(self._read_delta() is not None)

    def opened(self) -> None:
        self.bind()
        self._show_import = True
        self.check()
        self._notice.start(350)

    def closed(self) -> None:
        self._paths.clear()
        self._full = self._show_import = False
        self._verified = False
        self._scan.stop()
        self._notice.stop()
        self._previous = None
        if self._exit is not None:
            self._exit.hide()

    def worker_for(self, root: Path | None) -> Thread | None:
        return self._worker if root is None or root == self._worker_root else None

    @property
    def notice_open(self) -> bool:
        return self._dialog_open

    def check(self, paths: set[Path] | None = None) -> None:
        if self.driver.lib.library_dir is None:
            return
        if paths is None or len(self._paths) + len(paths) > 4096 or (
            not self._verified and self._worker is None
        ):
            self._verified = False
            self._full = True
            self._paths.clear()
        elif not self._full:
            self._paths.update(paths)
        if not self._scan.isActive():
            self._scan.start(750)

    def _start(self) -> None:
        lib = self.driver.lib
        if lib.library_dir is None or lib.engine is None or not (self._full or self._paths):
            return
        if self._worker is not None or self.driver._manual_scan_token is not None:
            self._scan.start(350)
            return
        snapshot = copy(lib)
        self._worker_full = self._full
        paths = None if self._full else tuple(self._paths)
        self._paths.clear()
        self._full = False

        def run() -> None:
            result = None
            failure = None
            try:
                result = disconnected.reconcile(snapshot, paths)
            except (OSError, ValueError, SQLAlchemyError) as error:
                failure = error
            with suppress(RuntimeError):
                self._finished.emit(snapshot.engine, result, failure)

        self._worker_root = snapshot.library_dir
        self._worker = Thread(target=run, name="MUSE connection check", daemon=True)
        self._worker.start()

    @Slot(object, object, object)
    def _complete(self, engine, result, failure) -> None:
        self._worker = None
        self._worker_root = None
        if engine is self.driver.lib.engine and engine is not None:
            if failure is not None or not result.complete or result.error:
                self._verified = False
                if self._paths:
                    self.check()
            elif self._worker_full and not self._full:
                self._verified = True
            if failure is not None:
                log.warning("Library connection check failed", error=failure)
            else:
                if result.error:
                    log.warning("Library connection check incomplete", error=result.error)
                if result.changed:
                    self._refresh()
            if self._verified and not self._show_import and (
                self._worker_full or result.restored_ids
            ):
                self.import_status_changed()
            self._notice.start(350)
        if self._paths or self._full:
            self._scan.start(350)

    def _refresh(self) -> None:
        window = self.driver.main_window
        window.thumb_layout.refresh_connections()
        self.driver.refresh_management_view(preserve_previews=True)
        window.preview_panel.set_selection(self.driver.selected)

    def _blocked(self) -> bool:
        return (
            self._dialog_open
            or QApplication.activeModalWidget() is not None
            or QApplication.activePopupWidget() is not None
            or self.driver.management._notice is not None
            or self.driver._manual_scan_token is not None
            or self.driver.library_load_active
        )

    def import_status_changed(self) -> None:
        """Retire a resolved comparison without acknowledging ordinary notifications."""
        self._read_delta()

    def _read_delta(self):
        if self.driver.lib.engine is None or not self._verified:
            return None
        try:
            delta = import_delta.read_import_delta(self.driver.lib)
            if delta is not None and not delta.pending:
                import_delta.retire_empty_import(self.driver.lib, delta)
                return None
            return delta
        except OSError, SQLAlchemyError:
            log.exception("Cannot read import differences")
            return None

    def _present(self) -> None:
        if self.driver.lib.engine is None:
            return
        if (
            self._blocked()
            or QApplication.applicationState() != Qt.ApplicationState.ApplicationActive
            or self.driver.main_window.isMinimized()
        ):
            self._notice.start(500)
            return
        if self._show_import and self._verified:
            self._show_import = False
            if (delta := self._read_delta()) is not None:
                self._import_dialog(delta)
                return
        if self._show_import and (self._full or self._worker is not None):
            return
        self._show_missing(pending=True)

    def _message(self, title: str, text: str) -> QMessageBox:
        box = QMessageBox(self.driver.main_window)
        box.setWindowTitle(Translations[title])
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setText(text)
        return box

    def show_missing(self) -> None:
        self._show_missing(pending=False)

    def _show_missing(self, *, pending: bool) -> None:
        lib = self.driver.lib
        if lib.engine is None:
            return
        try:
            items = disconnected.records(lib, pending=pending)
        except OSError, SQLAlchemyError:
            self._failed()
            return
        if not items:
            if not pending:
                self.driver.main_window.status_bar.showMessage(
                    Translations["connections.none"], 5000
                )
            return
        box = _Notice(
            self.driver.main_window,
            "connections.title",
            Translations.format(
                "connections.summary",
                name=self.driver._library_name(lib.library_dir),
                count=len(items),
            ),
        )
        view = box.add("connections.view", QDialogButtonBox.ButtonRole.AcceptRole)
        clear = box.add("connections.clear", QDialogButtonBox.ButtonRole.DestructiveRole)
        view.setDefault(True)
        self._dialog_open = True
        try:
            box.exec()
            choice = box.choice
            if choice == clear:
                question = self._message("connections.clear", Translations["connections.confirm"])
                yes = question.addButton(
                    Translations["connections.clear"], QMessageBox.ButtonRole.DestructiveRole
                )
                question.setDefaultButton(question.addButton(QMessageBox.StandardButton.Cancel))
                question.exec()
                if question.clickedButton() == yes:
                    result = self.driver.managed_libraries._run(
                        Translations["connections.check"], lambda: disconnected.clear(lib, items)
                    )
                    self._refresh()
                    self.import_status_changed()
                    if result.needs_reindex:
                        self.driver.add_new_files_callback()
                    self.driver.main_window.status_bar.showMessage(
                        Translations.format(
                            "connections.cleared" if result.complete else "connections.partial",
                            count=len(result.removed_ids),
                        ),
                        7000,
                    )
            if choice == view:
                ids = tuple(item.entry_id for item in items) if pending else None
                self._enter("connections.viewing", missing=True, ids=ids)
            disconnected.acknowledge(lib, items)
        except OSError, ValueError, SQLAlchemyError:
            self._failed()
        finally:
            box.deleteLater()
            self._dialog_open = False
            self._notice.start(350)

    def show_import(self) -> None:
        if (delta := self._read_delta()) is not None:
            self._import_dialog(delta)

    def _import_dialog(self, delta) -> None:
        root = self.driver.lib.library_dir
        box = _Notice(
            self.driver.main_window,
            "connections.import_title",
            Translations.format(
                "connections.import_summary",
                name=self.driver._library_name(root),
                root=str(root),
                total=delta.total,
                added=len(delta.added_ids),
                missing=len(delta.missing_ids),
            ),
        )
        missing = box.add("connections.import_missing", QDialogButtonBox.ButtonRole.ActionRole)
        added = box.add("connections.import_added", QDialogButtonBox.ButtonRole.ActionRole)
        clear = box.add("connections.import_clear", QDialogButtonBox.ButtonRole.AcceptRole)
        missing.setEnabled(bool(delta.missing_ids))
        added.setEnabled(bool(delta.added_ids))
        (missing if delta.missing_ids else added).setDefault(True)
        self._dialog_open = True
        try:
            box.exec()
            choice = box.choice
            if choice == missing:
                self._enter("connections.viewing", missing=True, ids=tuple(delta.missing_ids))
            elif choice == added:
                self._enter("connections.viewing_added", ids=tuple(delta.added_ids))
            elif choice == clear:
                if import_delta.clear_import_delta(self.driver.lib, delta):
                    self.exit_filter()
                else:
                    self._failed()
        except OSError, ValueError, SQLAlchemyError:
            self._failed()
        finally:
            box.deleteLater()
            self._dialog_open = False
            self._notice.start(350)

    def _enter(self, label: str, *, missing: bool = False, ids: tuple[int, ...] | None = None):
        manager = self.driver.management
        if self._previous is None:
            self._previous = manager.filters.new_only, manager.filters.batch_id
        manager.filters = replace(
            manager.filters,
            new_only=False,
            batch_id=None,
            disconnected_only=missing,
            scope_entry_ids=ids,
        )
        self._exit.setText(Translations[label])
        self._exit.show()
        self.driver.refresh_management_view(reset_page=True)

    def leave_scope(self) -> None:
        manager = self.driver.management
        if self._previous is not None:
            new_only, batch_id = self._previous
            manager.filters = replace(
                manager.filters,
                disconnected_only=False,
                scope_entry_ids=None,
                new_only=new_only,
                batch_id=batch_id,
            )
            self._previous = None
        if self._exit is not None:
            self._exit.hide()

    def exit_filter(self) -> None:
        self.leave_scope()
        self.driver.refresh_management_view(reset_page=True)

    def _failed(self) -> None:
        self.driver.main_window.status_bar.showMessage(Translations["connections.error"], 7000)
