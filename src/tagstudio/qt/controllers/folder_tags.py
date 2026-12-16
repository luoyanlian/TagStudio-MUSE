# SPDX-FileCopyrightText: (c) TagStudio Contributors
# SPDX-License-Identifier: GPL-3.0-only

from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from queue import Empty, Queue
from threading import Event, Thread
from typing import TYPE_CHECKING, overload, override

import structlog
from PySide6.QtCore import (
    QAbstractItemModel,
    QModelIndex,
    QObject,
    QPersistentModelIndex,
    QPoint,
    QSize,
    Qt,
    QTimer,
    Signal,
)
from PySide6.QtGui import QCloseEvent, QColor, QIcon, QKeyEvent, QPainter
from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QDialogButtonBox,
    QHeaderView,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QMessageBox,
    QPushButton,
    QStyle,
    QTreeView,
    QVBoxLayout,
    QWidget,
)
from sqlalchemy.exc import SQLAlchemyError

from tagstudio.core.library.folder_tags import (
    FolderContents,
    FolderTagError,
    FolderTagReason,
    FolderTagResult,
    FolderTagScope,
    database_error_reason,
)
from tagstudio.i18n.translations import Translations
from tagstudio.qt.app_settings import InterfaceTheme
from tagstudio.qt.controllers.loading_progress import LoadingProgress, LoadingStep
from tagstudio.qt.controllers.tag_search_panel import TagSearchPanel
from tagstudio.qt.qt_file_renderer import QtFileRenderer

if TYPE_CHECKING:
    from tagstudio.qt.qt_driver import QtDriver

logger = structlog.get_logger(__name__)

type _Index = QModelIndex | QPersistentModelIndex
_ROOT_INDEX = QModelIndex()


@dataclass(slots=True)
class _FolderNode:
    path: Path
    directory: bool
    parent: _FolderNode | None = None
    row: int = 0
    children: list[_FolderNode] = field(default_factory=list)
    next_after: str | None = None
    loaded: bool = False
    pending: bool = False


class _FolderTreeModel(QAbstractItemModel):
    def __init__(self, window: FolderTagWindow) -> None:
        super().__init__(window)
        self.window = window
        self.root = _FolderNode(Path(), directory=True)

    def node(self, index: _Index) -> _FolderNode:
        if not index.isValid():
            return self.root
        node = index.internalPointer()
        assert isinstance(node, _FolderNode)
        return node

    @override
    def index(self, row: int, column: int, parent: _Index = _ROOT_INDEX) -> QModelIndex:
        if not self.hasIndex(row, column, parent):
            return QModelIndex()
        node = self.node(parent).children[row] if parent.isValid() else self.root
        return self.createIndex(row, column, node)

    @overload
    def parent(self) -> QObject | None: ...

    @overload
    def parent(self, child: _Index) -> QModelIndex: ...

    @override
    def parent(self, child: _Index | None = None) -> QObject | QModelIndex | None:
        if child is None:
            return super().parent()
        if child.isValid() and (parent := self.node(child).parent) is not None:
            return self.createIndex(parent.row, 0, parent)
        return QModelIndex()

    @override
    def columnCount(self, parent: _Index = _ROOT_INDEX) -> int:
        return 2

    @override
    def rowCount(self, parent: _Index = _ROOT_INDEX) -> int:
        if not parent.isValid():
            return 1
        return len(self.node(parent).children) if parent.column() == 0 else 0

    @override
    def hasChildren(self, parent: _Index = _ROOT_INDEX) -> bool:
        return (
            bool(self.rowCount(parent))
            or self.canFetchMore(parent)
            or (parent.isValid() and parent.column() == 0 and self.node(parent).pending)
        )

    @override
    def canFetchMore(self, parent: _Index) -> bool:
        if not parent.isValid() or parent.column() != 0:
            return False
        node = self.node(parent)
        return (
            node.directory and not node.pending and (not node.loaded or node.next_after is not None)
        )

    @override
    def fetchMore(self, parent: _Index) -> None:
        if not self.canFetchMore(parent):
            return
        node = self.node(parent)
        node.pending = True
        self.window.load_folder(node, partial(self._receive, node))

    def _receive(self, node: _FolderNode, response: FolderContents | FolderTagReason) -> None:
        node.pending = False
        node.loaded = True
        if isinstance(response, str):
            node.next_after = None
            self.window.show_browse_error(response)
            return
        node.next_after = response.next_after
        paths = [(path, True) for path in response.directories]
        paths.extend((path, False) for path in response.files)
        if paths:
            first = len(node.children)
            index = self.createIndex(node.row, 0, node)
            self.beginInsertRows(index, first, first + len(paths) - 1)
            node.children.extend(
                _FolderNode(path, is_directory, node, row)
                for row, (path, is_directory) in enumerate(paths, start=first)
            )
            self.endInsertRows()
        if node is self.root:
            self.window.show_browse_empty(not node.children)

    @override
    def headerData(
        self, section: int, orientation: Qt.Orientation, role: int = Qt.ItemDataRole.DisplayRole
    ) -> str | None:
        if orientation == Qt.Orientation.Horizontal and role == Qt.ItemDataRole.DisplayRole:
            key = "folder_tags.column_name" if section == 0 else "folder_tags.column_type"
            return Translations[key]
        return None

    @override
    def data(self, index: _Index, role: int = Qt.ItemDataRole.DisplayRole) -> str | QIcon | None:
        if not index.isValid():
            return None
        node = self.node(index)
        if role == Qt.ItemDataRole.DisplayRole:
            if index.column() == 0:
                root = self.window.scope.root
                return node.path.name if node is not self.root else (root.name or str(root))
            if node.directory:
                return Translations["folder_tags.folder"]
            return node.path.suffix.lstrip(".").upper() or Translations["folder_tags.file"]
        if role == Qt.ItemDataRole.DecorationRole and index.column() == 0:
            return self.window.entry_icon(node)
        if role == Qt.ItemDataRole.ToolTipRole:
            return str(self.window.scope.root / node.path)
        return None


