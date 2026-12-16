# SPDX-FileCopyrightText: (c) TagStudio Contributors
# SPDX-License-Identifier: MIT


import hashlib
import importlib
import inspect
import math
import pkgutil
from collections import OrderedDict
from collections.abc import Callable
from contextlib import nullcontext
from pathlib import Path
from threading import Lock
from time import monotonic
from typing import Literal

import structlog
from PIL import Image, ImageFile

from tagstudio.core.constants import FILE_ICON_SCALE
from tagstudio.core.enums import Theme
from tagstudio.core.library.alchemy.library import Library
from tagstudio.core.library.custom_covers import resolve_custom_cover
from tagstudio.core.media_formats import MediaKind, media_kind_hint
from tagstudio.core.media_types import MediaTypeGroup, MediaTypes, slugify
from tagstudio.core.query_lang.file_groups import SEARCH
from tagstudio.previews.base_preview import RENDER, BasePreview
from tagstudio.previews.effects import apply_overlay_color
from tagstudio.previews.file_version import FileVersion, file_version
from tagstudio.previews.gradients import four_corner_gradient
from tagstudio.previews.media_metadata import (
    cached_media_metadata,
    display_media_kind,
    media_request_current,
    read_media_metadata,
)
from tagstudio.previews.renderers.audio import is_standalone_audio
from tagstudio.previews.renderers.code import ShoujoCodeStyle
from tagstudio.previews.renderers.text import text_thumb
from tagstudio.previews.renderers.video import MATROSKA_SUFFIXES, video_preview_frame
from tagstudio.previews.windows_media import is_offline_file, windows_thumbnail
from tagstudio.qt.app_settings import (
    DEFAULT_CACHED_THUMB_RES,
    MAX_CACHED_THUMB_RES,
    MIN_CACHED_THUMB_RES,
    AppSettings,
    InterfaceTheme,
)
from tagstudio.qt.cache_manager import CacheManager
from tagstudio.qt.resource_manager import ResourceManager
from tagstudio.qt.views.styles.palette import UiColor

ImageFile.LOAD_TRUNCATED_IMAGES = True
Image.MAX_IMAGE_PIXELS = None


logger = structlog.get_logger(__name__)


# TODO: Allow user-created preview renderers from an external directory.
def _get_preview_renderers() -> list[type[BasePreview]]:
    """Discover all BasePreview subclasses in src/tagstudio/previews/renderers.

    Classes are sorted by their priority (descending), falling back to alphabetical order.
    """
    found: list[type[BasePreview]] = []
    from tagstudio.previews import renderers  # pyright: ignore

    for module_info in sorted(pkgutil.iter_modules(renderers.__path__), key=lambda m: m.name):
        module = importlib.import_module(f"{renderers.__name__}.{module_info.name}")
        for _, obj in inspect.getmembers(module, inspect.isclass):
            if (
                issubclass(obj, BasePreview)
                and obj is not BasePreview
                and obj.__module__ == module.__name__
            ):
                obj.register_types()
                found.append(obj)
                break

    found.sort(key=lambda cls: cls.priority, reverse=True)
    return found


MAX_ARCHIVE_PREVIEW_BYTES = 256 * 1024 * 1024


def is_archive_preview(filepath: Path) -> bool:
    """Distinguish archive image extraction from named document thumbnails."""
    ext = filepath.suffix.lower()
    # Both renderers can fall back to the first image anywhere in the archive.
    return any(MediaTypes.contains(group, ext, RENDER) for group in ("archive", "ebook"))


def load_cover_image(
    library_dir: Path | None, filename: str | None, *, management_dir: Path | None = None
) -> Image.Image | None:
    """Load the same validated cover for the grid and the inspector."""
    path = resolve_custom_cover(library_dir, filename, management_dir=management_dir)
    if path is None:
        return None
    try:
        with Image.open(path, formats=["WEBP"]) as image:
            if image.size == (512, 512):
                return image.convert("RGBA")
    except OSError, ValueError:
        logger.warning("Could not read custom cover", path=path)
    return None


def thumbnail_cache_name(
    filepath: Path,
    version: FileVersion | None = None,
    resolution: int = DEFAULT_CACHED_THUMB_RES,
) -> Path:
    if version is None:
        version = file_version(filepath)
    absolute_version = version[:3] if version else None
    hash_value = hashlib.shake_128(
        f"{filepath}\0{absolute_version}\0{resolution}".encode()
    ).hexdigest(12)
    return Path(f"{hash_value}.webp")


