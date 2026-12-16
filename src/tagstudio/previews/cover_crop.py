# SPDX-FileCopyrightText: (c) TagStudio Contributors
# SPDX-License-Identifier: GPL-3.0-only

from io import BytesIO
from math import isfinite
from os import fstat
from pathlib import Path
from typing import override

from PIL import Image, ImageOps

MAX_SOURCE_BYTES = 32 * 1024 * 1024
MAX_SOURCE_PIXELS = 40_000_000
COVER_SIZE = 512
MAX_BACKGROUND_EDGE = 2560
COVER_QUALITY = 80
MAX_ZOOM = 8
CropBox = tuple[float, float, float, float]


class CoverImageError(ValueError):
    """An image cannot be used to create a custom cover."""


def _check_dimensions(width: int, height: int) -> None:
    if width < 1 or height < 1 or width * height > MAX_SOURCE_PIXELS:
        raise CoverImageError("Cover image exceeds the pixel limit.")


def _check_webp_dimensions(data: bytes, *, max_edge: int | None = None) -> None:
    # Pillow's WebP decoder allocates its canvas when the image is opened.
    if data[:4] != b"RIFF" or data[8:12] != b"WEBP":
        return

    chunk = data[12:16]
    if chunk == b"VP8X" and len(data) >= 30:
        width = int.from_bytes(data[24:27], "little") + 1
        height = int.from_bytes(data[27:30], "little") + 1
    elif chunk == b"VP8 " and len(data) >= 30 and data[23:26] == b"\x9d\x01\x2a":
        width = int.from_bytes(data[26:28], "little") & 0x3FFF
        height = int.from_bytes(data[28:30], "little") & 0x3FFF
    elif chunk == b"VP8L" and len(data) >= 25 and data[20] == 0x2F:
        dimensions = int.from_bytes(data[21:25], "little")
        width = (dimensions & 0x3FFF) + 1
        height = ((dimensions >> 14) & 0x3FFF) + 1
    else:
        raise CoverImageError("Invalid WebP image header.")

    _check_dimensions(width, height)
    if max_edge is not None and max(width, height) > max_edge:
        raise CoverImageError(f"WebP dimensions exceed {max_edge} pixels.")


def load_cover_image(source: Path) -> Image.Image:
    """Read a bounded local image and normalize its pixels for display and export."""
    try:
        if not source.is_file():
            raise CoverImageError("Cover source must be a local image file.")
        with source.open("rb") as file:
            if fstat(file.fileno()).st_size > MAX_SOURCE_BYTES:
                raise CoverImageError("Cover image exceeds the file size limit.")
            data = file.read(MAX_SOURCE_BYTES + 1)
        if len(data) > MAX_SOURCE_BYTES:
            raise CoverImageError("Cover image exceeds the file size limit.")
        _check_webp_dimensions(data)
        with Image.open(BytesIO(data), formats=["JPEG", "PNG", "WEBP"]) as image:
            _check_dimensions(*image.size)
            ImageOps.exif_transpose(image, in_place=True)
            has_alpha = "A" in image.getbands() or "transparency" in image.info
            result = image.convert("RGBA" if has_alpha else "RGB")
    except (OSError, SyntaxError, Image.DecompressionBombError) as error:
        raise CoverImageError("Could not decode the cover image.") from error
    result.info.clear()
    return result


class CoverCrop:
    """A movable crop rectangle in oriented source pixel coordinates."""

    def __init__(self, size: tuple[int, int], *, aspect: float = 1.0) -> None:
        self.width, self.height = size
        self.aspect = aspect
        self.reset()

    def reset(self) -> None:
        self._zoom = 1.0
        self._center_x = self.width / 2
        self._center_y = self.height / 2

    @property
    def frame_size(self) -> tuple[float, float]:
        width = min(float(self.width), self.height * self.aspect)
        return width, width / self.aspect

    @property
    def box(self) -> CropBox:
        base_width, base_height = self.frame_size
        scale = max(1 / self._zoom, 1 / min(base_width, base_height))
        scale = min(1.0, scale)
        width, height = base_width * scale, base_height * scale
        left = min(max(0.0, self._center_x - width / 2), self.width - width)
        top = min(max(0.0, self._center_y - height / 2), self.height - height)
        return left, top, left + width, top + height

    def move(self, dx: float, dy: float) -> None:
        self._center_x += dx
        self._center_y += dy
        self._clamp_center()

    def set_zoom(self, zoom: float, *, anchor: tuple[float, float] | None = None) -> None:
        zoom = min(MAX_ZOOM, max(1.0, zoom))
        if anchor is None:
            self._zoom = zoom
        else:
            left, top, right, bottom = self.box
            x, y = anchor
            source_x = left + x * (right - left)
            source_y = top + y * (bottom - top)
            self._zoom = zoom
            new_left, new_top, new_right, new_bottom = self.box
            self._center_x = source_x + (0.5 - x) * (new_right - new_left)
            self._center_y = source_y + (0.5 - y) * (new_bottom - new_top)
        self._clamp_center()

    def _clamp_center(self) -> None:
        left, top, right, bottom = self.box
        self._center_x = (left + right) / 2
        self._center_y = (top + bottom) / 2