class _MultiTagSearchPanel(TagSearchPanel):
    @override
    def on_search_query_submitted(self, query: str) -> None:
        if query.strip():
            super().on_search_query_submitted(query)


class _FolderTagChooser(QDialog):
    def __init__(self, window: FolderTagWindow, folder: Path) -> None:
        super().__init__(window)
        self.setObjectName("folder_tag_chooser")
        self.setProperty("tagstudioWindow", "true")
        self.setWindowTitle(Translations["folder_tags.apply"])
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.resize(480, 650)

        self.scope = window.scope
        self.tag_ids: list[int] = []
        self.search = _MultiTagSearchPanel(self.scope.library, allow_create=False, allow_edit=False)
        self.selected_tags = QListWidget(self)
        self.selected_tags.setMaximumHeight(self.selected_tags.fontMetrics().height() * 5)
        self.selected_tags.itemDoubleClicked.connect(self._remove)
        self.selected_tags.setAccessibleName(Translations["folder_tags.selected_tags"])
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel,
            parent=self,
        )
        self.accept_button = buttons.button(QDialogButtonBox.StandardButton.Ok)
        self.accept_button.setText(Translations["generic.apply"])
        self.accept_button.setEnabled(False)
        # Pressing Enter in the search field selects the first matching tag.
        self.accept_button.setAutoDefault(False)
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText(
            Translations["generic.cancel"]
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)

        root_name = self.scope.root.name or str(self.scope.root)
        target = QLabel(" › ".join((root_name, *folder.parts)), self)
        target.setToolTip(str(self.scope.root / folder))
        target.setTextFormat(Qt.TextFormat.PlainText)
        target.setWordWrap(True)
        hint = QLabel(Translations["folder_tags.selected_hint"], self)
        hint.setWordWrap(True)
        layout = QVBoxLayout(self)
        layout.addWidget(target)
        layout.addWidget(self.search, stretch=1)
        layout.addWidget(hint)
        layout.addWidget(self.selected_tags)
        layout.addWidget(buttons)
        self.search.item_chosen.connect(self._select)

    def _select(self, tag_id: int) -> None:
        if self.scope.is_open() and tag_id not in self.tag_ids:
            tag = self.scope.library.get_tag(tag_id)
            if tag is not None:
                self.tag_ids.append(tag_id)
                self.selected_tags.addItem(self.scope.library.tag_display_name(tag))
                self.accept_button.setEnabled(True)

    def _remove(self, item: QListWidgetItem) -> None:
        row = self.selected_tags.row(item)
        self.tag_ids.pop(row)
        self.selected_tags.takeItem(row)
        self.accept_button.setEnabled(bool(self.tag_ids))


