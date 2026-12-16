# SPDX-FileCopyrightText: (c) TagStudio Contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Extension rules for file icons. They do not select a media decoder."""

from collections.abc import Iterator, Mapping
from enum import StrEnum

from tagstudio.core.media_formats import AUDIO_SUFFIXES, VIDEO_SUFFIXES, MediaKind


class IconCategory(StrEnum):
    DOCUMENT = "document"
    IMAGE = "image"
    MEDIA = "media"
    ARCHIVE = "archive"
    MODEL = "model"
    PROGRAM = "program"
    OTHER = "other"


DEFAULT_CLASSIFICATION_VERSION = 1
_DEFAULT_SUFFIXES = {
    IconCategory.DOCUMENT: "txt log md pdf doc docx odt rtf xls xlsx csv ods ppt pptx epub",
    IconCategory.IMAGE: "jpg jpeg png webp gif bmp svg ico psd psb tif tiff avif heic apng",
    IconCategory.MEDIA: "srt ass vtt",
    IconCategory.ARCHIVE: "zip 7z rar tar gz bz2 xz tgz tar.gz tar.bz2 tar.xz",
    IconCategory.MODEL: "fbx obj pmx pmd blend gltf glb dae stl 3mf vmd bvh",
    IconCategory.PROGRAM: (
        "exe com msi msix apk xapk apks dll so py js cpp bat ps1 json xml yaml yml ini "
        "toml db sqlite sql ttf otf woff woff2"
    ),
}
DEFAULT_CATEGORIES = {
    suffix: category
    for category, suffixes in _DEFAULT_SUFFIXES.items()
    for suffix in suffixes.split()
}
DEFAULT_CATEGORIES.update(
    {suffix[1:]: IconCategory.MEDIA for suffix in AUDIO_SUFFIXES | VIDEO_SUFFIXES}
)
_INVALID_CHARACTERS = frozenset('<>:"/\\|?*')


def normalize_suffix(value: str) -> str:
    """Normalize an entered suffix without accepting a path or wildcard."""
    suffix = value.strip().lstrip(".").strip().lower()
    if (
        not suffix
        or any(not part.strip() for part in suffix.split("."))
        or any(char in _INVALID_CHARACTERS or not char.isprintable() for char in suffix)
    ):
        raise ValueError("Invalid file suffix.")
    return suffix


def _suffixes(filename: str) -> Iterator[str]:
    """Yield compound candidates in descending specificity, without editing the name."""
    name = filename.lstrip(".").lower()
    if not name.endswith("."):
        for index, char in enumerate(name):
            if char == ".":
                yield name[index + 1 :]


def classify(
    filename: str,
    overrides: Mapping[str, IconCategory | None],
    *,
    media_kind: MediaKind | None = None,
) -> tuple[IconCategory, str]:
    """Return the category and display suffix for a filename."""
    suffix = ""
    for suffix in _suffixes(filename):
        if suffix in overrides:
            return overrides[suffix] or IconCategory.OTHER, suffix
        if category := DEFAULT_CATEGORIES.get(suffix):
            return category, suffix
    if media_kind is not None:
        return IconCategory.MEDIA, suffix
    return IconCategory.OTHER, suffix


def effective_categories(overrides: Mapping[str, IconCategory | None]) -> dict[str, IconCategory]:
    """Combine shipped defaults and user overrides for the settings list."""
    return DEFAULT_CATEGORIES | {
        suffix: category or IconCategory.OTHER for suffix, category in overrides.items()
    }


def match_custom_suffix(
    filename: str, classification_suffix: str, custom_icons: Mapping[str, object]
) -> str | None:
    """Match the most specific custom icon without shadowing a longer classification."""
    for suffix in _suffixes(filename):
        if len(suffix) < len(classification_suffix):
            break
        if suffix in custom_icons:
            return suffix
    return None