class IconCrop(CoverCrop):
    """Crop a suffix icon with fixed or independently resizable dimensions."""

    def __init__(self, size: tuple[int, int]) -> None:
        self._free_frame: tuple[float, float] | None = None
        super().__init__(size)

    @property
    def is_free(self) -> bool:
        return self._free_frame is not None

    @override
    def reset(self) -> None:
        if self.is_free:
            self._free_frame = (self.width, self.height)
        super().reset()

    def set_aspect(self, aspect: float | None) -> None:
        if aspect is None:
            if not self.is_free:
                self._free_frame = self.frame_size
        else:
            if not isfinite(aspect) or not 1 / COVER_SIZE <= aspect <= COVER_SIZE:
                raise CoverImageError("Crop ratio cannot be represented within 512 pixels.")
            width = min(float(self.width), self.height * aspect)
            suffix_icon_size((0, 0, width, width / aspect))
            self.aspect, self._free_frame = aspect, None
        self._clamp_center()

    @property
    @override
    def box(self) -> CropBox:
        if self._free_frame is None:
            left, top, right, bottom = super().box
            return max(0.0, left), max(0.0, top), min(self.width, right), min(self.height, bottom)
        base_width, base_height = self._free_frame
        scale = min(
            max(1 / self._zoom, 1 / min(base_width, base_height)),
            self.width / base_width,
            self.height / base_height,
        )
        width, height = min(self.width, base_width * scale), min(self.height, base_height * scale)
        left = min(max(0.0, self._center_x - width / 2), self.width - width)
        top = min(max(0.0, self._center_y - height / 2), self.height - height)
        return left, top, min(self.width, left + width), min(self.height, top + height)

    def resize_corner(self, horizontal: int, vertical: int, dx: float, dy: float) -> None:
        if not self.is_free:
            return
        left, top, right, bottom = self.box
        if horizontal < 0:
            left = min(max(0.0, left + dx), right - 1)
        else:
            right = min(max(left + 1, right + dx), self.width)
        if vertical < 0:
            top = min(max(0.0, top + dy), bottom - 1)
        else:
            bottom = min(max(top + 1, bottom + dy), self.height)
        self._center_x = (left + right) / 2
        self._center_y = (top + bottom) / 2
        self._free_frame = ((right - left) * self._zoom, (bottom - top) * self._zoom)


def suffix_icon_size(box: CropBox) -> tuple[int, int]:
    left, top, right, bottom = box
    width, height = right - left, bottom - top
    longer, shorter = max(width, height), min(width, height)
    epsilon = 1e-9  # Account for floating-point residue at integer pixel boundaries.
    if shorter < 1.0 - epsilon or longer > COVER_SIZE * shorter + epsilon:
        raise CoverImageError("Crop ratio cannot be represented without upscaling.")
    scale = min(1.0, COVER_SIZE / longer)
    return max(1, round(width * scale)), max(1, round(height * scale))


def encode_suffix_icon(image: Image.Image, box: CropBox) -> bytes:
    """Encode an oriented crop in its own aspect ratio with bounded dimensions and alpha."""
    picture = image.resize(
        suffix_icon_size(box), Image.Resampling.LANCZOS, box=box, reducing_gap=3.0
    )
    picture.info.clear()
    with BytesIO() as output:
        picture.save(output, format="WEBP", quality=COVER_QUALITY)
        return output.getvalue()


def encode_cover(image: Image.Image, box: CropBox) -> bytes:
    """Encode the selected square as a metadata-free static WebP."""
    square = image.resize(
        (COVER_SIZE, COVER_SIZE), Image.Resampling.LANCZOS, box=box, reducing_gap=3.0
    )
    square.info.clear()
    with BytesIO() as output:
        square.save(output, format="WEBP", quality=COVER_QUALITY)
        return output.getvalue()


def encode_background(image: Image.Image, box: CropBox) -> bytes:
    left, top, right, bottom = box
    width, height = right - left, bottom - top
    scale = min(1.0, MAX_BACKGROUND_EDGE / max(width, height))
    size = (max(1, round(width * scale)), max(1, round(height * scale)))
    picture = image.resize(size, Image.Resampling.LANCZOS, box=box, reducing_gap=3.0)
    picture.info.clear()
    with BytesIO() as output:
        picture.save(output, "PNG")
        return output.getvalue()
