# SPDX-FileCopyrightText: (c) TagStudio Contributors
# SPDX-License-Identifier: MIT


import math
import os
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from threading import BoundedSemaphore, Event, Lock
from time import monotonic
from typing import override

import cv2
import structlog
from PIL.Image import Image, fromarray

from tagstudio.core.enums import Theme
from tagstudio.core.media_formats import VIDEO_SUFFIX_GROUPS, MediaKind
from tagstudio.core.media_types import MediaTypes
from tagstudio.previews.base_preview import RENDER, BasePreview
from tagstudio.previews.file_version import FileVersion, file_version
from tagstudio.previews.media_frame import decode_media_image
from tagstudio.previews.media_metadata import (
    MediaMetadata,
    cached_media_metadata,
    media_request_current,
    read_media_metadata,
)
from tagstudio.previews.windows_media import is_offline_file

logger = structlog.get_logger(__name__)

# CAP_PROP_N_THREADS only limits the codec. OpenCV otherwise also starts a full
# machine-sized thread team for color conversion and resampling.
cv2.setNumThreads(min(2, os.cpu_count() or 1))


class VideoPreview(BasePreview):
    media_type_name = "video"
    priority = 70

    @override
    @classmethod
    def register_types(cls) -> None:
        for extensions in VIDEO_SUFFIX_GROUPS:
            MediaTypes.register("video", list(extensions), RENDER)

    @override
    @classmethod
    def render(
        cls,
        filepath: Path,
        is_small: bool,
        theme: Theme,
        size: tuple[int, int],
        dpi_scale: float,
    ) -> Image | None:
        frame = video_preview_frame(filepath)
        return frame.image if frame else None


@dataclass(frozen=True)
class VideoPreviewFrame:
    image: Image
    source_size: tuple[int, int]


_frame_locks = tuple(Lock() for _ in range(32))
_video_capture_options = (
    cv2.CAP_PROP_OPEN_TIMEOUT_MSEC,
    4000,
    cv2.CAP_PROP_READ_TIMEOUT_MSEC,
    4000,
    cv2.CAP_PROP_N_THREADS,
    1,
)
MATROSKA_SUFFIXES = frozenset({".mkv", ".webm"})


_playing = Event()
_gpu = Lock()
_short_clip_retry = 0.0
_gpu_backoff: dict[tuple[str, str, bool], float] = {}
_decoders = BoundedSemaphore(2 if (os.cpu_count() or 1) >= 4 else 1)
_frames: OrderedDict[tuple[Path, FileVersion], VideoPreviewFrame] = OrderedDict()
_frames_lock = Lock()
_FRAME_BYTES = 24 * 1024 * 1024
_GPU_FORMATS = {"yuv420p": "nv12", "yuvj420p": "nv12", "yuv420p10le": "p010le"}


def set_playback_active(active: bool) -> None:
    if active:
        _playing.set()
    else:
        _playing.clear()


def decode_hardware_frame(
    filepath: Path, stream: str, seconds: float, metadata: MediaMetadata, acceleration: str
) -> Image | None:
    global _short_clip_retry
    codec = metadata.video_codec
    if (
        os.name != "nt" or acceleration not in {"on", "auto"} or _playing.is_set()
        or codec not in {"h264", "hevc", "vp9", "av1", "mpeg2video"}
        or not metadata.video_size
    ):
        return None
    fmt = _GPU_FORMATS.get(metadata.pixel_format or "")
    width, height = metadata.video_size
    # A device per process is expensive for small clips. Keep surfaces bounded even
    # when forced on, and leave the GPU to foreground playback or a running job.
    large = width * height >= 3840 * 2160
    if (
        not fmt or max(width, height) > 4096 or width * height > 4096 * 2304
        or (acceleration == "auto" and (not large or codec == "h264" or seconds < 15))
        or not _gpu.acquire(blocking=False)
    ):
        return None
    try:
        key = codec, fmt, large
        if seconds < 15 and monotonic() < _short_clip_retry:
            return None
        if monotonic() < _gpu_backoff.get(key, 0):
            return None
        started = monotonic()
        frame = decode_media_image(
            filepath, stream, seconds=seconds, hardware_format=fmt, keyframe=True
        )
        if not media_request_current.get()():
            return None
        if frame is None:
            _gpu_backoff[key] = monotonic() + 120
            logger.debug("D3D11VA thumbnail failed, using software", codec=codec, format=fmt)
        else:
            elapsed = monotonic() - started
            if seconds < 15 and elapsed > 0.75:
                # Avoid repeatedly creating a costly device while browsing a burst of
                # short clips. Give priority to long files during the cooling period.
                _short_clip_retry = monotonic() + min(12.0, elapsed * 5)
            logger.debug("D3D11VA thumbnail decoded", codec=codec, format=fmt)
        return frame
    finally:
        _gpu.release()