def legacy_thumbnail_cache_name(filepath: Path, version: FileVersion | None = None) -> Path:
    if version is None:
        version = file_version(filepath)
    mod_time = str(version[0]) if version else ""
    hash_value = hashlib.shake_128(f"{filepath}{mod_time}".encode()).hexdigest(8)
    return Path(f"{hash_value}.webp")


type ThumbnailStage = Literal["disk", "shell", "generate", "all"]

type _DecodeKey = tuple[Path, FileVersion, bool]
type _RecentPreviewKey = tuple[_DecodeKey, int, Theme, InterfaceTheme]


class FileRenderer:
    """A class for rendering image previews and thumbnails from files."""

    _rm: ResourceManager = ResourceManager()
    _preview_renderers: list[type[BasePreview]] = _get_preview_renderers()
    _thumbnail_locks = tuple(Lock() for _ in range(64))

    # Map of media group keys to preview renderer priorities.
    _media_group_priorities: dict[str, int] = {}
    for pr in _preview_renderers:
        _media_group_priorities[pr.media_type_name] = pr.priority

    # Map of media group name keys to preferred icons declared in preview renderers.
    _media_group_icons: dict[str, str] = {}
    for pr in _preview_renderers:
        _media_group_icons[pr.media_type_name] = pr.icon_name()

    for pr in _preview_renderers:
        logger.info(
            "[FileRenderer] Loaded Preview Renderer",
            name=pr.__name__,
            media_type=pr.media_type_name,
            priority=pr.priority,
        )

    def __init__(self, library: Library, settings: AppSettings) -> None:
        super().__init__()
        self.lib = library
        self.settings = settings

        self.icons: dict[tuple[str, UiColor, tuple[int, int], Theme, str], Image.Image] = {}
        self._recent_lock = Lock()
        self._failed_previews: OrderedDict[_DecodeKey, float] = OrderedDict()
        self._recent_previews: OrderedDict[_RecentPreviewKey, Image.Image] = OrderedDict()

    def _get_resource_id(self, url: Path) -> str:
        """Return the name of the icon resource to use for a file type.

        Special terms will return special resources.

        Args:
            url (Path): The file url to assess. "$LOADING" will return the loading graphic.
        """
        if (kind := display_media_kind(url)) is not None:
            return self._media_group_icons.get(kind, kind.value)
        ext = url.suffix.lower()
        groups = MediaTypes.find(ext, SEARCH)  # Fallback icons use the SEARCH context
        groups.sort(  # Sort by priority and most specific dot-separated subgroup.
            key=lambda g: (
                g.key.count("."),
                self._media_group_priorities.get(g.key, BasePreview.priority),
            ),
            reverse=True,
        )
        for group in groups:
            slug = slugify(self._media_group_icons.get(group.key, group.key))
            if self._rm.get(slug, silent_fail=True):
                return slug

        return "file_generic"

    def _get_icon(
        self, name: str, color: UiColor, size: tuple[int, int], theme: Theme
    ) -> Image.Image:
        key = name, color, size, theme, self.settings.interface_theme
        item = self.icons.get(key)
        if item is None:
            item = self._render_center_icon(name, color, size, theme)
            self.icons[key] = item
        return item

    def _render_center_icon(
        self, name: str, color: UiColor, size: tuple[int, int], theme: Theme
    ) -> Image.Image:
        """Render a centered fallback icon on a flat background."""
        icon = self._rm.get(name)
        assert isinstance(icon, Image.Image) or icon is None
        if not icon:
            icon = self._rm.file_generic

        icon_size = (
            max(1, int(size[0] // FILE_ICON_SCALE)),
            max(1, int(size[1] // FILE_ICON_SCALE)),
        )
        icon = icon.resize(icon_size)
        if self.settings.interface_theme is InterfaceTheme.MINIMAL_BLACK:
            paper, ink = "#fcfcfc", "#858585"
        elif self.settings.interface_theme.is_shoujo and color in (
            UiColor.THEME_LIGHT,
            UiColor.THEME_DARK,
        ):
            v1 = self.settings.interface_theme == InterfaceTheme.SHOUJO
            paper, ink = ("#fffbf9", "#bc8796") if v1 else ("#fdf6f5", "#c990a0")
        else:
            paper, ink = "black", "#00ff00"
        im = Image.new("RGBA", size, paper)
        im.paste(
            Image.new("RGB", icon_size, ink),
            ((size[0] - icon_size[0]) // 2, (size[1] - icon_size[1]) // 2),
            icon.getchannel(3),
        )
        return apply_overlay_color(im, color, theme) if paper == "black" else im

    def default_icon(
        self, filepath: Path, side: int, theme: Theme, *, check_file: bool = True
    ) -> Image.Image:
        """Build the original icon without looking up thumbnails or opening the file."""
        color = UiColor.THEME_LIGHT if theme == Theme.LIGHT else UiColor.THEME_DARK
        if check_file and not filepath.is_file():
            return self._get_icon("broken_link_icon", UiColor.RED, (side, side), theme)
        name = (
            "archive"
            if is_archive_preview(filepath) and not self.settings.allow_archive_previews
            else self._get_resource_id(filepath)
        )
        return self._get_icon(name, color, (side, side), theme)

    def can_auto_thumbnail(self, filepath: Path, *, is_thumb: bool) -> bool:
        if media_kind_hint(filepath) is not None:
            return True
        ext = filepath.suffix.lower() or filepath.stem.lower()
        if is_archive_preview(filepath):
            if not self.settings.allow_archive_previews:
                return False
            try:
                if filepath.stat().st_size > MAX_ARCHIVE_PREVIEW_BYTES:
                    return False
            except OSError:
                return False
        if (
            is_thumb
            and self.settings.interface_theme.is_shoujo
            and any(MediaTypes.contains(group, ext, RENDER) for group in ("code", "plaintext"))
        ):
            return False
        return any(
            MediaTypes.contains(preview.media_type_name, ext, RENDER)
            for preview in self._preview_renderers
        )

    def ignored_overlay(self, image: Image.Image) -> Image.Image:
        side = max(image.size)
        badge = self._rm.ignored.resize((math.ceil(side / 5), math.ceil(side / 5)))
        result = image.copy()
        result.paste(badge, (side // 18, side // 18), badge)
        return result

    def render_automatic_thumbnail(
        self,
        cache: CacheManager | None,
        timestamp: float,
        filepath: Path,
        size: tuple[int, int],
        dpi_scale: float,
        theme: Theme,
        *,
        is_thumb: bool,
        entry_id: int | None,
        current: Callable[[], bool],
        source_version: FileVersion | None = None,
        stage: ThumbnailStage = "all",
    ) -> Image.Image | None:
        """Return generated content only, keeping default icons out of the thumbnail cache."""
        if not current() or not self.can_auto_thumbnail(filepath, is_thumb=is_thumb):
            return None
        version = source_version if source_version is not None else file_version(filepath)
        if version is None:
            return None

        def still_current() -> bool:
            return current() and file_version(filepath) == version

        side = math.ceil(max(size) * dpi_scale)
        resolution = self.settings.cached_thumb_resolution if is_thumb else side
        if is_thumb and not MIN_CACHED_THUMB_RES <= resolution <= MAX_CACHED_THUMB_RES:
            resolution = DEFAULT_CACHED_THUMB_RES
        decode_key = (filepath, version, is_thumb)
        memory_key = (decode_key, resolution, theme, self.settings.interface_theme)
        if not is_thumb:
            cache = None
        bare_name = thumbnail_cache_name(filepath, version, resolution)
        name = bare_name if entry_id is None else Path(f"entry-{entry_id}-{bare_name}")
        previous_name = name
        managed = cache is not None and cache.managed_library is True and entry_id is not None
        # Managed caches follow their entry when an unchanged file and library are moved.
        # Unavailable identities use the existing absolute key and its prior compatibility.
        if managed and version[2] and version[3]:
            stable_hash = hashlib.shake_128(f"{version}\0{resolution}".encode()).hexdigest(12)
            name = Path(f"entry-{entry_id}-v2-{stable_hash}.webp")

        # Requests for different tiles may run concurrently. The same source waits for the first
        # decode and then rechecks the result, including across grid renderer instances.
        # A disk hit must never wait for an unrelated decoder sharing the same lock stripe.
        guard = self._thumbnail_locks[hash(filepath) % len(self._thumbnail_locks)]
        with nullcontext() if stage in {"disk", "shell"} else guard:
            if not still_current():
                return None
            image = None
            if stage == "shell":
                if is_offline_file(filepath):
                    return None
                image = windows_thumbnail(
                    filepath, resolution, resolution, cache_only=True
                ).image
                if image is not None and cache is not None and still_current():
                    cache.save_image(image, name, rendered_for=timestamp)
            elif cache is not None:
                image = self._read_cached_thumbnail(cache, name)
                if image is None and stage != "generate":
                    image = self._read_compatible_thumbnail(
                        cache, name, previous_name, bare_name, filepath, version, resolution,
                        entry_id, managed=managed,
                    )
                    if image is not None and still_current():
                        cache.save_image(image, name, rendered_for=timestamp)
            else:
                with self._recent_lock:
                    image = self._recent_previews.get(memory_key)
                    if image is not None:
                        self._recent_previews.move_to_end(memory_key)
            if image is None and stage in {"generate", "all"} and still_current():
                image = self._decode_thumbnail(
                    decode_key, resolution, dpi_scale, theme, still_current
                )
                if image is not None and still_current():
                    if cache is not None:
                        cache.save_image(image, name, rendered_for=timestamp)
                    elif resolution <= MAX_CACHED_THUMB_RES:
                        with self._recent_lock:
                            self._recent_previews[memory_key] = image
                            if len(self._recent_previews) > 8:
                                self._recent_previews.popitem(last=False)

        if image is None or not still_current():
            return None
        if not is_thumb:
            return image
        return four_corner_gradient(self._resize_image(image, (side, side)), (side, side))

    @staticmethod
    def read_historical_thumbnail(cache: CacheManager, entry_id: int) -> Image.Image | None:
        for path in cache.recent_entry_thumbnails(entry_id):
            try:
                with Image.open(path, formats=["WEBP"]) as source:
                    if max(source.size) <= MAX_CACHED_THUMB_RES:
                        return source.convert("RGBA")
            except (OSError, ValueError):
                continue
        return None

    @staticmethod
    def _read_cached_thumbnail(cache: CacheManager, name: Path) -> Image.Image | None:
        while cached := cache.get_file_path(name):
            try:
                with Image.open(cached, formats=["WEBP"]) as candidate:
                    if max(candidate.size) <= MAX_CACHED_THUMB_RES:
                        return candidate.convert("RGBA")
            except (OSError, ValueError) as error:
                logger.debug("Unreadable cached thumbnail", path=cached, error=error)
            if not cache.discard_image(cached):
                break
        return None

    def _read_compatible_thumbnail(
        self,
        cache: CacheManager,
        name: Path,
        previous_name: Path,
        bare_name: Path,
        filepath: Path,
        version: FileVersion,
        resolution: int,
        entry_id: int | None,
        *,
        managed: bool,
    ) -> Image.Image | None:
        keys = dict.fromkeys((previous_name, bare_name))
        for key in keys:
            if key != name and (image := self._read_cached_thumbnail(cache, key)) is not None:
                return image
        if not managed:
            return self._read_legacy_thumbnail(cache, filepath, version, resolution, entry_id)
        return None

    def _read_legacy_thumbnail(
        self,
        cache: CacheManager,
        filepath: Path,
        version: FileVersion,
        resolution: int,
        entry_id: int | None,
    ) -> Image.Image | None:
        legacy = legacy_thumbnail_cache_name(filepath, version)
        keys = (legacy,) if entry_id is None else (Path(f"entry-{entry_id}-{legacy}"), legacy)
        for key in keys:
            image = self._read_cached_thumbnail(cache, key)
            if image is not None and max(image.size) == resolution:
                return image
        return None

    def _decode_thumbnail(
        self,
        key: _DecodeKey,
        resolution: int,
        ratio: float,
        theme: Theme,
        current: Callable[[], bool],
    ) -> Image.Image | None:
        with self._recent_lock:
            if (retry_at := self._failed_previews.get(key)) is not None:
                if retry_at <= monotonic():
                    self._failed_previews.pop(key)
                else:
                    self._failed_previews.move_to_end(key)
                    return None
        filepath, _, is_thumb = key
        if is_offline_file(filepath):
            return None
        scale = 1.0 if is_thumb else ratio
        side = max(1, min(resolution, MAX_CACHED_THUMB_RES))
        native = windows_thumbnail(filepath, side, side)
        if native.image is not None:
            logger.debug("Windows thumbnail", source=native.status)
            return native.image
        if not current():
            return None
        with media_request_current.set(current):
            image = self._render(
                filepath, resolution, scale, theme, is_small=is_thumb, current=current
            )
        if image is None and current():
            with self._recent_lock:
                self._failed_previews[key] = monotonic() + 15
                if len(self._failed_previews) > 2048:
                    self._failed_previews.popitem(last=False)
        return image

    def clear_failed_previews(self) -> None:
        with self._recent_lock:
            self._failed_previews.clear()

    def render(
        self,
        cache: CacheManager | None,
        timestamp: float,
        filepath: Path | str,
        size: tuple[int, int],
        dpi_scale: float,
        theme: Theme = Theme.DARK,
        is_loading: bool = False,
        is_thumb: bool = False,
        cover_filename: str | None = None,
        entry_id: int | None = None,
    ):
        """Render a thumbnail or preview image.

        Args:
            cache (CacheManager | None): A cache manager instance.
            timestamp (float): The timestamp for which this job was dispatched.
            filepath (str | Path): The path of the file to render a thumbnail for.
            size (tuple[int, int]): The unmodified base size of the thumbnail.
            dpi_scale (float): The screen pixel ratio.
            theme (Theme): A theme enum to determine the light/dark theme.
            is_loading (bool): Is this a loading graphic?
            is_thumb (bool): Is this specifically a thumbnail? Use for specifying small variants.
            cover_filename: The cover basename stored on the library entry.
            entry_id: The owner of a generated thumbnail, when rendering a library card.
        """
        scaled_size = math.ceil(max(size[0], size[1]) * dpi_scale)
        theme_color: UiColor = UiColor.THEME_LIGHT if theme == Theme.LIGHT else UiColor.THEME_DARK
        if isinstance(filepath, str):
            filepath = Path(filepath)
        if cover_filename and not is_loading:
            cover = load_cover_image(
                self.lib.library_dir, cover_filename, management_dir=self.lib.management_dir
            )
            if cover is not None:
                side = max(1, min(scaled_size, 1024))
                return (
                    cover.resize((side, side), Image.Resampling.LANCZOS),
                    (math.ceil(side / dpi_scale), math.ceil(side / dpi_scale)),
                    timestamp,
                )
        archive_blocked = not self.settings.allow_archive_previews and is_archive_preview(filepath)

        def render_default(size: tuple[int, int]) -> Image.Image:
            return self._get_icon(self._get_resource_id(filepath), theme_color, size, theme)

        def render_unlinked(size: tuple[int, int]) -> Image.Image:
            return self._get_icon("broken_link_icon", UiColor.RED, size, theme)

        image: Image.Image | None = None
        # Try to get a non-loading thumbnail for the grid.
        if not is_loading and archive_blocked:
            icon_size = (scaled_size, scaled_size)
            image = (
                self._get_icon("archive", theme_color, icon_size, theme)
                if filepath.is_file()
                else render_unlinked(icon_size)
            )
        elif (
            not is_loading
            and is_thumb
            and self.settings.interface_theme.is_shoujo
            and media_kind_hint(filepath) is None
            and any(
                MediaTypes.contains(group, filepath.suffix.lower() or filepath.stem.lower(), RENDER)
                for group in ("code", "plaintext")
            )
        ):
            # Keep the manga grid quiet. Text and link contents remain in the inspector.
            icon_size = (scaled_size, scaled_size)
            image = render_default(icon_size) if filepath.is_file() else render_unlinked(icon_size)
        elif not is_loading and is_thumb and filepath and filepath != Path("."):
            image = self.render_automatic_thumbnail(
                cache,
                timestamp,
                filepath,
                size,
                dpi_scale,
                theme,
                is_thumb=True,
                entry_id=entry_id,
                current=lambda: True,
            )
            if image is None:
                image = self.default_icon(filepath, scaled_size, theme)
            if self.lib.is_ignored_entry(filepath):
                image = self.ignored_overlay(image)

        # A loading thumbnail (cached in memory)
        elif is_loading:
            # Initialize "Loading" thumbnail
            loading_thumb: Image.Image = self._get_icon(
                "thumb_loading", theme_color, (scaled_size, scaled_size), theme
            )
            image = loading_thumb.resize(
                (scaled_size, scaled_size), resample=Image.Resampling.BILINEAR
            )

        # A full preview image (never cached)
        elif not is_thumb:
            image = self._render(filepath, scaled_size, dpi_scale, theme)
            if not image:
                image = (
                    render_unlinked((512, 512))
                    if not filepath.is_file()
                    else render_default((512, 512))
                )

        # If the image couldn't be rendered, use a default media image.
        if not image:
            image = Image.new("RGBA", (128, 128), color="#FF00FF")
        elif image.mode != "RGBA":
            image = image.convert("RGBA")

        return (
            image,
            (math.ceil(scaled_size / dpi_scale), math.ceil(image.size[1] / dpi_scale)),
            timestamp,
        )

    def _render(
        self,
        filepath: Path,
        scaled_size: int,
        dpi_scale: float,
        theme: Theme = Theme.DARK,
        *,
        is_small: bool = False,
        current: Callable[[], bool] | None = None,
    ) -> Image.Image | None:
        """Render a preview at the requested pixel size."""
        image: Image.Image | None = None

        if filepath and filepath.is_file() and (current is None or current()):
            try:
                if (
                    is_archive_preview(filepath)
                    and filepath.stat().st_size > MAX_ARCHIVE_PREVIEW_BYTES
                ):
                    return None
                ext = filepath.suffix.lower() if filepath.suffix else filepath.stem.lower()
                kind = media_kind_hint(filepath)
                if ext in MATROSKA_SUFFIXES or kind is MediaKind.VIDEO:
                    frame = video_preview_frame(
                        filepath, acceleration=self.settings.video_thumbnail_acceleration
                    )
                    if frame:
                        return self._resize_image(frame.image, (scaled_size, scaled_size))
                if kind is not None:
                    if metadata := cached_media_metadata(filepath):
                        kind = metadata.kind or kind
                    elif kind is not MediaKind.AUDIO or not is_standalone_audio(filepath):
                        kind = read_media_metadata(filepath).kind or kind
                for preview in FileRenderer._preview_renderers:
                    preview_kind = preview.media_type_name
                    if kind is not None and preview_kind != kind:
                        continue
                    media_type: MediaTypeGroup | None = getattr(
                        MediaTypes, preview_kind, None
                    )
                    if media_type is None:
                        logger.error(
                            f"[FileRenderer] "
                            f"Attribute '{preview.media_type_name}' not registered with MediaTypes",
                        )
                        break

                    if kind is not None or media_type.contains(ext, RENDER):
                        if preview_kind == "video":
                            frame = video_preview_frame(
                                filepath, acceleration=self.settings.video_thumbnail_acceleration
                            )
                            image = frame.image if frame else None
                        elif (
                            not is_small
                            and self.settings.interface_theme.is_shoujo
                            and preview_kind in {"code", "plaintext"}
                        ):
                            image = text_thumb(
                                filepath, (scaled_size, scaled_size), ShoujoCodeStyle
                            )
                        else:
                            image = preview.render(
                                filepath=filepath,
                                is_small=is_small,
                                theme=theme,
                                size=(scaled_size, scaled_size),
                                dpi_scale=dpi_scale,
                            )
                        break

                if image:
                    image = self._resize_image(image, (scaled_size, scaled_size))
            except Exception as e:
                logger.error("[FileRenderer] Couldn't render thumbnail", filepath=filepath, error=e)
                image = None

        return image

    def _resize_image(self, image: Image.Image, size: tuple[int, int]) -> Image.Image:
        orig_x, orig_y = image.size
        new_x, new_y = size

        if orig_x > orig_y:
            new_x = size[0]
            new_y = math.ceil(size[1] * (orig_y / orig_x))
        elif orig_y > orig_x:
            new_y = size[1]
            new_x = math.ceil(size[0] * (orig_x / orig_y))

        resampling_method = (
            Image.Resampling.NEAREST
            if max(image.size[0], image.size[1]) < max(size)
            else Image.Resampling.BILINEAR
        )
        image = image.resize((new_x, new_y), resample=resampling_method)

        return image
