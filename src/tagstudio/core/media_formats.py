# SPDX-FileCopyrightText: (c) TagStudio Contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Filename hints shared by search, icons and the media preview pipeline."""

from enum import StrEnum
from pathlib import Path


class MediaKind(StrEnum):
    AUDIO = "audio"
    VIDEO = "video"


AUDIO_SUFFIX_GROUPS = (
    (".aac",),
    (".ac3",),
    (".aif", ".aiff"),
    (".aifc",),
    (".alac",),
    (".amr",),
    (".ape",),
    (".au",),
    (".caf",),
    (".dff",),
    (".dsf",),
    (".dts",),
    (".eac3",),
    (".flac",),
    (".m4a",),
    (".m4b",),
    (".m4p",),
    (".m4r",),
    (".mka",),
    (".mp3",),
    (".oga",),
    (".ogg",),
    (".opus",),
    (".tta",),
    (".w64",),
    (".wav", ".wave"),
    (".wma",),
    (".wv",),
)
VIDEO_SUFFIX_GROUPS = (
    (".3g2",),
    (".3gp",),
    (".asf",),
    (".avi",),
    (".f4v",),
    (".flv",),
    (".gifv",),
    (".hevc",),
    (".m2ts",),
    (".m4v",),
    (".mkv",),
    (".mov",),
    (".mp4",),
    (".mpeg",),
    (".mpg",),
    (".mpe",),
    (".mxf",),
    (".ogv",),
    (".qt",),
    (".rm",),
    (".rmvb",),
    (".vob",),
    (".webm",),
    (".wmv",),
)
AUDIO_SUFFIXES = frozenset(suffix for group in AUDIO_SUFFIX_GROUPS for suffix in group)
VIDEO_SUFFIXES = frozenset(suffix for group in VIDEO_SUFFIX_GROUPS for suffix in group)
# These suffixes belong to TypeScript source as well as MPEG transport streams.
TRANSPORT_OR_CODE_SUFFIXES = frozenset({".ts", ".mts"})


def has_transport_stream_packets(path: Path) -> bool:
    """Recognize repeated sync bytes in MPEG-TS, M2TS and RS204 packets."""
    try:
        with path.open("rb") as source:
            start = source.read(5 * 204)
    except OSError:
        return False
    return any(
        len(start) > offset + 4 * stride
        and all(start[offset + packet * stride] == 0x47 for packet in range(5))
        for offset, stride in ((0, 188), (4, 192), (0, 204))
    )


def media_kind_hint(path: Path) -> MediaKind | None:
    """Get a probable category before inspecting the container and streams."""
    suffix = path.suffix.lower()
    if suffix in AUDIO_SUFFIXES:
        return MediaKind.AUDIO
    if suffix in VIDEO_SUFFIXES or (
        suffix in TRANSPORT_OR_CODE_SUFFIXES and has_transport_stream_packets(path)
    ):
        return MediaKind.VIDEO
    return None
