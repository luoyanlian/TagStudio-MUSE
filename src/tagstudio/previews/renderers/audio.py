# SPDX-FileCopyrightText: (c) TagStudio Contributors
# SPDX-License-Identifier: MIT


import wave
from io import BytesIO
from pathlib import Path
from typing import override

import numpy as np
import structlog
from mutagen import flac, id3, mp4
from mutagen import wave as wave_tags
from mutagen._util import MutagenError
from numpy.typing import NDArray
from PIL import ImageDraw
from PIL.Image import Image, Resampling
from PIL.Image import new as new_image
from PIL.Image import open as open_image

from tagstudio.core.enums import Theme
from tagstudio.core.media_formats import AUDIO_SUFFIX_GROUPS
from tagstudio.core.media_types import MediaTypes
from tagstudio.core.utils.ffmpeg_status import FfmpegStatus
from tagstudio.previews.base_preview import RENDER, BasePreview
from tagstudio.previews.effects import apply_overlay_color
from tagstudio.previews.media_frame import decode_media_image
from tagstudio.previews.media_metadata import read_media_metadata, run_local_media
from tagstudio.qt.views.styles.palette import UiColor

logger = structlog.get_logger(__name__)


def is_standalone_audio(path: Path) -> bool:
    """Recognize common audio containers which can go straight to their cover reader."""
    suffix = path.suffix.lower()
    if suffix not in {".mp3", ".flac", ".wav", ".wave"}:
        return False
    try:
        with path.open("rb") as source:
            leading = source.read(12)
    except OSError:
        return False
    if len(leading) < 12:
        return False
    if suffix == ".mp3":
        return leading.startswith(b"ID3") or (leading[0] == 255 and leading[1] & 224 == 224)
    if suffix == ".flac":
        return leading.startswith(b"fLaC")
    return leading[:4] in {b"RIFF", b"RF64"} and leading[8:] == b"WAVE"


class AudioPreview(BasePreview):
    media_type_name = "audio"
    priority = 70

    @override
    @classmethod
    def register_types(cls) -> None:
        for extensions in AUDIO_SUFFIX_GROUPS:
            MediaTypes.register("audio", list(extensions), RENDER)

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

        return cls.audio_album_thumb(filepath, size) or cls.audio_waveform_thumb(
            filepath, theme, size, dpi_scale
        )

    @staticmethod
    def audio_album_thumb(filepath: Path, size: tuple[int, int]) -> Image | None:
        """Return an album cover thumb from an audio file if a cover is present.

        Reads embedded cover bytes directly in common formats before starting external tools.
        """
        ext = filepath.suffix.lower()
        data = None
        try:
            if ext in {".mp3", ".aif", ".aiff", ".aifc"}:
                id3_tags: id3.ID3 = id3.ID3(filepath)
                id3_covers: list = id3_tags.getall("APIC")  # pyright: ignore[reportUnknownVariableType]
                if id3_covers:
                    data = id3_covers[0].data
            elif ext in {".flac"}:
                flac_tags: flac.FLAC = flac.FLAC(filepath)
                flac_covers: list = flac_tags.pictures  # pyright: ignore[reportUnknownVariableType]
                if flac_covers:
                    data = flac_covers[0].data
            elif ext in {".mp4", ".m4a", ".aac", ".alac"}:
                mp4_tags: mp4.MP4 = mp4.MP4(filepath)
                mp4_covers: list | None = mp4_tags.get("covr")  # pyright: ignore[reportUnknownVariableType]
                if mp4_covers:
                    data = mp4_covers[0]
            elif ext in {".wav", ".wave"}:
                tags = wave_tags.WAVE(filepath).tags
                if tags is not None and (covers := tags.getall("APIC")):
                    data = covers[0].data
            if data:
                image = open_image(BytesIO(data))
                image.draft(image.mode, size)
                image.load()
                return image
        except OSError, ValueError, MutagenError:
            pass
        metadata = read_media_metadata(filepath)
        return (
            decode_media_image(filepath, f"0:{metadata.cover_stream}")
            if metadata.cover_stream is not None else None
        )

    @staticmethod
    def audio_waveform_thumb(
        filepath: Path, theme: Theme, size: tuple[int, int], dpi_scale: float
    ) -> Image | None:
        """Render a waveform image from an audio file.

        Args:
            filepath (Path): The path of the file.
            theme (Theme): The system color theme.
            size (int): The size of the thumbnail.
            dpi_scale (float): The screen pixel ratio.
        """
        samples = _waveform_samples(filepath)
        if samples is None or len(samples) == 0:
            return None

        width, height = size[0] * 2, size[1] * 2
        bar_count = min(max(1, int(size[0] / dpi_scale / 5)), 64, len(samples))
        peaks = [float(np.max(np.abs(part))) for part in np.array_split(samples, bar_count)]
        peak_scale = max(max(peaks), 0.125)
        stride = width * 0.94 / bar_count
        line_width = stride * 0.62
        image = new_image("RGB", (width, height), color="#000000")
        draw = ImageDraw.Draw(image)
        for index, peak in enumerate(peaks):
            x = width * 0.03 + index * stride
            bar_height = max(line_width, 0.7 * height * peak / peak_scale)
            y = (height - bar_height) / 2
            draw.rounded_rectangle(
                (x, y, x + line_width, height - y),
                radius=line_width / 2,
                fill="#FF0000",
                outline="#FFFF00",
                width=max(1, round(line_width / 6)),
            )
        return apply_overlay_color(image.resize(size, Resampling.BILINEAR), UiColor.GREEN, theme)


def _waveform_samples(filepath: Path) -> NDArray[np.float32] | None:
    if ffmpeg := FfmpegStatus.which():
        # An excerpt keeps thumbnail CPU, memory and work on long recordings bounded.
        data = run_local_media(
            ffmpeg,
            filepath,
            ["-nostdin", "-threads", "1"],
            ["-map", "0:a:0", "-t", "30", "-ac", "1", "-ar", "8000", "-f", "s16le", "pipe:1"],
            timeout=5,
            max_output=30 * 8000 * 2,
        )
        if data:
            return np.frombuffer(data, dtype="<i2").astype(np.float32) / np.float32(32768)
    if filepath.suffix.lower() not in {".wav", ".wave"}:
        return None
    try:
        with wave.open(str(filepath), "rb") as sample:
            width, channels = sample.getsampwidth(), sample.getnchannels()
            frame_count = min(sample.getframerate() * 30, 1024 * 1024 // (width * channels))
            data = sample.readframes(frame_count)
        if width == 1:
            values = np.frombuffer(data, dtype="u1")[::channels].astype(np.float32)
            return (values - np.float32(128)) / np.float32(128)
        if width == 3:
            packed = np.frombuffer(data, dtype="u1").reshape(-1, 3)[::channels].astype(np.int32)
            samples = packed[:, 0] | (packed[:, 1] << 8) | (packed[:, 2] << 16)
            samples = (samples ^ 0x800000) - 0x800000
        else:
            samples = np.frombuffer(data, dtype=f"<i{width}")[::channels]
        return samples.astype(np.float32) / np.float32(1 << (width * 8 - 1))
    except (OSError, EOFError, ValueError, wave.Error) as error:
        logger.debug("Could not decode PCM waveform", path=filepath, error=type(error).__name__)
        return None
