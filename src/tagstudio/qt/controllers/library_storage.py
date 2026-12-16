# SPDX-FileCopyrightText: (c) TagStudio Contributors
# SPDX-License-Identifier: GPL-3.0-only

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

import structlog
from humanfriendly import format_size
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QLabel,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)
from sqlalchemy.exc import SQLAlchemyError

from tagstudio.core.library.alchemy.constants import SQL_FILENAME
from tagstudio.core.library.alchemy.library import Library
from tagstudio.core.library.management import load_management
from tagstudio.core.library.registry import LibraryRecord, LibraryRegistry, LibraryRegistryError
from tagstudio.core.library.storage import StorageKind, StorageUsage, read_storage_usage
from tagstudio.core.utils.local_files import local_stat
from tagstudio.i18n.translations import Translations
from tagstudio.previews.file_renderer import legacy_thumbnail_cache_name, thumbnail_cache_name
from tagstudio.qt.cache_manager import CacheManager

logger = structlog.get_logger(__name__)


def format_storage_size(size: int) -> str:
    return f"{size} B" if size < 1000 else format_size(size)


class ClearOption(StrEnum):
    THUMBNAILS = "thumbnails"
    HIDDEN_THUMBNAILS = "hidden_thumbnails"
    HIDDEN_COVERS = "hidden_covers"


@dataclass(frozen=True)
class StoragePlan:
    directory: Path
    usage: StorageUsage
    hidden: dict[int, Path]
    hidden_unavailable: bool = False
    has_hidden_covers: bool = False

    def estimated_bytes(self, options: set[ClearOption]) -> int:
        amount = 0
        if ClearOption.THUMBNAILS in options:
            amount += self.usage.sizes.get(StorageKind.THUMBNAILS, 0)
        elif ClearOption.HIDDEN_THUMBNAILS in options:
            amount += self.usage.hidden_thumbnails
        if ClearOption.HIDDEN_COVERS in options:
            amount += self.usage.hidden_covers
        return amount


def _legacy_names(root: Path, entries: list[Path]) -> set[Path]:
    return {
        key(root / path)
        for path in entries
        for key in (thumbnail_cache_name, legacy_thumbnail_cache_name)
    }


@contextmanager
def _hidden_library(
    record: LibraryRecord, directory: Path, active: Library | None
) -> Iterator[Library]:
    if active is not None and active.management_dir == directory:
        yield active
        return
    for ending in ("", "-wal", "-shm", "-journal"):
        local_stat(directory, directory / (SQL_FILENAME + ending))
    library = Library()
    opened = library.open_sqlite_library(
        record.resource_root, in_memory=False, management_dir=directory, allow_migration=False
    )
    if not opened.success:
        raise LibraryRegistryError(
            "storage_schema", "Open the library before managing hidden entries."
        )
    try:
        yield library
    finally:
        library.close()


def plan_storage(
    registry: LibraryRegistry, record: LibraryRecord, active: Library | None, *, manage: bool
) -> StoragePlan:
    directory = registry.management_dir(record)
    hidden: dict[int, Path] = {}
    covers: set[str] = set()
    hidden_unavailable = False
    if manage:
        try:
            rules, _ = load_management(record.resource_root, management_dir=directory)
            if rules.mode == "black" and not rules.empty_enabled:
                if record.connected and (active is not None or registry.is_accessible(record)):
                    with _hidden_library(record, directory, active) as library:
                        for entry_id, path, cover in library.blacklisted_storage(rules):
                            hidden[entry_id] = path
                            if cover is not None:
                                covers.add(cover)
                else:
                    hidden_unavailable = True
        except (OSError, ValueError, sqlite3.Error, SQLAlchemyError) as error:
            logger.warning("Could not determine blacklisted storage", exc_info=error)
            hidden.clear()
            covers.clear()
            hidden_unavailable = True
    usage = read_storage_usage(
        directory,
        hidden_ids=set(hidden),
        legacy_names=_legacy_names(record.resource_root, list(hidden.values())),
        cover_names=covers,
    )
    return StoragePlan(directory, usage, hidden, hidden_unavailable, bool(covers))