def video_preview_frame(
    filepath: Path, version: FileVersion | None = None, *, acceleration: str = "on"
) -> VideoPreviewFrame | None:
    """Share successful frames across the inspector and grid regardless of decode backend."""
    version = version if version is not None else file_version(filepath)
    if version is None or is_offline_file(filepath):
        return None
    key = filepath, version
    with _frame_locks[hash(filepath) % len(_frame_locks)]:
        with _frames_lock:
            if key in _frames:
                _frames.move_to_end(key)
                return _frames[key]
        with _decoders:
            if not media_request_current.get()():
                return None
            frame = _read_video_frame(filepath, version, acceleration)
        if (
            frame is not None
            and media_request_current.get()()
            and file_version(filepath) == version
        ):
            with _frames_lock:
                _frames[key] = frame
                # Pillow stores RGB in four-byte pixels.
                while len(_frames) > 16 or sum(
                    item.image.width * item.image.height * 4 for item in _frames.values()
                ) > _FRAME_BYTES:
                    _frames.popitem(last=False)
            return frame
    return None


def _read_video_frame(
    filepath: Path, version: FileVersion, acceleration: str
) -> VideoPreviewFrame | None:
    metadata = cached_media_metadata(filepath, version)
    if (
        metadata is None and filepath.suffix.lower() in MATROSKA_SUFFIXES
        and _has_header(filepath, 4, b"\x1aE\xdf\xa3")
        and (frame := _decode_native_frame(
            filepath, seek_to_middle=True, require_video=True, acceleration=acceleration
        ))
    ):
        return frame
    if not media_request_current.get()():
        return None
    metadata = metadata or read_media_metadata(filepath, version)
    if metadata.kind is MediaKind.AUDIO:
        return None
    use_native = (metadata.kind is MediaKind.VIDEO and metadata.cover_stream is None) or (
        metadata.kind is None and _has_header(filepath, 8, b"ftyp", offset=4)
    )
    indexed = metadata.container not in {"mpegts", "hevc", "mpegvideo", "m4v"}
    stream = f"0:{metadata.video_stream}" if metadata.video_stream is not None else "0:V:0"
    midpoint = (metadata.duration or 0.0) / 2 if indexed else 0.0
    if metadata.video_size and metadata.kind is MediaKind.VIDEO:
        image = decode_hardware_frame(filepath, stream, midpoint, metadata, acceleration)
        if image is None and max(metadata.video_size) >= 1280 and midpoint >= 5:
            image = decode_media_image(filepath, stream, seconds=midpoint, keyframe=True)
        # Seeking to the preceding keyframe can land in a black intro.
        if image is not None and image.convert("L").getextrema()[1] > 8:
            return VideoPreviewFrame(image, metadata.video_size)
    if not media_request_current.get()():
        return None
    if use_native and (frame := _decode_native_frame(filepath, seek_to_middle=indexed)):
        return frame
    image = decode_media_image(filepath, stream, seconds=midpoint)
    if image is None and midpoint:
        image = decode_media_image(filepath, stream)
    if image is None:
        return None
    return VideoPreviewFrame(image, metadata.video_size or image.size)


def _has_header(filepath: Path, count: int, signature: bytes, *, offset: int = 0) -> bool:
    try:
        with filepath.open("rb") as source:
            return source.read(count)[offset:] == signature
    except OSError:
        return False


