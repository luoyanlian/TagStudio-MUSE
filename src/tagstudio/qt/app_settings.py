# SPDX-FileCopyrightText: (c) TagStudio Contributors
# SPDX-License-Identifier: GPL-3.0-only


import platform
from datetime import datetime
from enum import Enum, StrEnum
from os import fsync, getenv
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Literal, override

import structlog
import toml
from pydantic import BaseModel, Field, PrivateAttr, field_validator

from tagstudio.core.enums import ShowFilepathOption, TagClickActionOption, Theme
from tagstudio.core.library.alchemy.enums import SortingModeEnum
from tagstudio.i18n.translations import AUTOMATIC_LANGUAGE, LANGUAGES

logger = structlog.get_logger(__name__)

DEFAULT_GLOBAL_SETTINGS_PATH = (
    Path(getenv("APPDATA") or (Path.home() / "AppData" / "Roaming")) / "TagStudio" / "settings.toml"
    if platform.system() == "Windows"
    else Path.home() / ".config" / "TagStudio" / "settings.toml"
)

DEFAULT_THUMB_CACHE_SIZE = 500  # Number in MiB
DEFAULT_SEARCH_PAGE_SIZE = 30
SEARCH_PAGE_SIZES = (15, 30, 50, 100)
type SearchPageSize = int | Literal["unlimited"]

MIN_THUMB_CACHE_SIZE = 10  # Number in MiB

# See: https://pillow.readthedocs.io/en/stable/handbook/image-file-formats.html#webp-saving
DEFAULT_CACHED_THUMB_QUALITY = 80  # WebP Compression Quality
MIN_CACHED_THUMB_RES = 32  # Pixels
MAX_CACHED_THUMB_RES = 1024  # Pixels
DEFAULT_CACHED_THUMB_RES = 256  # Pixels
DEFAULT_PREVIEW_BORDER_COLOR = "#808080"
DEFAULT_PREVIEW_BORDER_WIDTH = 2
MAX_PREVIEW_BORDER_WIDTH = 8


class InterfaceTheme(StrEnum):
    CLASSIC = "classic"
    SHOUJO = "shoujo"
    SHOUJO_2 = "shoujo-2"
    MINIMAL_BLACK = "minimal-black"

    @property
    def is_shoujo(self) -> bool:
        return self in (InterfaceTheme.SHOUJO, InterfaceTheme.SHOUJO_2)


class GridDoubleClickAction(StrEnum):
    REVEAL = "reveal"
    OPEN = "open"
    DISABLED = "disabled"


class PreviewClickAction(StrEnum):
    REVEAL = "reveal"
    DISABLED = "disabled"


class TomlEnumEncoder(toml.TomlEncoder):
    @override
    def dump_value(self, v):  # pyright: ignore[reportMissingParameterType]
        if isinstance(v, Enum):
            return super().dump_value(v.value)
        return super().dump_value(v)


# NOTE: pydantic also has a BaseSettings class (from pydantic-settings) that allows any settings
# properties to be overwritten with environment variables. As TagStudio is not currently using
# environment variables, this was not based on that, but that may be useful in the future.
class AppearanceSettings(BaseModel):
    font_family: str = ""
    font_color: str = ""
    font_points: int = Field(default=0, ge=0, le=32)
    background_color: str = ""
    background_image: str = ""
    ui_background_opacity: int = Field(default=65, ge=0, le=100)
    background_veil_strength: int = Field(default=70, ge=0, le=100)
    blur_level: int = Field(default=0, ge=0, le=10)
    preview_border_color: str = DEFAULT_PREVIEW_BORDER_COLOR
    preview_border_width: int = Field(
        default=DEFAULT_PREVIEW_BORDER_WIDTH, ge=0, le=MAX_PREVIEW_BORDER_WIDTH
    )


