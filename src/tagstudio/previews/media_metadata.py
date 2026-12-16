# SPDX-FileCopyrightText: (c) TagStudio Contributors
# SPDX-License-Identifier: GPL-3.0-only

import json
import os
import subprocess
import wave
from collections import OrderedDict
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass, replace
from functools import lru_cache
from math import isfinite
from pathlib import Path
from subprocess import DEVNULL, PIPE, TimeoutExpired
from tempfile import TemporaryFile
from threading import BoundedSemaphore, Lock
from time import monotonic
from typing import Any

from tagstudio.core.media_formats import MediaKind, media_kind_hint
from tagstudio.core.utils.ffmpeg_status import FfprobeStatus
from tagstudio.core.utils.silent_subprocess import silent_popen
from tagstudio.previews.file_version import FileVersion, file_version
from tagstudio.previews.music_metadata import (
    display_music_field,
    music_fields_from_probe,
    wave_music_fields,
)
from tagstudio.previews.windows_media import is_offline_file, windows_media_properties

media_request_current: ContextVar[Callable[[], bool]] = ContextVar(
    "media_request_current", default=lambda: True
)
_MAX_PROBE_OUTPUT = 1024 * 1024
_MAX_CACHED_FILES = 8192
_MEDIA_FORMATS = (
    "aac,ac3,aiff,amr,ape,asf,au,avi,caf,dsf,dts,dtshd,eac3,flac,flv,h264,hevc,iff,loas,m4v,"
    "matroska,webm,mov,mp4,m4a,3gp,3g2,mj2,mp3,mpeg,mpegts,mpegvideo,mxf,ogg,rm,tta,w64,wav,wv"
)
_PROBE_FIELDS = (
    "format=format_name,duration:stream=index,codec_type,codec_name,duration,width,height,pix_fmt:"
    "stream_disposition=attached_pic,timed_thumbnails:"
    "format_tags=title,TITLE,artist,ARTIST,author,AUTHOR,album,ALBUM,album_artist,ALBUMARTIST:"
    "stream_tags=title,TITLE,artist,ARTIST,author,AUTHOR,album,ALBUM,album_artist,ALBUMARTIST"
)
_probe_locks = tuple(Lock() for _ in range(64))
_active_probes = BoundedSemaphore(2)
# Shared by audio waveform/cover work, probes, software and GPU frames.
_media_processes = BoundedSemaphore(2 if (os.cpu_count() or 1) >= 4 else 1)
_cache_lock = Lock()
_cache: OrderedDict[tuple[Path, FileVersion], MediaMetadata] = OrderedDict()


@dataclass(frozen=True)
class MediaMetadata:
    duration: float | None = None
    music_label: str | None = None
    kind: MediaKind | None = None
    container: str | None = None
    audio_codec: str | None = None
    video_codec: str | None = None
    video_size: tuple[int, int] | None = None
    video_stream: int | None = None
    cover_stream: int | None = None
    title: str | None = None
    artist: str | None = None
    album: str | None = None
    album_artist: str | None = None
    probed: bool = False
    pixel_format: str | None = None


def expects_duration_badge(path: Path) -> bool:
    return media_kind_hint(path) is not None


def is_media_candidate(path: Path) -> bool:
    return media_kind_hint(path) is not None


def _cached(path: Path, version: FileVersion) -> MediaMetadata | None:
    key = path, version
    with _cache_lock:
        if (metadata := _cache.get(key)) is not None:
            _cache.move_to_end(key)
        return metadata


def cached_media_metadata(path: Path, version: FileVersion | None = None) -> MediaMetadata | None:
    """Get the current result from any consumer without waiting for a probe."""
    absolute = path.absolute()
    version = file_version(absolute) if version is None else version
    return None if version is None else _cached(absolute, version)


def display_media_kind(path: Path) -> MediaKind | None:
    hint = media_kind_hint(path)
    if hint is not None and (metadata := cached_media_metadata(path)) is not None:
        return metadata.kind or hint
    return hint


def _positive_duration(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (float, int, str)):
        return None
    try:
        seconds = float(value)
    except OverflowError, ValueError:
        return None
    return seconds if seconds > 0 and isfinite(seconds) else None


