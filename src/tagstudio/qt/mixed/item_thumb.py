# SPDX-FileCopyrightText: (c) TagStudio Contributors
# SPDX-License-Identifier: GPL-3.0-only


from enum import Enum
from functools import wraps
from html import escape
from pathlib import Path
from typing import TYPE_CHECKING, override

import structlog
from PySide6.QtCore import QEvent, QMimeData, QSize, Qt, QUrl
from PySide6.QtGui import QAction, QDrag, QEnterEvent, QGuiApplication, QMouseEvent, QPixmap
from PySide6.QtWidgets import QBoxLayout, QCheckBox, QHBoxLayout, QLabel, QVBoxLayout, QWidget

from tagstudio.core.constants import TAG_ARCHIVED, TAG_FAVORITE
from tagstudio.core.library.alchemy.enums import ItemType
from tagstudio.core.library.alchemy.library import Library
from tagstudio.core.media_types import MediaTypes
from tagstudio.core.query_lang.exact import highlight_spans
from tagstudio.core.query_lang.file_groups import SEARCH
from tagstudio.core.utils.str_formatting import format_duration
from tagstudio.core.utils.types import unwrap
from tagstudio.i18n.platform_strings import open_file_str, trash_term
from tagstudio.i18n.translations import Translations
from tagstudio.previews.media_metadata import expects_duration_badge
from tagstudio.qt.app_settings import GridDoubleClickAction
from tagstudio.qt.themes import blend, minimal_black_enabled, sakura_style, shoujo_enabled
from tagstudio.qt.utils.file_opener import FileOpenerHelper, show_file_action_error
from tagstudio.qt.views.layouts.flow_layout import FlowWidget
from tagstudio.qt.views.thumb_button import ThumbButton

if TYPE_CHECKING:
    from tagstudio.core.library.alchemy.models import Entry
    from tagstudio.qt.qt_driver import QtDriver

logger = structlog.get_logger(__name__)


class BadgeType(Enum):
    FAVORITE = "Favorite"
    ARCHIVED = "Archived"


BADGE_TAGS = {
    BadgeType.FAVORITE: TAG_FAVORITE,
    BadgeType.ARCHIVED: TAG_ARCHIVED,
}


def badge_update_lock(func):
    """Prevent recursively triggering badge updates."""

    @wraps(func)
    def wrapper(self, *args, **kwargs):
        if self.driver.badge_update_lock:
            return

        self.driver.badge_update_lock = True
        try:
            func(self, *args, **kwargs)
        except Exception:
            raise
        finally:
            self.driver.badge_update_lock = False

    return wrapper


# TODO: Split to use MVC guidelines.
def _highlighted(text: str, spans: list[tuple[int, int]]) -> str:
    fragments: list[str] = []
    end = 0
    for start, stop in spans:
        fragments.append(escape(text[end:start]))
        fragments.append(
            '<span style="background-color:#ffdf78;color:#28211a;font-weight:bold">'
            + escape(text[start:stop])
            + "</span>"
        )
        end = stop
    fragments.append(escape(text[end:]))
    return "".join(fragments)