def _try_matroska_gpu(
    video: cv2.VideoCapture, path: Path, count: float, acceleration: str
) -> VideoPreviewFrame | None:
    """Use stream data already available in the local decoder instead of starting FFprobe."""
    if acceleration == "off" or _gpu.locked() or _playing.is_set():
        return None
    codec_tag = int(video.get(cv2.CAP_PROP_FOURCC)) & 0xFFFFFFFF
    tag = codec_tag.to_bytes(4, "little").lower()
    codec = {
        b"h264": "h264", b"avc1": "h264", b"hevc": "hevc", b"av01": "av1", b"vp90": "vp9"
    }.get(tag)
    rate = video.get(cv2.CAP_PROP_FPS)
    size = int(video.get(cv2.CAP_PROP_FRAME_WIDTH)), int(video.get(cv2.CAP_PROP_FRAME_HEIGHT))
    if not codec or not math.isfinite(rate) or rate <= 0 or min(size) <= 0:
        return None
    pixel_tag = int(video.get(cv2.CAP_PROP_CODEC_PIXEL_FORMAT)) & 0xFFFFFFFF
    pixel_format = {b"I420": "yuv420p", b"Y3\x0b\x0a": "yuv420p10le"}.get(
        pixel_tag.to_bytes(4, "little")
    )
    metadata = MediaMetadata(video_codec=codec, pixel_format=pixel_format, video_size=size)
    image = decode_hardware_frame(path, "0:V:0", count / rate / 2, metadata, acceleration)
    if image is not None and image.convert("L").getextrema()[1] > 8:
        return VideoPreviewFrame(image, size)
    return None


def _decode_native_frame(
    filepath: Path, *, seek_to_middle: bool, require_video: bool = False, acceleration: str = "off"
) -> VideoPreviewFrame | None:
    # Give the FFmpeg backend a local stream in place of a path/URL.
    try:
        with filepath.open("rb") as source:
            video = cv2.VideoCapture()
            try:
                # The Python binding takes BufferedIOBase despite the C++ stub's IStreamReader.
                if not video.open(  # pyright: ignore[reportCallIssue]
                    source,  # pyright: ignore[reportArgumentType]
                    cv2.CAP_FFMPEG,
                    _video_capture_options,
                ):
                    return None
                count = video.get(cv2.CAP_PROP_FRAME_COUNT)
                if require_video and (not math.isfinite(count) or count <= 1):
                    return None
                if require_video and (
                    hardware := _try_matroska_gpu(video, filepath, count, acceleration)
                ):
                    return hardware
                if not media_request_current.get()():
                    return None
                rate = video.get(cv2.CAP_PROP_FPS)
                short_clip = math.isfinite(rate) and rate > 0 and 1 < count <= rate * 10
                if seek_to_middle and not short_clip and math.isfinite(count) and count > 1:
                    video.set(cv2.CAP_PROP_POS_FRAMES, count // 2)

                success, frame = video.read()
                if success and short_clip and seek_to_middle and frame.max() <= 8:
                    video.set(cv2.CAP_PROP_POS_FRAMES, count // 2)
                    success, frame = video.read()
                if not success:
                    video.set(cv2.CAP_PROP_POS_FRAMES, 0)
                    success, frame = video.read()
                if require_video and success and not video.grab():
                    # A container's declared duration can overstate an attached still's frame count.
                    return None
            finally:
                video.release()

        if not success or frame is None:
            return None
        height, width = frame.shape[:2]
        dimensions = width, height
        if max(dimensions) > 1024:
            ratio = 1024 / max(dimensions)
            frame = cv2.resize(
                frame, (max(1, round(width * ratio)), max(1, round(height * ratio))),
                interpolation=cv2.INTER_AREA,
            )
        image = fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
        return VideoPreviewFrame(image, dimensions)
    except (OSError, ValueError, cv2.error) as error:
        logger.debug("Could not decode a video preview", filepath=filepath, error=error)
        return None