class AppSettings(BaseModel):
    _has_saved_profile: bool = PrivateAttr(default=False)
    appearance: AppearanceSettings = Field(default_factory=AppearanceSettings)
    interface_theme: InterfaceTheme = InterfaceTheme.MINIMAL_BLACK
    language: str = AUTOMATIC_LANGUAGE
    open_last_loaded_on_startup: bool = Field(default=True)
    allow_archive_previews: bool = Field(default=False)
    thumb_cache_size: float = Field(default=DEFAULT_THUMB_CACHE_SIZE)
    cached_thumb_quality: int = Field(default=DEFAULT_CACHED_THUMB_QUALITY)
    cached_thumb_resolution: int = Field(default=DEFAULT_CACHED_THUMB_RES)
    autoplay: bool = False
    video_thumbnail_acceleration: Literal["auto", "on", "off"] = "on"
    default_sorting_mode: SortingModeEnum = SortingModeEnum.MODIFIED
    default_sorting_ascending: bool = False
    scan_files_on_open: bool = Field(default=True)
    watch_library: bool = Field(default=True)
    loop: bool = Field(default=True)
    show_filenames_in_grid: bool = Field(default=True)
    search_page_size: SearchPageSize = DEFAULT_SEARCH_PAGE_SIZE
    page_size: int = Field(default=100)
    infinite_scroll: bool = Field(default=True)
    show_filepath: ShowFilepathOption = Field(default=ShowFilepathOption.DEFAULT)
    tag_click_action: TagClickActionOption = Field(default=TagClickActionOption.DEFAULT)
    grid_double_click_action: GridDoubleClickAction = GridDoubleClickAction.OPEN
    preview_click_action: PreviewClickAction = PreviewClickAction.REVEAL
    path_click_action: PreviewClickAction = PreviewClickAction.REVEAL
    preview_right_double_click_action: GridDoubleClickAction = GridDoubleClickAction.OPEN
    music_card_metadata: bool | None = None
    first_run_configured: bool = False
    edit_tag_on_create: bool = Field(default=False)
    edit_field_on_add: bool = Field(default=True)
    keep_suggest_boxes_open: bool = Field(default=True)
    dont_create_items_on_enter: bool = Field(default=False)
    sort_added_tags_last: bool = Field(default=True)
    invert_suggest_box_scroll: bool = Field(default=False)
    theme: Theme = Field(default=Theme.SYSTEM)
    windows_start_command: bool = Field(default=False)

    date_format: str = Field(default="%x")
    hour_format: bool = Field(default=True)
    zero_padding: bool = Field(default=True)

    loaded_from: Path = Field(default=DEFAULT_GLOBAL_SETTINGS_PATH, exclude=True)

    @field_validator("video_thumbnail_acceleration", mode="before")
    @classmethod
    def normalize_acceleration(cls, value: object) -> object:
        return value if value in ("auto", "on", "off") else "on"

    @field_validator("default_sorting_mode", mode="before")
    @classmethod
    def normalize_sorting_mode(cls, value: object) -> SortingModeEnum:
        try:
            return SortingModeEnum(value)
        except ValueError:
            return SortingModeEnum.MODIFIED

    @field_validator("search_page_size", mode="before")
    @classmethod
    def normalize_search_page_size(cls, value: object) -> SearchPageSize:
        if value == "unlimited":
            return "unlimited"
        if isinstance(value, int) and value in SEARCH_PAGE_SIZES:
            return value
        return DEFAULT_SEARCH_PAGE_SIZE

    @field_validator("language", mode="before")
    @classmethod
    def normalize_language(cls, value: object) -> str:
        if isinstance(value, str) and value in LANGUAGES:
            return value
        return AUTOMATIC_LANGUAGE

    @field_validator("interface_theme", mode="before")
    @classmethod
    def migrate_removed_theme(cls, value: object) -> object:
        if isinstance(value, str) and value.startswith("custom:"):
            return InterfaceTheme.SHOUJO
        return value

    @field_validator("preview_right_double_click_action")
    @classmethod
    def validate_preview_double_click(
        cls, value: GridDoubleClickAction
    ) -> GridDoubleClickAction:
        if value is GridDoubleClickAction.DISABLED:
            return GridDoubleClickAction.OPEN
        return value

    @property
    def has_saved_profile(self) -> bool:
        return self._has_saved_profile or self.first_run_configured

    @staticmethod
    def read_settings(path: Path = DEFAULT_GLOBAL_SETTINGS_PATH) -> AppSettings:
        if path.exists():
            try:
                filecontents = path.read_text(encoding="utf-8-sig")
            except UnicodeDecodeError:
                # Older releases wrote TOML in the system's default encoding.
                filecontents = path.read_text()
            if filecontents.strip():
                logger.info("[Settings] Reading Global Settings File", path=path)
                settings_data = toml.loads(filecontents)
                appearance = settings_data.get("appearance")
                if isinstance(appearance, dict) and "blur_level" not in appearance:
                    legacy_blur = appearance.get("blur")
                    if isinstance(legacy_blur, int):
                        appearance["blur_level"] = round(max(0, min(32, legacy_blur)) * 10 / 32)
                settings = AppSettings.model_validate(settings_data | {"loaded_from": path})
                settings._has_saved_profile = bool(settings_data.keys() - {"first_run_configured"})
                return settings

        return AppSettings(loaded_from=path)

    def save(self, path: Path | None = None) -> None:
        if path is None:
            path = self.loaded_from
        staged_path: Path | None = None
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=path.parent, delete=False
            ) as staged:
                staged_path = Path(staged.name)
                toml.dump(self.model_dump(), staged, encoder=TomlEnumEncoder())
                staged.flush()
                fsync(staged.fileno())
            staged_path.replace(path)
        except OSError as error:
            logger.error("[Settings] Could not save configuration.", path=path, error=error)
            raise
        finally:
            if staged_path is not None:
                staged_path.unlink(missing_ok=True)

    @property
    def datetime_format(self) -> str:
        date_format = self.date_format
        is_24h = self.hour_format
        hour_format = "%H:%M:%S" if is_24h else "%I:%M:%S %p"
        zero_padding = self.zero_padding
        zero_padding_symbol = ""

        if not zero_padding:
            zero_padding_symbol = "#" if platform.system() == "Windows" else "-"
            date_format = date_format.replace("%d", f"%{zero_padding_symbol}d").replace(
                "%m", f"%{zero_padding_symbol}m"
            )
            hour_format = hour_format.replace("%H", f"%{zero_padding_symbol}H").replace(
                "%I", f"%{zero_padding_symbol}I"
            )
        return f"{date_format}, {hour_format}"

    def format_datetime(self, dt: datetime) -> str:
        return datetime.strftime(dt, self.datetime_format)
