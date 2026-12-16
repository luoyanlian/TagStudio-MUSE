# SPDX-FileCopyrightText: (c) TagStudio Contributors
# SPDX-License-Identifier: GPL-3.0-only

from io import BytesIO
from pathlib import Path

from PIL import Image

from tagstudio.core.utils.ffmpeg_status import FfmpegStatus
from tagstudio.previews.media_metadata import run_local_media


def decode_media_image(
    filepath: Path,
    stream: str,
    *,
    seconds: float = 0.0,
    hardware_format: str | None = None,
    keyframe: bool = False,
) -> Image.Image | None:
    """Decode one bounded image for an embedded cover or a video preview."""
    if not (ffmpeg := FfmpegStatus.which()):
        return None
    input_options = ["-nostdin", "-threads", "1", "-filter_threads", "1"]
    filters = "scale=w='min(1024,iw)':h='min(1024,ih)':force_original_aspect_ratio=decrease"
    if hardware_format is not None:
        # Require a real hardware frame. A silently selected software decoder cannot satisfy
        # hwdownload, so an unsupported decoder/device reliably takes our CPU fallback.
        input_options.extend(["-hwaccel", "d3d11va", "-hwaccel_output_format", "d3d11"])
        filters = f"hwdownload,format={hardware_format}," + filters
    if seconds > 0:
        input_options.extend(["-ss", str(seconds)])
        if keyframe:
            input_options.append("-noaccurate_seek")
    image = run_local_media(
        ffmpeg,
        filepath,
        input_options,
        [
            "-map",
            stream,
            "-frames:v",
            "1",
            "-vf",
            filters,
            "-c:v",
            "png",
            "-compression_level",
            "1",
            "-threads",
            "1",
            "-f",
            "image2pipe",
            "pipe:1",
        ],
        timeout=5,
        max_output=6 * 1024 * 1024,
    )
    if image:
        try:
            with Image.open(BytesIO(image), formats=["PNG"]) as decoded:
                return decoded.convert("RGB")
        except OSError, ValueError:
            pass
    return None