class FolderTagWindow(QWidget):
    closed = Signal()

    def __init__(self, driver: QtDriver, scope: FolderTagScope) -> None:
        super().__init__(driver.main_window, Qt.WindowType.Window)
        self.driver = driver
        self.scope = scope
        self.stale = False
        self._invalidate = False
        self._stop = Event()
        self._cancel = Event()
        self._requests: Queue[Callable[[], None] | None] = Queue()
        self._results: Queue[Callable[[], None]] = Queue()
        self._chooser: _FolderTagChooser | None = None
        self._progress: QDialog | None = None
        self._renderer = QtFileRenderer(scope.library, driver.settings, driver.file_icons)
        self._standard_icons: dict[tuple[QStyle.StandardPixmap, float], QIcon] = {}
        self._file_icons: OrderedDict[tuple[Path, float], QIcon] = OrderedDict()

        self.setObjectName("folderTagWindow")
        self.setProperty("tagstudioWindow", "true")
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setWindowTitle(Translations["folder_tags.title"])
        self.setMinimumSize(440, 340)
        self.resize(720, 550)
        self.setAutoFillBackground(True)

        instructions = QLabel(Translations["folder_tags.instructions"], self)
        instructions.setWordWrap(True)
        instructions.setObjectName("folderTagInstructions")

        self.tree = QTreeView(self)
        self.tree.setObjectName("folderTagTree")
        self.tree.setAccessibleName(Translations["folder_tags.title"])
        self.tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tree.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.tree.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.tree.setUniformRowHeights(True)
        self.tree.setMouseTracking(True)
        self.tree.setIconSize(QSize(18, 18))
        self.tree.setIndentation(22)
        self.tree.setStyleSheet(
            "QTreeView#folderTagTree::item { padding: 4px 1px; }"
            "QTreeView#folderTagTree::item:hover:!selected { background: palette(midlight); }"
        )
        self.model = _FolderTreeModel(self)
        self.tree.setModel(self.model)
        header = self.tree.header()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Fixed)
        header.resizeSection(1, 132)

        self._menu = QMenu(self.tree)
        self._menu.addAction(Translations["folder_tags.apply"], self._open_picker)
        self.tree.customContextMenuRequested.connect(self._show_menu)

        self.status = QLabel(Translations["folder_tags.loading"], self)
        self.status.setWordWrap(True)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 10, 14, 12)
        layout.setSpacing(10)
        layout.addWidget(instructions)
        layout.addWidget(self.tree, stretch=1)
        layout.addWidget(self.status)
        self.refresh_interface_theme()

        self.worker = Thread(target=self._work, name="MUSE folder macros")
        self.worker.start()
        self._poll = QTimer(self)
        self._poll.timeout.connect(self._poll_results)
        self._poll.start(25)
        root = self.model.index(0, 0)
        self.tree.setCurrentIndex(root)
        self.tree.expand(root)

    @property
    def applying(self) -> bool:
        return self._progress is not None

    def invalidate(self) -> None:
        self._invalidate = True
        self.close()

    def invalidate_rules(self) -> None:
        self.stale = True
        self._menu.close()
        if self._chooser is not None:
            self._chooser.reject()
        self.tree.hide()
        self.show_browse_error("scope_changed")

    def _work(self) -> None:
        while not self._stop.is_set():
            operation = self._requests.get()
            if operation is not None and not self._stop.is_set():
                operation()

    def _poll_results(self) -> None:
        while not self._stop.is_set():
            try:
                report = self._results.get_nowait()
            except Empty:
                break
            report()

    def load_folder(
        self, node: _FolderNode, receive: Callable[[FolderContents | FolderTagReason], None]
    ) -> None:
        if self.stale or self._stop.is_set():
            return
        relative, after = node.path, node.next_after

        def read() -> None:
            result: FolderContents | FolderTagReason
            try:
                result = self.scope.browse(relative, after=after, cancelled=self._stop.is_set)
            except FolderTagError as error:
                result = error.reason
            except SQLAlchemyError as error:
                logger.warning("Could not browse indexed folder", folder=relative, error=error)
                result = database_error_reason(error)
            except Exception:
                logger.exception("Could not load macro folder", folder=relative)
                result = "folder_unavailable"
            self._results.put(partial(receive, result))

        self._requests.put(read)

    def show_browse_empty(self, empty: bool) -> None:
        if not self.stale:
            self.status.setText(Translations["folder_tags.empty"])
            self.status.setVisible(empty)

    def show_browse_error(self, reason: FolderTagReason) -> None:
        if reason in ("scope_changed", "rules_unavailable"):
            self.stale = True
            self.tree.hide()
        self.status.setText(Translations[f"folder_tags.reason.{reason}"])
        self.status.show()

    def _show_menu(self, point: QPoint) -> None:
        if self.stale or self._chooser is not None or self.applying:
            return
        index = self.tree.indexAt(point)
        if index.isValid() and self.model.node(index).directory:
            self.tree.setCurrentIndex(index)
            self._menu.popup(self.tree.viewport().mapToGlobal(point))

    def _open_picker(self) -> None:
        index = self.tree.currentIndex()
        if self.stale or self.applying or self._chooser is not None or not index.isValid():
            return
        if not self.scope.is_open() or not self.model.node(index).directory:
            return
        folder = self.model.node(index).path
        chooser = _FolderTagChooser(self, folder)
        self._chooser = chooser
        chooser.accepted.connect(lambda: self._apply(folder, tuple(chooser.tag_ids)))
        chooser.finished.connect(lambda: setattr(self, "_chooser", None))
        chooser.show()

    def _apply(self, folder: Path, tag_ids: tuple[int, ...]) -> None:
        if self.stale or not tag_ids or not self.scope.is_open() or self._stop.is_set():
            return
        self._cancel.clear()
        self.tree.setEnabled(False)
        dialog = QDialog(self)
        dialog.setProperty("tagstudioWindow", "true")
        dialog.setWindowTitle(Translations["folder_tags.apply"])
        dialog.setWindowFlag(Qt.WindowType.WindowCloseButtonHint, on=False)
        dialog.setMinimumWidth(430)
        layout = QVBoxLayout(dialog)
        progress = LoadingProgress(dialog)
        token = object()
        progress.begin(token, LoadingStep(Translations["folder_tags.preparing"]))
        progress.show()
        layout.addWidget(progress)
        cancel = QPushButton(Translations["generic.cancel"], dialog)
        cancel.clicked.connect(lambda: (self._cancel.set(), cancel.setEnabled(False)))
        dialog.rejected.connect(self._cancel.set)
        layout.addWidget(cancel, alignment=Qt.AlignmentFlag.AlignRight)
        self._progress = dialog
        dialog.show()

        def report(examined: int, total: int) -> None:
            step = LoadingStep(Translations["folder_tags.writing"], examined, total)
            self._results.put(partial(progress.report, token, step))

        def write() -> None:
            try:
                result = self.scope.append_tags(
                    folder,
                    tag_ids,
                    cancelled=lambda: self._cancel.is_set() or self._stop.is_set(),
                    progress=report,
                )
            except Exception:
                logger.exception("Could not complete the folder tag task", folder=folder)
                result = FolderTagResult(reason="database_error")
            logger.info(
                "Folder tag task finished", root=self.scope.root, folder=folder, result=result
            )
            self._results.put(partial(self._show_result, result))

        self._requests.put(write)

    def _show_result(self, result: FolderTagResult) -> None:
        if self._progress is not None:
            self._progress.hide()
            self._progress.deleteLater()
            self._progress = None
        self.tree.setEnabled(True)
        if result.changed and self.scope.is_open():
            self.driver.refresh_management_view(preserve_previews=True)
            manager = self.driver.tag_manager
            if manager is not None and manager.isVisible():
                panel = manager.layout().content_widget
                if isinstance(panel, TagSearchPanel):
                    panel.update_items(panel.get_search_query())
        if result.reason in ("scope_changed", "rules_unavailable"):
            self.show_browse_error(result.reason)
        if result.total is None:
            summary = Translations["folder_tags.result_unknown"]
        elif result.total == 0 and result.reason is None:
            summary = Translations["folder_tags.empty"]
        else:
            summary = Translations.format(
                "folder_tags.result",
                completed=result.completed,
                changed=result.changed,
                unprocessed=result.unprocessed,
            )
        if result.reason is not None:
            summary += "\n\n" + Translations[f"folder_tags.reason.{result.reason}"]
        notice = QMessageBox(self)
        notice.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        notice.setProperty("tagstudioWindow", "true")
        notice.setWindowTitle(Translations["folder_tags.apply"])
        notice.setIcon(QMessageBox.Icon.Warning if result.reason else QMessageBox.Icon.Information)
        notice.setTextFormat(Qt.TextFormat.PlainText)
        notice.setText(summary)
        notice.setStandardButtons(QMessageBox.StandardButton.Ok)
        button = notice.button(QMessageBox.StandardButton.Ok)
        if button is not None:
            button.setText(Translations["generic.done"])
        notice.open()

    def entry_icon(self, node: _FolderNode) -> QIcon:
        ratio = self.tree.devicePixelRatioF()
        if not node.directory:
            key = node.path, ratio
            if (icon := self._file_icons.get(key)) is not None:
                self._file_icons.move_to_end(key)
                return icon
            visual = self._renderer.fallback(
                self.scope.root / node.path,
                (18, 18),
                ratio,
                self.driver.file_icon_settings,
                sample=True,
            )
            if not visual.pixmap.isNull():
                icon = QIcon(visual.pixmap)
                self._file_icons[key] = icon
                if len(self._file_icons) > 512:
                    self._file_icons.popitem(last=False)
                return icon
        kind = (
            QStyle.StandardPixmap.SP_DirIcon
            if node.directory
            else QStyle.StandardPixmap.SP_FileIcon
        )
        standard_key = kind, ratio
        if (standard := self._standard_icons.get(standard_key)) is None:
            standard = self.tree.style().standardIcon(kind)
            tint = {
                InterfaceTheme.MINIMAL_BLACK: "#737373",
                InterfaceTheme.SHOUJO: "#b86d86",
                InterfaceTheme.SHOUJO_2: "#ad6f87",
            }.get(self.driver.settings.interface_theme)
            if tint is not None:
                pixmap = standard.pixmap(self.tree.iconSize(), ratio)
                painter = QPainter(pixmap)
                painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceIn)
                painter.fillRect(pixmap.rect(), QColor(tint))
                painter.end()
                standard = QIcon(pixmap)
            self._standard_icons[standard_key] = standard
        return standard

    def refresh_interface_theme(self) -> None:
        self._standard_icons.clear()
        self._file_icons.clear()
        self.tree.setAlternatingRowColors(
            self.driver.settings.interface_theme is not InterfaceTheme.CLASSIC
        )
        self.tree.viewport().update()

    @override
    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() == Qt.Key.Key_Escape:
            self.close()
        else:
            super().keyPressEvent(event)

    @override
    def closeEvent(self, event: QCloseEvent) -> None:
        if self.applying and not self._invalidate:
            self._cancel.set()
            event.ignore()
            return
        self._stop.set()
        self._requests.put(None)
        self._poll.stop()
        self._menu.close()
        if self._chooser is not None:
            self._chooser.reject()
        self.closed.emit()
        super().closeEvent(event)
