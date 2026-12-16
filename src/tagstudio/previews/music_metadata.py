# SPDX-FileCopyrightText: (c) TagStudio Contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Format audio metadata for display in file-card captions."""

from io import BytesIO
from pathlib import Path
from unicodedata import category

from mutagen._util import MutagenError
from mutagen.id3 import ID3

from tagstudio.core.media_formats import AUDIO_SUFFIXES

MUSIC_SUFFIXES = frozenset(suffix[1:] for suffix in AUDIO_SUFFIXES)
_MAX_LABEL_FIELD = 160


def _display_text(value: object) -> str:
    if not isinstance(value, str):
        return ""
    visible = "".join(
        " " if character.isspace() else character
        for character in value
        if character.isspace() or category(character) not in {"Cc", "Cf", "Cs"}
    )
    return " ".join(visible.split())[:_MAX_LABEL_FIELD].rstrip()


def display_music_field(value: object) -> str | None:
    if isinstance(value, list | tuple):
        names = dict.fromkeys(text for item in value if (text := _display_text(item)))
        value = " / ".join(names)
    return _display_text(value) or None


def _tags(container: object) -> dict[str, str]:
    if not isinstance(container, dict) or not isinstance(tags := container.get("tags"), dict):
        return {}
    return {
        key.lower(): text
        for key, value in tags.items()
        if isinstance(key, str) and (text := _display_text(value))
    }


def music_fields_from_probe(info: object) -> dict[str, str | None]:
    if not isinstance(info, dict) or not isinstance(streams := info.get("streams"), list):
        return {}
    audio = next(
        (
            stream
            for stream in streams
            if isinstance(stream, dict) and stream.get("codec_type") == "audio"
        ),
        None,
    )
    if audio is None:
        return {}
    tags = _tags(info.get("format")) | _tags(audio)
    return {
        "title": tags.get("title"),
        "artist": tags.get("artist") or tags.get("author"),
        "album": tags.get("album"),
        "album_artist": tags.get("album_artist") or tags.get("albumartist"),
    }


def music_tags_from_probe(info: object) -> tuple[str | None, str | None]:
    """Read the first audio stream's title and artist, falling back to file tags."""
    fields = music_fields_from_probe(info)
    return fields.get("title"), fields.get("artist")


def music_label_from_probe(info: object) -> str | None:
    title, artist = music_tags_from_probe(info)
    return f"{title} - {artist}" if title and artist else title


_WAVE_TAG_BYTES = 16 * 1024 * 1024
_INFO_FIELDS = {b"INAM": "title", b"IART": "artist", b"IALB": "album", b"IPRD": "album"}
_ID3_FIELDS = {"TIT2": "title", "TPE1": "artist", "TALB": "album", "TPE2": "album_artist"}


def _info_fields(data: bytes) -> dict[str, str]:
    if data[:4] != b"INFO":
        return {}
    result = {}
    pos = 4
    while pos + 8 <= len(data):
        field = _INFO_FIELDS.get(data[pos : pos + 4])
        size = int.from_bytes(data[pos + 4 : pos + 8], "little")
        start, end = pos + 8, pos + 8 + size
        if end > len(data):
            break
        if field and 0 < size <= 4096:
            raw = data[start:end].rstrip(b"\0")
            try:
                text = raw.decode("utf-8-sig")
            except UnicodeDecodeError:
                # Legacy RIFF INFO commonly uses the system's ANSI code page.
                try:
                    text = raw.decode("mbcs", errors="replace")
                except LookupError:
                    text = raw.decode("cp1252", errors="replace")
            if formatted := display_music_field(text):
                result[field] = formatted
        pos = end + size % 2
    return result


def wave_music_fields(path: Path, file_size: int) -> dict[str, str]:
    """Supplement RIFF and RF64 song tags without reading sample data or BWF origins."""
    info, id3 = {}, {}
    data_size = None
    extent = file_size
    try:
        with path.open("rb") as source:
            header = source.read(12)
            if len(header) != 12 or header[8:] != b"WAVE" or header[:4] not in {b"RIFF", b"RF64"}:
                return {}
            if header[:4] == b"RIFF":
                extent = min(extent, int.from_bytes(header[4:8], "little") + 8)
            for _ in range(4096):
                chunk = source.read(8)
                if len(chunk) < 8:
                    break
                name, size = chunk[:4].lower(), int.from_bytes(chunk[4:], "little")
                start = source.tell()
                if name == b"data" and size == 0xFFFFFFFF and data_size is not None:
                    size = data_size
                if start + size > extent:
                    break
                if name == b"ds64" and size >= 28:
                    sizes = source.read(16)
                    extent = min(extent, int.from_bytes(sizes[:8], "little") + 8)
                    data_size = int.from_bytes(sizes[8:], "little")
                elif name == b"list" and size <= min(_WAVE_TAG_BYTES, 1024 * 1024):
                    info.update(_info_fields(source.read(size)))
                elif name == b"id3 " and 10 <= size <= _WAVE_TAG_BYTES:
                    try:
                        tags = ID3(BytesIO(source.read(size)))
                    except MutagenError, ValueError:
                        tags = {}
                    for key, field in _ID3_FIELDS.items():
                        if value := display_music_field(getattr(tags.get(key), "text", None)):
                            id3[field] = value
                source.seek(start + size + size % 2)
    except OSError, ValueError:
        pass
    return info | id3