def duration_from_probe(info: object) -> float | None:
    if not isinstance(info, dict) or not isinstance(streams := info.get("streams"), list):
        return None
    media_streams = [stream for stream in streams if _stream_kind(stream) is not None]
    if not media_streams:
        return None
    container = info.get("format")
    if isinstance(container, dict) and (duration := _positive_duration(container.get("duration"))):
        return duration
    return max(
        (
            duration
            for stream in media_streams
            if (duration := _positive_duration(stream.get("duration"))) is not None
        ),
        default=None,
    )


def _attached_picture(stream: dict[str, Any]) -> bool:
    flags = stream.get("disposition")
    return isinstance(flags, dict) and bool(flags.get("attached_pic"))


def _stream_kind(stream: object) -> MediaKind | None:
    if not isinstance(stream, dict):
        return None
    if stream.get("codec_type") == "audio":
        return MediaKind.AUDIO
    if stream.get("codec_type") == "video" and not _attached_picture(stream):
        flags = stream.get("disposition")
        if not isinstance(flags, dict) or not flags.get("timed_thumbnails"):
            return MediaKind.VIDEO
    return None


def _parse_probe(info: object) -> MediaMetadata:
    if not isinstance(info, dict) or not isinstance(streams := info.get("streams"), list):
        return MediaMetadata(probed=True)
    audio = next((stream for stream in streams if _stream_kind(stream) is MediaKind.AUDIO), {})
    video = next((stream for stream in streams if _stream_kind(stream) is MediaKind.VIDEO), {})
    if not (audio or video):
        return MediaMetadata(probed=True)
    cover = next(
        (stream for stream in streams if isinstance(stream, dict) and _attached_picture(stream)), {}
    )
    kind = MediaKind.VIDEO if video else MediaKind.AUDIO
    fields = music_fields_from_probe(info)
    title, artist = fields.get("title"), fields.get("artist")
    label = f"{title} - {artist}" if title and artist else title
    width, height = video.get("width"), video.get("height")
    size = (
        (width, height)
        if isinstance(width, int) and width > 0 and isinstance(height, int) and height > 0
        else None
    )
    container = info.get("format")
    return MediaMetadata(
        duration=duration_from_probe(info),
        music_label=label if kind is MediaKind.AUDIO else None,
        kind=kind,
        container=container.get("format_name") if isinstance(container, dict) else None,
        audio_codec=audio.get("codec_name"),
        video_codec=video.get("codec_name"),
        pixel_format=video.get("pix_fmt"),
        video_size=size,
        video_stream=video.get("index"),
        cover_stream=cover.get("index"),
        title=title,
        artist=artist,
        album=fields.get("album"),
        album_artist=fields.get("album_artist"),
        probed=True,
    )


@lru_cache(maxsize=4)
def _has_seekable_fd(executable: str) -> bool:
    try:
        with silent_popen(
            [executable, "-hide_banner", "-protocols"],
            stdin=DEVNULL,
            stdout=PIPE,
            stderr=DEVNULL,
        ) as process:
            try:
                output, _ = process.communicate(timeout=3)
            except TimeoutExpired:
                process.kill()
                return False
            return process.returncode == 0 and b"fd" in output.split()
    except OSError:
        return False


def run_local_media(
    executable: str,
    path: Path,
    input_options: list[str],
    output_options: list[str],
    *,
    timeout: float,
    max_output: int,
) -> bytes | None:
    """Give local tools just the selected file and allow standalone media demuxers."""
    if is_offline_file(path):
        return None
    try:
        with _media_processes, path.open("rb") as source, TemporaryFile() as output:
            current = media_request_current.get()
            if not current():
                return None
            from_fd = _has_seekable_fd(executable)
            with silent_popen(
                [
                    executable,
                    "-v",
                    "error",
                    "-protocol_whitelist",
                    "fd" if from_fd else "file",
                    "-format_whitelist",
                    _MEDIA_FORMATS,
                    "-max_alloc",
                    "16777216",
                    "-max_streams",
                    "64",
                    *input_options,
                    "-i",
                    "fd:" if from_fd else str(path.absolute()),
                    *output_options,
                ],
                stdin=source if from_fd else DEVNULL,
                stdout=output,
                stderr=DEVNULL,
                creationflags=getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0),
            ) as process:
                deadline = monotonic() + timeout
                while current() and (remaining := deadline - monotonic()) > 0:
                    try:
                        if process.wait(timeout=min(0.2, remaining)):
                            return None
                        break
                    except TimeoutExpired:
                        continue
                else:
                    process.kill()
                    return None
            output.seek(0)
            raw = output.read(max_output + 1)
            return raw if len(raw) <= max_output else None
    except OSError, ValueError:
        return None


