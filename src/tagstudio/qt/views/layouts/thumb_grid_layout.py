# SPDX-FileCopyrightText: (c) TagStudio Contributors
# SPDX-License-Identifier: GPL-3.0-only


import math
from bisect import bisect_right
from collections.abc import Iterable
from itertools import pairwise
from pathlib import Path
from typing import TYPE_CHECKING, override

from PySide6.QtCore import QEvent, QObject, QPoint, QRect, QSize, Signal
from PySide6.QtWidgets import QLayout, QLayoutItem, QScrollArea

from tagstudio.core.constants import TAG_ARCHIVED, TAG_FAVORITE
from tagstudio.core.library.alchemy.enums import ItemType
from tagstudio.core.library.alchemy.models import Entry
from tagstudio.core.media_formats import media_kind_hint
from tagstudio.core.utils.types import unwrap
from tagstudio.qt.mixed.item_thumb import BadgeType, ItemThumb
from tagstudio.qt.music_cards import MediaCardMetadata
from tagstudio.qt.qt_file_renderer import FileVisual
from tagstudio.qt.views.layouts.grid_previews import GridPreviews

if TYPE_CHECKING:
    from tagstudio.qt.qt_driver import QtDriver


class _GridRows:
    """Map rows to IDs without allocating a tuple for every row in a large result."""

    def __init__(self, columns: int, boundaries: list[int], count: int) -> None:
        self.columns = columns
        self.starts = [0, *boundaries, count]
        self.row_starts = [0]
        for start, end in pairwise(self.starts):
            self.row_starts.append(self.row_starts[-1] + (end - start + columns - 1) // columns)

    def __len__(self) -> int:
        return self.row_starts[-1]

    def span(self, row: int) -> tuple[int, int]:
        group = bisect_right(self.row_starts, row) - 1
        start = self.starts[group] + (row - self.row_starts[group]) * self.columns
        return start, min(start + self.columns, self.starts[group + 1])

    def row_for_index(self, index: int) -> int:
        group = bisect_right(self.starts, index) - 1
        return self.row_starts[group] + (index - self.starts[group]) // self.columns


class ThumbGridLayout(QLayout):
    # QWidget's maximum dimension. Taller grids use a scaled scrollbar.
    MAX_HEIGHT = (1 << 24) - 1
    # Id of first visible entry
    visible_changed = Signal(int)

    def __init__(self, driver: QtDriver, scroll_area: QScrollArea) -> None:
        super().__init__(None)
        self.driver: QtDriver = driver
        self.scroll_area: QScrollArea = scroll_area

        self._item_thumbs: list[ItemThumb] = []
        self._items: list[QLayoutItem] = []

        self._entry_ids: list[int] = []
        self._group_boundaries: list[int] = []
        self._matched_tags: dict[int, tuple[str, ...]] = {}
        self._filename_term = ""
        self._tag_terms: tuple[str, ...] = ()
        self._rows: _GridRows | None = None
        self._scroll_adjustment = 0
        self._entries: dict[int, Entry] = {}
        self._disconnected: set[int] = set()
        # Tag.id -> {Entry.id}
        self._tag_entries: dict[int, set[int]] = {}
        self._entry_paths: dict[Path, int] = {}
        # Entry.id -> _items[index]
        self._entry_items: dict[int, int] = {}

        self._previews = GridPreviews(driver, self)
        self._previews.updated.connect(self._on_rendered)
        self._renderer = self._previews.renderer
        self._render_results = self._previews.images
        self._painted: dict[ItemThumb, FileVisual] = {}
        self._media_metadata = MediaCardMetadata(self)
        self._media_metadata.metadata_ready.connect(self._on_metadata_ready)

        # _entry_ids[StartIndex:EndIndex], per_row
        self._last_page_update: tuple[int, int, int, float, int] | None = None
        self._recheck_previews = False

        self._scroll_to: int | None = None
        self.scroll_area.viewport().installEventFilter(self)

    @override
    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if event.type() == QEvent.Type.DevicePixelRatioChange:
            self.refresh_file_icons()
        return super().eventFilter(watched, event)

    def scroll_to(self, entry_id: int):
        self._scroll_to = entry_id

    def set_entries(
        self,
        entry_ids: list[int],
        groups: dict[int, int] | None = None,
        matched_tags: dict[int, tuple[str, ...]] | None = None,
        *,
        filename_term: str = "",
        tag_terms: set[str] | None = None,
        preserve_previews: bool = False,
    ):
        matched_tags = matched_tags or {}
        tag_terms_in_grid = tuple(sorted(tag_terms or ()))
        boundaries = (
            [
                index
                for index, (previous, current) in enumerate(pairwise(entry_ids), 1)
                if groups.get(previous) != groups.get(current)
            ]
            if groups
            else []
        )
        if (
            preserve_previews
            and self._entry_ids == entry_ids
            and self._matched_tags == matched_tags
            and self._filename_term == filename_term
            and self._tag_terms == tag_terms_in_grid
            and self._group_boundaries == boundaries
        ):
            self._refresh_media_cards()
            return
        if not preserve_previews:
            self.scroll_area.verticalScrollBar().setValue(0)

        labels_changed = bool(self._matched_tags) != bool(matched_tags)
        self._entry_ids = entry_ids
        self._matched_tags = matched_tags
        self._filename_term = filename_term
        self._tag_terms = tag_terms_in_grid
        self._group_boundaries = boundaries
        self._rows = None
        for tile in self._item_thumbs:
            tile.set_filename_visibility(self._show_filename())
            if not preserve_previews or labels_changed:
                tile.set_matched_tags((), visible=bool(self._matched_tags))

        if preserve_previews and entry_ids:
            removed_ids = self._entries.keys() - set(entry_ids)
            root = unwrap(self.driver.lib.library_dir)
            for entry_id in removed_ids:
                self._entry_paths.pop(root / self._entries.pop(entry_id).path, None)
            for tagged_ids in self._tag_entries.values():
                tagged_ids.difference_update(removed_ids)
            self._last_page_update = None
            self.invalidate()
            return

        self._entries.clear()
        self._tag_entries.clear()
        self._entry_paths.clear()
        self._entry_items.clear()
        self._last_page_update = None
        self._recheck_previews = True
        self.invalidate()

    def refresh_file_icons(self) -> None:
        self._previews.clear()
        self._painted.clear()
        self._last_page_update = None
        self.invalidate()

    def refresh_preview_theme(self) -> None:
        self._previews.refresh_fallbacks()
        self.invalidate()

    def refresh_connections(self) -> None:
        self._last_page_update = None
        self.invalidate()

    def update_selected(self):
        for item_thumb in self._item_thumbs:
            value = item_thumb.item_id in self.driver._selected
            item_thumb.thumb_button.set_selected(value)

    def add_tags(self, entry_ids: Iterable[int], tag_ids: Iterable[int]):
        for tag_id in tag_ids:
            self._tag_entries.setdefault(tag_id, set()).update(entry_ids)

    def remove_tags(self, entry_ids: Iterable[int], tag_ids: Iterable[int]):
        for tag_id in tag_ids:
            self._tag_entries.setdefault(tag_id, set()).difference_update(entry_ids)

    def _fetch_entries(self, ids: Iterable[int]):
        ids = [id for id in ids if id not in self._entries]
        if not ids:
            return
        entries = self.driver.lib.get_entries(ids, skip_missing=True)
        for entry in entries:
            self._entry_paths[unwrap(self.driver.lib.library_dir) / entry.path] = entry.id
            self._entries[entry.id] = entry

        tag_ids = [TAG_ARCHIVED, TAG_FAVORITE]
        tag_entries = self.driver.lib.get_tag_entries(tag_ids, ids)
        for tag_id, entries in tag_entries.items():
            self._tag_entries.setdefault(tag_id, set()).update(entries)

    def _on_rendered(self, file_path: Path, visual: FileVisual) -> None:
        if (entry_id := self._entry_paths.get(file_path)) is not None:
            self._update_thumb(entry_id, visual, file_path)

    def _update_thumb(self, entry_id: int, visual: FileVisual, file_path: Path) -> None:
        index = self._entry_items.get(entry_id)
        if index is None:
            return
        tile = self._item_thumbs[index]
        if tile.rendered_path == file_path and self._painted.get(tile) is visual:
            return
        tile.update_thumb(visual.pixmap, file_path)
        side = self.driver.main_window.thumb_size
        tile.update_size(QSize(side, side))
        tile.set_extension(file_path, suppress=visual.suppress_badge)
        self._painted[tile] = visual

    def _show_filename(self) -> bool:
        return (
            self.driver.settings.show_filenames_in_grid
            or bool(self._filename_term)
            or bool(self._matched_tags)
        )

    def _visible_paths(self) -> list[Path]:
        root = self.driver.lib.library_dir
        if root is None:
            return []
        return [
            root / self._entries[entry_id].path
            for entry_id in self._entry_items
            if entry_id in self._entries
        ]

    def _refresh_media_cards(self, paths: list[Path] | None = None) -> None:
        paths = self._visible_paths() if paths is None else paths
        self._media_metadata.set_paths(
            path for path in paths if self._entry_paths.get(path) not in self._disconnected
        )
        for path in paths:
            self._update_card_metadata(path)

    def refresh_music_card_names(self) -> None:
        for path in self._visible_paths():
            self._update_card_metadata(path)

    def _on_metadata_ready(self, path: Path) -> None:
        self._update_card_metadata(path)
        kind = self._media_metadata.metadata(path).kind
        if kind is not None and kind != media_kind_hint(path):
            self._previews.update_fallback(path)

    def _update_card_metadata(self, path: Path) -> None:
        entry_id = self._entry_paths.get(path)
        if entry_id is None or (index := self._entry_items.get(entry_id)) is None:
            return
        tile = self._item_thumbs[index]
        metadata = self._media_metadata.metadata(path)
        use_title = self.driver.settings.music_card_metadata is True and self._show_filename()
        tile.set_filename_text(
            path, self._filename_term, music_label=metadata.music_label if use_title else None
        )
        tile.set_media_duration(path, metadata.duration)

    def update_filename_font(self, points: int) -> None:
        for tile in self._item_thumbs:
            tile.set_filename_font(points)
        self._last_page_update = None
        self.invalidate()

    def _item_thumb(self, index: int) -> ItemThumb:
        if w := getattr(self.driver, "main_window", None):
            base_size = (w.thumb_size, w.thumb_size)
        else:
            base_size = (128, 128)
        while index >= len(self._item_thumbs):
            show_filename = self._show_filename()
            item = ItemThumb(
                ItemType.ENTRY,
                self.driver.lib,
                self.driver,
                base_size,
                show_filename_label=show_filename,
            )
            item.set_matched_tags((), visible=bool(self._matched_tags))
            self._item_thumbs.append(item)
            self.addWidget(item)
        return self._item_thumbs[index]

    def _size(self, width: int) -> tuple[int, int, int]:
        if len(self._entry_ids) == 0:
            return 0, 0, 0
        spacing = self.spacing()

        _item_thumb = self._item_thumb(0)
        item = self._items[0]
        item_size = item.sizeHint()
        item_width = item_size.width()
        item_height = item_size.height()

        width_offset = item_width + spacing
        height_offset = item_height + spacing

        if width_offset == 0:
            return 0, 0, height_offset
        per_row = max(1, (width + spacing) // width_offset)

        return per_row, width_offset, height_offset

    def _row_spans(self, per_row: int) -> _GridRows:
        if self._rows is None or self._rows.columns != per_row:
            self._rows = _GridRows(per_row, self._group_boundaries, len(self._entry_ids))
        return self._rows

    @override
    def heightForWidth(self, arg__1: int) -> int:
        width = arg__1
        per_row, _, height_offset = self._size(width)
        if per_row == 0:
            return height_offset
        return min(self.MAX_HEIGHT, len(self._row_spans(per_row)) * height_offset - self.spacing())

    @override
    def setGeometry(self, arg__1: QRect) -> None:
        super().setGeometry(arg__1)
        rect = arg__1
        if len(self._entry_ids) == 0:
            self._scroll_to = None
            for item in self._item_thumbs:
                item.setGeometry(32_000, 32_000, 0, 0)
            self._painted.clear()
            self._previews.show((), (0, 0), 1.0, recheck=False)
            self._media_metadata.set_paths(())
            return

        per_row, width_offset, height_offset = self._size(rect.width())
        if not per_row or not height_offset:
            return
        rows = self._row_spans(per_row)
        view_height = self.scroll_area.viewport().height()
        bar = self.scroll_area.verticalScrollBar()
        logical_max = max(0, len(rows) * height_offset - self.spacing() - view_height)
        physical_max = min(logical_max, self.MAX_HEIGHT - view_height)
        if self._scroll_to is not None:
            target = self._scroll_to
            self._scroll_to = None
            try:
                index = self._entry_ids.index(target)
            except ValueError:
                pass
            else:
                value = min(logical_max, rows.row_for_index(index) * height_offset)
                bar.setMaximum(physical_max)
                bar.setValue(math.ceil(value * physical_max / max(1, logical_max)))

        physical_offset = min(bar.value(), physical_max)
        offset = physical_offset * logical_max // max(1, physical_max)
        adjustment = physical_offset - offset

        visible_rows = math.ceil((view_height + (offset % height_offset)) / height_offset)
        first_row = min(offset // height_offset, len(rows) - 1)
        self.visible_changed.emit(self._entry_ids[rows.span(first_row)[0]])

        # Keep one row on each side of the view ready for scrolling.
        first_buffered_row = max(0, first_row - 1)
        last_visible_row = min(len(rows), first_row + max(1, visible_rows))
        last_buffered_row = min(len(rows), last_visible_row + 1)
        start = rows.span(first_buffered_row)[0]
        end = rows.span(last_buffered_row - 1)[1]
        ratio = self.scroll_area.viewport().devicePixelRatioF()
        thumb_size = self.driver.main_window.thumb_size
        viewport = start, end, per_row, ratio, thumb_size
        delta = adjustment - self._scroll_adjustment
        self._scroll_adjustment = adjustment
        if viewport == self._last_page_update:
            if delta:
                for index in self._entry_items.values():
                    tile = self._item_thumbs[index]
                    tile.move(tile.x(), tile.y() + delta)
            return
        self._last_page_update = viewport

        # Reorder items so previously rendered rows will reuse same item_thumbs
        # When scrolling down top row gets moved to end of list
        _ = self._item_thumb(end - start - 1)
        for item_index, i in enumerate(range(start, end)):
            if i >= len(self._entry_ids):
                continue
            entry_id = self._entry_ids[i]
            if entry_id not in self._entry_items:
                continue
            prev_item_index = self._entry_items[entry_id]
            if item_index == prev_item_index:
                break
            diff = prev_item_index - item_index
            self._items = self._items[diff:] + self._items[:diff]
            self._item_thumbs = self._item_thumbs[diff:] + self._item_thumbs[:diff]
            break
        self._entry_items.clear()

        # Move unused item_thumbs off screen
        count = end - start
        for item in self._item_thumbs[count:]:
            item.setGeometry(32_000, 32_000, 0, 0)
            if self._painted.pop(item, None) is not None:
                item.update_thumb()

        base_size = (thumb_size, thumb_size)
        root = self.driver.lib.library_dir
        if root is None:
            return
        ids = self._entry_ids[start:end]
        obsolete = self._entries.keys() - set(ids)
        for entry_id in obsolete:
            self._entry_paths.pop(root / self._entries.pop(entry_id).path, None)
        if obsolete:
            for tagged in self._tag_entries.values():
                tagged.difference_update(obsolete)
        self._fetch_entries(ids)
        self._disconnected = self.driver.lib.get_disconnected_ids(ids)
        files: list[tuple[Path, int, str | None]] = []
        nearby: list[tuple[Path, int, str | None]] = []
        row = first_buffered_row
        row_start, row_end = rows.span(row)
        for item_index, entry_id in enumerate(ids):
            i = start + item_index
            if i >= row_end:
                row += 1
                row_start, row_end = rows.span(row)
            entry = self._entries.get(entry_id)
            if entry is None:
                # The watcher can remove a file between a query and the next paint.
                self._item_thumbs[item_index].setGeometry(32_000, 32_000, 0, 0)
                continue
            self._entry_items[entry_id] = item_index
            item_thumb = self._item_thumb(item_index)
            item = self._items[item_index]
            col = i - row_start
            item_x = width_offset * col
            item_y = height_offset * row + adjustment
            item_thumb.setGeometry(QRect(QPoint(item_x, item_y), item.sizeHint()))
            item_thumb.set_disconnected(entry_id in self._disconnected)
            file_path = root / entry.path
            if self._recheck_previews or item_thumb.item_id != entry_id:
                item_thumb.set_item(entry)
                item_thumb.set_matched_tags(
                    self._matched_tags.get(entry_id, ()),
                    visible=bool(self._matched_tags),
                    terms=self._tag_terms,
                )
            destination = files if first_row <= row < last_visible_row else nearby
            destination.append((file_path, entry_id, entry.custom_cover))

        files.extend(nearby)
        self._previews.show(
            files, base_size, ratio, recheck=self._recheck_previews,
            disconnected_ids=self._disconnected,
        )
        self._recheck_previews = False
        for path, entry_id, _cover in files:
            self._update_thumb(entry_id, self._render_results[path], path)
        self._refresh_media_cards([path for path, _, _ in files])

        # set_selected causes stutters making thumbs after selected not show for a frame
        # setting it after positioning thumbs fixes this
        for entry_id, item_index in self._entry_items.items():
            item_thumb = self._item_thumbs[item_index]
            item_thumb.thumb_button.set_selected(entry_id in self.driver._selected)

            item_thumb.assign_badge(BadgeType.ARCHIVED, entry_id in self._tag_entries[TAG_ARCHIVED])
            item_thumb.assign_badge(BadgeType.FAVORITE, entry_id in self._tag_entries[TAG_FAVORITE])

    @override
    def addItem(self, arg__1: QLayoutItem) -> None:
        self._items.append(arg__1)

    @override
    def count(self) -> int:
        return len(self._items)

    @override
    def hasHeightForWidth(self) -> bool:
        return True

    @override
    def itemAt(self, index: int) -> QLayoutItem:
        if index >= len(self._items):
            return None  # pyright: ignore[reportReturnType]
        return self._items[index]

    @override
    def sizeHint(self) -> QSize:
        self._item_thumb(0)
        return self._items[0].minimumSize()