class ItemThumb(FlowWidget):
    """The thumbnail widget for a library item (Entry, Entry Group, etc.)."""

    small_text_style = (
        "background-color:rgba(0, 0, 0, 192);"
        "color:#FFFFFF;"
        "font-family:Oxanium;"
        "font-weight:bold;"
        "font-size:12px;"
        "border-radius:3px;"
        "padding-top: 4px;"
        "padding-right: 1px;"
        "padding-bottom: 1px;"
        "padding-left: 1px;"
    )

    med_text_style = (
        "background-color:rgba(0, 0, 0, 192);"
        "color:#FFFFFF;"
        "font-family:Oxanium;"
        "font-weight:bold;"
        "font-size:18px;"
        "border-radius:3px;"
        "padding-top: 4px;"
        "padding-right: 1px;"
        "padding-bottom: 1px;"
        "padding-left: 1px;"
    )

    def _badge_style(self, *, medium: bool = False) -> str:
        if minimal_black_enabled() or shoujo_enabled():
            size = 16 if medium else 11
            style = sakura_style()
            background, ink = "#303030", "#ffffff"
            if shoujo_enabled():
                background = blend(style.accent, style.ink, 0.48) if style else "#a96e86"
                ink = "#fff9fc"
            return (
                f"background-color:{background};color:{ink};font-weight:bold;"
                f"font-size:{size}px;border-radius:4px;padding:2px 4px;"
            )
        return self.med_text_style if medium else self.small_text_style

    def refresh_interface_theme(self) -> None:
        self.ext_badge.setStyleSheet(self._badge_style())
        self.count_badge.setStyleSheet(self._badge_style(medium=self._count_badge_medium))
        self._fit_bottom_badges()
        self.thumb_button.update()

    def __init__(
        self,
        mode: ItemType | None,
        library: Library,
        driver: QtDriver,
        thumb_size: tuple[int, int],
        show_filename_label: bool = False,
    ):
        super().__init__()
        self.lib = library
        self.mode: ItemType | None = mode
        self.driver = driver
        self.item_id: int = -1
        self.item_path: Path | None = None
        self.rendered_path: Path | None = None
        self._select_on_release: bool = False
        self.thumb_size: tuple[int, int] = thumb_size
        self.show_filename_label: bool = show_filename_label
        self.label_height = 12
        self.label_spacing = 4
        self.setMinimumSize(*thumb_size)
        self.setMaximumSize(*thumb_size)
        self.setMouseTracking(True)
        check_size = 24
        self.setFixedSize(
            thumb_size[0],
            thumb_size[1]
            + ((self.label_height + self.label_spacing) if show_filename_label else 0),
        )

        self.thumb_container = QWidget()
        self.base_layout = QVBoxLayout(self)
        self.base_layout.setContentsMargins(0, 0, 0, 0)
        self.base_layout.setSpacing(0)
        self.setLayout(self.base_layout)

        # +----------+
        # |   ARC FAV| Top Right: Favorite & Archived Badges
        # |          |
        # |          |
        # |EXT      #| Lower Left: File Type or Entry Group Icon
        # +----------+ Lower Right: Entry Group Count, Video Length, or Word Count
        #
        #   Filename   Underneath: (Optional) Filename

        # Thumbnail ============================================================

        # +----------+
        # |*--------*|
        # ||        ||
        # ||        ||
        # |*--------*|
        # +----------+
        self.thumb_layout = QVBoxLayout(self.thumb_container)
        self.thumb_layout.setObjectName("baseLayout")
        self.thumb_layout.setContentsMargins(0, 0, 0, 0)

        # +----------+
        # |[~~~~~~~~]|
        # |          |
        # |          |
        # |          |
        # +----------+
        self.top_layout = QHBoxLayout()
        self.top_layout.setObjectName("topLayout")
        self.top_layout.setContentsMargins(6, 6, 6, 6)
        self.top_container = QWidget()
        self.top_container.setLayout(self.top_layout)
        self.thumb_layout.addWidget(self.top_container)

        # +----------+
        # |[~~~~~~~~]|
        # |     ^    |
        # |     |    |
        # |     v    |
        # +----------+
        self.thumb_layout.addStretch(2)

        # +----------+
        # |[~~~~~~~~]|
        # |     ^    |
        # |     v    |
        # |[~~~~~~~~]|
        # +----------+
        self.bottom_layout = QHBoxLayout()
        self.bottom_layout.setObjectName("bottomLayout")
        self.bottom_layout.setContentsMargins(6, 6, 6, 6)
        self.bottom_layout.setSpacing(6)
        self.bottom_container = QWidget()
        self.bottom_container.setLayout(self.bottom_layout)
        self.thumb_layout.addWidget(self.bottom_container)

        self.thumb_button = ThumbButton(self.thumb_container, thumb_size, self.driver.settings)
        self.thumb_button.setFlat(True)
        self.thumb_button.setLayout(self.thumb_layout)
        self.thumb_button.setContextMenuPolicy(Qt.ContextMenuPolicy.ActionsContextMenu)

        self.opener = FileOpenerHelper(Path())
        self.open_file_action = QAction(Translations["file.open_file"], self)
        self.open_file_action.triggered.connect(self.opener.open_file)
        self.open_explorer_action = QAction(open_file_str(), self)
        self.open_explorer_action.triggered.connect(self.opener.open_explorer)
        self._disconnected = False

        self.delete_action = QAction(
            Translations.format("trash.context.ambiguous", trash_term=trash_term()),
            self,
        )

        def _on_delete():
            if self.item_id != -1 and self.item_path is not None:
                self.driver.delete_files_callback(self.item_path, self.item_id)

        self.delete_action.triggered.connect(lambda checked=False: _on_delete())

        self.thumb_button.addAction(self.open_file_action)
        self.thumb_button.addAction(self.open_explorer_action)
        self.thumb_button.addAction(self.delete_action)

        existing_tags = QAction(Translations["tags.apply_existing"], self)
        existing_tags.triggered.connect(
            lambda: (
                self.driver.open_existing_tag_picker(self.item_id) if self.item_id >= 0 else None
            )
        )
        self.thumb_button.addAction(existing_tags)
        self.clear_new_action = QAction(self)
        self.clear_new_action.setVisible(False)
        self.clear_new_action.triggered.connect(
            lambda: self.driver.clear_item_new_status(self.item_id)
        )
        self.thumb_button.context_opening.connect(self._configure_new_action)
        self.thumb_button.addAction(self.clear_new_action)
        cover_separator = QAction(self)
        cover_separator.setSeparator(True)
        self.thumb_button.addAction(cover_separator)
        self.cover_choose_action = QAction(Translations["cover.set"], self)
        self.cover_edit_action = QAction(Translations["cover.edit"], self)
        self.cover_reset_action = QAction(Translations["cover.reset"], self)
        self.cover_reveal_action = QAction(Translations["cover.reveal"], self)
        self.cover_choose_action.triggered.connect(
            lambda: self.driver.open_cover_editor(self.item_id)
        )
        self.cover_edit_action.triggered.connect(
            lambda: self.driver.open_cover_editor(self.item_id, reediting=True)
        )
        self.cover_reset_action.triggered.connect(
            lambda: self.driver.restore_default_cover(self.item_id)
        )
        self.cover_reveal_action.triggered.connect(lambda: self.driver.reveal_cover(self.item_id))
        for action in (
            self.cover_choose_action,
            self.cover_edit_action,
            self.cover_reset_action,
            self.cover_reveal_action,
        ):
            self.thumb_button.addAction(action)
            action.setEnabled(False)

        # Static Badges ========================================================

        # Item Type Badge ------------------------------------------------------
        # Used for showing the Entry Group icons.
        # Mutually exclusive with the File Extension Badge.
        self.item_type_badge = QLabel()
        self.item_type_badge.setObjectName("itemBadge")
        # self.item_type_badge.setPixmap(
        #     QPixmap.fromImage(
        #         ImageQt.ImageQt(
        #             ItemThumb.collation_icon_128.resize(
        #                 (check_size, check_size), Image.Resampling.BILINEAR
        #             )
        #         )
        #     )
        # )
        self.item_type_badge.setMinimumSize(check_size, check_size)
        self.item_type_badge.setMaximumSize(check_size, check_size)
        self.bottom_layout.addWidget(self.item_type_badge)

        # File Extension Badge -------------------------------------------------
        # Mutually exclusive with the File Extension Badge.
        self.ext_badge = QLabel()
        self._show_extension_badge = False
        self.ext_badge.setObjectName("extBadge")
        self.ext_badge.setStyleSheet(self._badge_style())
        self.bottom_layout.addWidget(self.ext_badge)
        self.bottom_layout.addStretch(2)

        # Count Badge ----------------------------------------------------------
        # Used for Entry Group counts, video length, word count, etc.
        self.count_badge = QLabel()
        self.count_badge.setObjectName("countBadge")
        self.count_badge.setText("-:--")
        self._count_badge_medium = False
        self.count_badge.setStyleSheet(self._badge_style())
        self.bottom_layout.addWidget(self.count_badge, alignment=Qt.AlignmentFlag.AlignBottom)
        self.top_layout.addStretch(2)

        # Intractable Badges ===================================================
        self.cb_container = QWidget()
        self.cb_layout = QHBoxLayout()
        self.cb_layout.setDirection(QBoxLayout.Direction.RightToLeft)
        self.cb_layout.setContentsMargins(0, 0, 0, 0)
        self.cb_layout.setSpacing(6)
        self.cb_container.setLayout(self.cb_layout)
        self.top_layout.addWidget(self.cb_container)

        self.badge_active: dict[BadgeType, bool] = {
            BadgeType.FAVORITE: False,
            BadgeType.ARCHIVED: False,
        }

        self.badges: dict[BadgeType, QCheckBox] = {}
        badge_icons = {
            BadgeType.FAVORITE: (
                ":/images/star_icon_empty_128.png",
                ":/images/star_icon_filled_128.png",
            ),
            BadgeType.ARCHIVED: (
                ":/images/box_icon_empty_128.png",
                ":/images/box_icon_filled_128.png",
            ),
        }
        for badge_type in BadgeType:
            icon_empty, icon_checked = badge_icons[badge_type]
            badge = QCheckBox()
            badge.setObjectName(badge_type.name)
            badge.setToolTip(badge_type.value)
            badge.setStyleSheet(
                f"QCheckBox::indicator{{width:{check_size}px;height:{check_size}px;"
                "border:none;border-radius:0;background:transparent;}"
                f"QCheckBox::indicator:unchecked{{image:url({icon_empty});}}"
                f"QCheckBox::indicator:checked{{image:url({icon_checked});}}"
            )
            badge.setMinimumSize(check_size, check_size)
            badge.setMaximumSize(check_size, check_size)
            badge.setHidden(True)

            badge.stateChanged.connect(lambda x, bt=badge_type: self.on_badge_check(bt))

            self.badges[badge_type] = badge
            self.cb_layout.addWidget(badge)

        # Filename Label =======================================================
        self.file_label = QLabel(Translations["generic.filename"], self)
        self.matched_tags_label = QLabel()
        self.matched_tags_label.setTextFormat(Qt.TextFormat.PlainText)
        self.matched_tags_label.setWordWrap(True)
        self.matched_tags_label.setHidden(True)
        self.set_filename_font(self.driver.settings.appearance.font_points)
        if not show_filename_label:
            self.file_label.setHidden(True)

        self.base_layout.addWidget(self.thumb_container)
        self.base_layout.addWidget(self.file_label)
        self.base_layout.addWidget(self.matched_tags_label)
        # NOTE: self.item_id seems to act as a reference here and does not need to be updated inside
        # QtDriver.update_thumbs() while item_thumb.delete_action does.
        # If this behavior ever changes, move this method back to QtDriver.update_thumbs().
        self._first_click: tuple[int, Path | None] | None = None
        self.thumb_button.pressed.connect(self._on_thumb_pressed)
        self.thumb_button.clicked.connect(self._on_thumb_clicked)
        self.thumb_button.double_clicked.connect(self._on_thumb_double_clicked)
        self.set_mode(mode)

    @property
    def is_favorite(self) -> bool:
        return self.badge_active[BadgeType.FAVORITE]

    @property
    def is_archived(self) -> bool:
        return self.badge_active[BadgeType.ARCHIVED]

    def toggle_item_selection(self):
        self.driver.toggle_item_selection(
            self.item_id,
            append=(QGuiApplication.keyboardModifiers() == Qt.KeyboardModifier.ControlModifier),
            bridge=(QGuiApplication.keyboardModifiers() == Qt.KeyboardModifier.ShiftModifier),
        )

    def _on_thumb_pressed(self) -> None:
        modifiers = QGuiApplication.keyboardModifiers()
        self._first_click = (
            (self.item_id, self.item_path)
            if modifiers == Qt.KeyboardModifier.NoModifier and self.mode == ItemType.ENTRY
            else None
        )
        ctrl = modifiers == Qt.KeyboardModifier.ControlModifier
        self._select_on_release = False
        if ctrl or not self.thumb_button.selected:
            self.toggle_item_selection()
        elif len(self.driver.selected) > 1:
            # Wait for release so clicking a selected item can still drag the existing selection
            self._select_on_release = True

    def _on_thumb_clicked(self) -> None:
        if self._select_on_release:
            self.toggle_item_selection()

    def _on_thumb_double_clicked(self) -> None:
        first_click, self._first_click = self._first_click, None
        if (
            self.mode != ItemType.ENTRY
            or self._disconnected
            or self.item_path is None
            or first_click != (self.item_id, self.item_path)
        ):
            return
        action = self.driver.settings.grid_double_click_action
        if action == GridDoubleClickAction.REVEAL:
            opened = self.opener.open_explorer()
        elif action == GridDoubleClickAction.OPEN:
            opened = self.opener.open_file(
                windows_start_command=self.driver.settings.windows_start_command
            )
        else:
            return
        if opened is False:
            show_file_action_error(self)

    def set_mode(self, mode: ItemType | None) -> None:
        self._show_extension_badge = False
        if mode is None:
            self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, on=True)
            self.thumb_button.unsetCursor()
            self.thumb_button.setHidden(True)
        elif mode == ItemType.ENTRY:
            self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, on=False)
            self.thumb_button.setCursor(Qt.CursorShape.PointingHandCursor)
            self.thumb_button.setHidden(False)
            self.cb_container.setHidden(False)
            # Count Badge depends on file extension (video length, word count)
            self.item_type_badge.setHidden(True)
            self._count_badge_medium = False
            self.count_badge.setStyleSheet(self._badge_style())
            self.count_badge.setHidden(True)
        elif mode == ItemType.ENTRY_GROUP:
            self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, on=False)
            self.thumb_button.setCursor(Qt.CursorShape.PointingHandCursor)
            self.thumb_button.setHidden(False)
            self.cb_container.setHidden(True)
            self._count_badge_medium = True
            self.count_badge.setStyleSheet(self._badge_style(medium=True))
            self.count_badge.setHidden(False)
            self.item_type_badge.setHidden(False)
        self.mode = mode
        self._fit_bottom_badges()

    def set_extension(self, filename: Path, *, suppress: bool = False) -> None:
        show_ext_badge = False

        ext = filename.suffix.lower()
        if ext and ext.startswith(".") is False:
            ext = "." + ext
        if ext and (
            not MediaTypes.contains("image.raster", ext, SEARCH)
            or MediaTypes.contains("image.raster.raw", ext, SEARCH)
            or MediaTypes.contains("image.vector", ext, SEARCH)
            or MediaTypes.contains("adobe.photoshop", ext, SEARCH)
            or ext
            in [
                ".apng",
                ".avif",
                ".exr",
                ".gif",
                ".jxl",
                ".webp",
            ]
        ):
            self.ext_badge.setText(ext[1:])
            show_ext_badge = True
        self._show_extension_badge = show_ext_badge and not suppress
        self._fit_bottom_badges()

    def set_media_duration(self, path: Path, seconds: float | None) -> None:
        hidden = not self._disconnected and seconds is None and not expects_duration_badge(path)
        visibility_changed = self.count_badge.isHidden() != hidden
        self.count_badge.setHidden(hidden)
        text = (
            Translations["connections.badge"] if self._disconnected
            else format_duration(seconds) if seconds is not None else "-:--"
        )
        text_changed = self.count_badge.text() != text
        if text_changed:
            self.count_badge.setText(text)
        if text_changed or visibility_changed:
            self._fit_bottom_badges()

    def _fit_bottom_badges(self) -> None:
        show_extension = self._show_extension_badge
        inset, gap = 6, 6
        if show_extension and not self.count_badge.isHidden():
            # Keep the duration legible when both labels compete in a Mini card.
            badges_width = self.ext_badge.sizeHint().width() + self.count_badge.sizeHint().width()
            if badges_width + 2 * inset + gap > self.thumb_size[0]:
                inset, gap = 3, 2
                show_extension = badges_width + 2 * inset + gap <= self.thumb_size[0]
        if self.bottom_layout.spacing() != gap:
            self.bottom_layout.setContentsMargins(inset, 6, inset, 6)
            self.bottom_layout.setSpacing(gap)
        self.ext_badge.setHidden(not show_extension)

    def set_count(self, count: str) -> None:
        if count:
            self.count_badge.setHidden(False)
            self.count_badge.setText(count)
        else:
            if self.mode == ItemType.ENTRY:
                self._show_extension_badge = False
                self.count_badge.setHidden(True)
                self._fit_bottom_badges()

    def set_filename_font(self, points: int) -> None:
        font = self.font()
        if points:
            font.setPointSize(points)
        else:
            font.setPixelSize(10)
        self.file_label.setFont(font)
        self.matched_tags_label.setFont(font)
        self.label_height = self.file_label.fontMetrics().height() if points else 12
        self.file_label.setMaximumHeight(self.label_height)
        self.matched_tags_label.setFixedHeight(self.label_height * 2)
        self.set_filename_visibility(self.show_filename_label)

    def set_filename_text(
        self, filename: Path, term: str = "", *, music_label: str | None = None
    ) -> None:
        name = filename.name
        if music_label:
            self.file_label.setTextFormat(Qt.TextFormat.PlainText)
            self.file_label.setText(music_label)
            self.file_label.setToolTip(f"<qt>{escape(music_label)}<br>{escape(name)}</qt>")
            return
        spans = highlight_spans(name, (term,)) if term else []
        if spans:
            self.file_label.setTextFormat(Qt.TextFormat.RichText)
            self.file_label.setToolTip(_highlighted(name, spans))
            start, end = spans[0]
            if (
                start
                and self.file_label.fontMetrics().horizontalAdvance(name[:end]) > self.thumb_size[0]
            ):
                name = "…" + name[start:]
                spans = highlight_spans(name, (term,))
            self.file_label.setText(_highlighted(name, spans))
        else:
            self.file_label.setTextFormat(Qt.TextFormat.PlainText)
            self.file_label.setText(name)
            self.file_label.setToolTip("")

    def set_filename_visibility(self, set_visible: bool):
        """Toggle the visibility of the filename label.

        Args:
            set_visible (bool): Show the filename, true or false.
        """
        self.file_label.setHidden(not set_visible)
        self.show_filename_label = set_visible
        self._update_tile_height()

    def set_matched_tags(
        self, names: tuple[str, ...], *, visible: bool, terms: tuple[str, ...] = ()
    ) -> None:
        if terms:
            text = " · ".join(_highlighted(name, highlight_spans(name, terms)) for name in names)
            self.matched_tags_label.setTextFormat(Qt.TextFormat.RichText)
        else:
            text = " · ".join(names)
            self.matched_tags_label.setTextFormat(Qt.TextFormat.PlainText)
        self.matched_tags_label.setText(text)
        self.matched_tags_label.setToolTip(text if terms else escape(text))
        if visible == self.matched_tags_label.isHidden():
            self.matched_tags_label.setHidden(not visible)
            self._update_tile_height()

    def _update_tile_height(self) -> None:
        height = self.thumb_size[1]
        if self.show_filename_label:
            height += self.label_height + self.label_spacing
        if not self.matched_tags_label.isHidden():
            height += self.label_height * 2
        self.setFixedHeight(height)

    def update_thumb(self, image: QPixmap | None = None, file_path: Path | None = None):
        """Update attributes of a thumbnail element."""
        self.thumb_button.setIcon(image if image else QPixmap())
        self.rendered_path = file_path

    def update_size(self, size: QSize):
        """Updates attributes of a thumbnail element.

        Args:
            size (QSize): The new thumbnail size to set.
        """
        width_changed = self.thumb_size[0] != size.width()
        self.thumb_size = size.width(), size.height()
        self.thumb_button.setIconSize(size)
        self.thumb_button.setMinimumSize(size)
        self.thumb_button.setMaximumSize(size)
        if width_changed:
            self._fit_bottom_badges()

    def set_item(self, entry: Entry):
        self.set_item_id(entry.id)
        path = unwrap(self.lib.library_dir) / entry.path
        self.set_item_path(path)
        has_cover = bool(entry.custom_cover)
        self.cover_choose_action.setText(
            Translations["cover.replace" if has_cover else "cover.set"]
        )
        self.cover_choose_action.setEnabled(True)
        for action in (self.cover_edit_action, self.cover_reset_action, self.cover_reveal_action):
            action.setEnabled(has_cover)

    def set_disconnected(self, missing: bool) -> None:
        if self._disconnected == missing:
            return
        self._disconnected = missing
        for action in (self.open_file_action, self.open_explorer_action, self.delete_action):
            action.setEnabled(not missing)
        hint = Translations["connections.unavailable"] if missing else ""
        self.thumb_button.setToolTip(hint)
        self.thumb_button.setAccessibleDescription(hint)

    def _configure_new_action(self) -> None:
        if self.item_id is None or self.item_id < 0 or self.lib.library_dir is None:
            self.clear_new_action.setVisible(False)
            return
        ids = self.driver.selected if self.item_id in self.driver.selected else [self.item_id]
        self.clear_new_action.setText(
            Translations["management.clear_selected" if len(ids) > 1 else "management.clear_entry"]
        )
        self.clear_new_action.setVisible(self.lib.has_new_status(ids))

    def set_item_id(self, item_id: int):
        self.item_id = item_id

    def set_item_path(self, path: Path):
        """Set the absolute filepath for the item. Used for locating on disk."""
        self.item_path = path
        self.opener.set_filepath(path)

    def assign_badge(self, badge_type: BadgeType, value: bool) -> None:
        mode = self.mode
        # blank mode to avoid recursive badge updates
        badge = self.badges[badge_type]
        self.badge_active[badge_type] = value
        if badge.isChecked() != value:
            self.mode = None
            badge.setChecked(value)
            badge.setHidden(not value)
            self.mode = mode

    def show_check_badges(self, show: bool):
        if self.mode != ItemType.TAG_GROUP:
            for badge_type, badge in self.badges.items():
                is_hidden = not (show or self.badge_active[badge_type])
                badge.setHidden(is_hidden)

    @override
    def enterEvent(self, event: QEnterEvent) -> None:
        self.show_check_badges(show=True)
        return super().enterEvent(event)

    @override
    def leaveEvent(self, event: QEvent) -> None:
        self.show_check_badges(show=False)
        return super().leaveEvent(event)

    @badge_update_lock
    def on_badge_check(self, badge_type: BadgeType):
        if self.mode is None:
            return

        toggle_value = self.badges[badge_type].isChecked()
        self.badge_active[badge_type] = toggle_value
        badge_values: dict[BadgeType, bool] = {badge_type: toggle_value}
        # TODO: Ensure that self.item_id is always an integer. During tests, it is currently None.
        # This issue should be addressed by either fixing the test setup or modifying the
        # self.driver.update_badges() method.
        self.driver.update_badges(badge_values, self.item_id)

    def toggle_item_tag(
        self,
        entry_id: int,
        toggle_value: bool,
        tag_id: int,
    ):
        selected = self.driver._selected
        if len(selected) == 1 and entry_id in selected:
            self.driver.main_window.preview_panel.containers.update_toggled_tag(
                tag_id, toggle_value
            )

    @override
    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if event.buttons() is not Qt.MouseButton.LeftButton:
            return
        if self._disconnected:
            return

        drag = QDrag(self.driver)
        paths: list[QUrl] = []
        mimedata = QMimeData()

        selected_ids = self.driver.selected
        missing_ids = self.lib.get_disconnected_ids(selected_ids)

        for entry_id in selected_ids:
            entry = self.lib.get_entry(entry_id)
            if not entry or entry_id in missing_ids:
                continue

            url = QUrl.fromLocalFile(Path(unwrap(self.lib.library_dir)) / entry.path)
            paths.append(url)

        if not paths:
            return
        mimedata.setUrls(paths)
        drag.setMimeData(mimedata)
        drag.exec(Qt.DropAction.CopyAction)
        logger.info("[ItemThumb] Dragging Files:", entry_ids=selected_ids)