def _pcm_wave_metadata(path: Path, file_size: int) -> MediaMetadata:
    if path.suffix.lower() in {".wav", ".wave"}:
        try:
            with wave.open(str(path), "rb") as audio:
                frames, width = audio.getnframes(), audio.getsampwidth()
                if 0 < frames * width * audio.getnchannels() <= file_size:
                    return MediaMetadata(
                        duration=frames / audio.getframerate(),
                        kind=MediaKind.AUDIO,
                        container="wav",
                        audio_codec="pcm_u8" if width == 1 else f"pcm_s{width * 8}le",
                        probed=True,
                    )
        except OSError, EOFError, wave.Error:
            pass
    return MediaMetadata(probed=True)


def _local_metadata(path: Path, file_size: int) -> MediaMetadata:
    if probe := FfprobeStatus.which():
        raw = run_local_media(
            probe,
            path,
            ["-threads", "1", "-show_entries", _PROBE_FIELDS, "-of", "json"],
            [],
            timeout=5,
            max_output=_MAX_PROBE_OUTPUT,
        )
        if raw:
            try:
                parsed = _parse_probe(json.loads(raw.decode("utf-8", errors="replace")))
                if parsed.kind is not None:
                    return parsed
            except ValueError, RecursionError:
                pass
    return _pcm_wave_metadata(path, file_size)


def _inspect(path: Path, version: FileVersion) -> MediaMetadata:
    windows = windows_media_properties(path)
    local = _local_metadata(path, version[1])
    wav = wave_music_fields(path, version[1]) if path.suffix.lower() in {".wav", ".wave"} else {}
    shell_duration = windows.get("duration")
    if not isinstance(shell_duration, float | int):
        shell_duration = None
    duration = _positive_duration(shell_duration)
    if local.duration is not None and (duration is None or abs(duration - local.duration) > 0.05):
        # Some Windows handlers round to a whole second even though the property uses 100 ns.
        duration = local.duration
    if local.kind is MediaKind.VIDEO:
        return replace(local, duration=duration)
    fields = {
        name: display_music_field(windows.get(name))
        for name in ("title", "artist", "album", "album_artist")
    }
    title = fields["title"]
    if title is not None and title.casefold() in {path.name.casefold(), path.stem.casefold()}:
        fields["title"] = None
    for field in fields:
        fields[field] = fields[field] or wav.get(field) or getattr(local, field)
    title, artist = fields["title"], fields["artist"]
    kind = local.kind
    if kind is None and (any(fields.values()) or duration is not None):
        kind = media_kind_hint(path)
    label = f"{title} - {artist}" if title and artist else title
    return replace(
        local, duration=duration, kind=kind, music_label=label if kind is MediaKind.AUDIO else None,
        title=title, artist=artist, album=fields["album"], album_artist=fields["album_artist"],
    )


def read_media_metadata(path: Path, version: FileVersion | None = None) -> MediaMetadata:
    """Probe once per file version and reuse the result across grid and inspector work."""
    path = path.absolute()
    version = file_version(path) if version is None else version
    if (
        version is None
        or not path.is_file()
        or is_offline_file(path)
        or not is_media_candidate(path)
    ):
        return MediaMetadata(probed=True)
    with _probe_locks[hash(path) % len(_probe_locks)]:
        if (metadata := _cached(path, version)) is not None:
            return metadata
        with _active_probes:
            metadata = _inspect(path, version)
        if media_request_current.get()() and file_version(path) == version:
            with _cache_lock:
                _cache[path, version] = metadata
                if len(_cache) > _MAX_CACHED_FILES:
                    _cache.popitem(last=False)
            return metadata
    return MediaMetadata(probed=True)