def clear_storage(
    registry: LibraryRegistry, record: LibraryRecord, plan: StoragePlan,
    options: set[ClearOption], active: Library | None, cache: CacheManager | None,
) -> int:
    with registry.locked_storage(record) as directory:
        if directory != plan.directory:
            raise LibraryRegistryError("storage_changed", "The library association changed.")
        store = cache or CacheManager(record.resource_root, management_dir=directory)
        paths = {}
        covers = []
        if options & {ClearOption.HIDDEN_THUMBNAILS, ClearOption.HIDDEN_COVERS}:
            rules, _ = load_management(record.resource_root, management_dir=directory)
            with _hidden_library(record, directory, active) as library:
                paths = {
                    entry_id: path for entry_id, path in library.blacklisted_entries(rules)
                    if plan.hidden.get(entry_id) == path
                }
                if ClearOption.HIDDEN_COVERS in options:
                    covers = library.detach_blacklisted_covers(set(paths), rules)

        failures = 0
        for cover in covers:
            try:
                if local_stat(directory, cover) is not None:
                    cover.unlink()
            except OSError:
                failures += 1
        if ClearOption.THUMBNAILS in options:
            failures += store.clear_cache()
        elif ClearOption.HIDDEN_THUMBNAILS in options:
            failures += store.clear_for_entries(
                set(paths), _legacy_names(record.resource_root, list(paths.values()))
            )
        return failures


class LibraryStorageDialog(QDialog):
    def __init__(self, parent: QWidget, name: str, plan: StoragePlan, *, manage: bool) -> None:
        super().__init__(parent)
        self.setProperty("tagstudioWindow", "true")
        self.setObjectName("library_storage_manage" if manage else "library_storage_details")
        key = "managed.storage_manage" if manage else "managed.storage_details"
        self.setWindowTitle(Translations[key])
        self.resize(515, 470)
        body = QVBoxLayout(self)
        title = QLabel(
            Translations.format(
                "managed.storage_for", name=name, total=format_storage_size(plan.usage.total)
            ),
            self,
        )
        title.setTextFormat(Qt.TextFormat.PlainText)
        title.setWordWrap(True)
        body.addWidget(title)
        location = QLabel(str(plan.directory), self)
        location.setTextFormat(Qt.TextFormat.PlainText)
        location.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        location.setWordWrap(True)
        body.addWidget(location)
        tree = QTreeWidget(self)
        tree.setRootIsDecorated(False)
        tree.setHeaderLabels([
            Translations["managed.storage_category"], Translations["managed.storage_size"],
        ])
        for kind in StorageKind:
            size = plan.usage.sizes.get(kind)
            if size is not None:
                tree.addTopLevelItem(
                    QTreeWidgetItem(
                        [Translations[f"managed.storage_{kind}"], format_storage_size(size)]
                    )
                )
        tree.resizeColumnToContents(0)
        body.addWidget(tree)
        if plan.usage.unreadable:
            warning = QLabel(
                Translations.format("managed.storage_unreadable", count=plan.usage.unreadable), self
            )
            warning.setWordWrap(True)
            body.addWidget(warning)

        self.controls: dict[ClearOption, QCheckBox] = {}
        buttons = QDialogButtonBox(self)
        buttons.addButton(Translations["managed.close"], QDialogButtonBox.ButtonRole.RejectRole)
        buttons.rejected.connect(self.reject)
        if manage:
            if plan.hidden_unavailable:
                note = QLabel(Translations["managed.storage_hidden_unavailable"], self)
                note.setWordWrap(True)
                body.addWidget(note)
            amounts = {
                ClearOption.THUMBNAILS: plan.usage.sizes.get(StorageKind.THUMBNAILS, 0),
                ClearOption.HIDDEN_THUMBNAILS: plan.usage.hidden_thumbnails,
                ClearOption.HIDDEN_COVERS: plan.usage.hidden_covers,
            }
            for option, amount in amounts.items():
                box = QCheckBox(
                    Translations.format(
                        "managed.storage_option",
                        category=Translations[f"managed.storage_{option}"],
                        size=format_storage_size(amount),
                    ),
                    self,
                )
                box.setObjectName(f"library_storage_{option}")
                box.setEnabled(
                    amount > 0 or (option is ClearOption.HIDDEN_COVERS and plan.has_hidden_covers)
                )
                self.controls[option] = box
                body.addWidget(box)
            estimated = QLabel(self)
            body.addWidget(estimated)
            clean = buttons.addButton(
                Translations["managed.storage_clean"], QDialogButtonBox.ButtonRole.AcceptRole
            )
            clean.setObjectName("library_storage_clean")
            clean.setAutoDefault(False)

            def changed() -> None:
                choices = self.selected_options()
                estimated.setText(Translations.format(
                    "managed.storage_estimate",
                    size=format_storage_size(plan.estimated_bytes(choices)),
                ))
                clean.setEnabled(bool(choices))

            for box in self.controls.values():
                box.toggled.connect(changed)
            changed()
            buttons.accepted.connect(self.accept)
        body.addWidget(buttons)

    def selected_options(self) -> set[ClearOption]:
        return {option for option, box in self.controls.items() if box.isChecked()}
