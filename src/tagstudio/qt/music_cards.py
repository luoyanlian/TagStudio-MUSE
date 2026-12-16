# SPDX-FileCopyrightText: (c) TagStudio Contributors
# SPDX-License-Identifier: GPL-3.0-only

from collections import OrderedDict
from collections.abc import Iterable
from contextlib import suppress
from functools import partial
from pathlib import Path
from weakref import ref

from PySide6.QtCore import QObject, Qt, QThreadPool, Signal, Slot
from PySide6.QtWidgets import QDialog, QLabel, QPushButton, QVBoxLayout, QWidget

from tagstudio.i18n.translations import Translations
from tagstudio.previews.file_version import FileVersion, file_version
from tagstudio.previews.media_metadata import MediaMetadata, is_media_candidate, read_media_metadata

_MAX_ACTIVE_PROBES = 2
_MAX_CACHED_FILES = 8192


class MediaCardMetadata(QObject):
    """Probe visible candidates with bounded work and retain versioned results."""

    metadata_ready = Signal(object)
    _finished = Signal(object, object, object)

    def __init__(self, parent: QObject) -> None:
        super().__init__(parent)
        self._wanted: dict[Path, FileVersion] = {}
        self._active: dict[Path, FileVersion] = {}
        self._cache: OrderedDict[Path, tuple[FileVersion, MediaMetadata]] = OrderedDict()
        self._finished.connect(self._complete, Qt.ConnectionType.QueuedConnection)

    def set_paths(self, paths: Iterable[Path]) -> None:
        self._wanted = {
            path: version
            for path in paths
            if is_media_candidate(path) and (version := file_version(path)) is not None
        }
        self._start_pending()

    def metadata(self, path: Path) -> MediaMetadata:
        if (cached := self._cache.get(path)) is not None and cached[0] == self._wanted.get(path):
            self._cache.move_to_end(path)
            return cached[1]
        return MediaMetadata()

    def _start_pending(self) -> None:
        owner = ref(self)
        for path, version in self._wanted.items():
            if len(self._active) >= _MAX_ACTIVE_PROBES:
                break
            if path in self._active:
                continue
            if (cached := self._cache.get(path)) is not None and cached[0] == version:
                continue

            def load(candidate: Path, requested: FileVersion) -> None:
                metadata = read_media_metadata(candidate)
                if file_version(candidate) != requested:
                    metadata = MediaMetadata()
                if (current := owner()) is not None:
                    # The layout can be destroyed before an outstanding probe returns.
                    with suppress(RuntimeError):
                        current._finished.emit(candidate, requested, metadata)

            self._active[path] = version
            QThreadPool.globalInstance().start(partial(load, path, version))

    @Slot(object, object, object)
    def _complete(self, path: Path, version: FileVersion, metadata: MediaMetadata) -> None:
        self._active.pop(path, None)
        self._cache[path] = version, metadata
        self._cache.move_to_end(path)
        if len(self._cache) > _MAX_CACHED_FILES:
            self._cache.popitem(last=False)
        if self._wanted.get(path) == version:
            self.metadata_ready.emit(path)
        self._start_pending()


class MusicCardPreferenceDialog(QDialog):
    """Ask for an explicit global naming choice without blocking library loading."""

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.setObjectName("musicCardPreference")
        self.setWindowTitle(Translations["music_cards.prompt_title"])
        self.setMinimumWidth(340)
        self.choice: bool | None = None
        column = QVBoxLayout(self)
        message = QLabel(Translations["music_cards.prompt_message"], self)
        message.setWordWrap(True)
        column.addWidget(message)
        for name, choice in (("metadata", True), ("filename", False)):
            button = QPushButton(Translations[f"music_cards.prompt_{name}"], self)
            button.setObjectName(f"music_card_{name}")
            button.setAutoDefault(False)
            button.clicked.connect(partial(self._choose, choice))
            column.addWidget(button)

    def _choose(self, value: bool) -> None:
        self.choice = value
        self.accept()
