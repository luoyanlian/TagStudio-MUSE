# SPDX-FileCopyrightText: (c) TagStudio Contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Bounded access to Windows Shell thumbnails and read-only media properties."""

import atexit
import json
import os
import subprocess
import sys
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from queue import Empty, LifoQueue, Queue
from subprocess import DEVNULL, PIPE, Popen, TimeoutExpired
from threading import Thread
from typing import TYPE_CHECKING, BinaryIO

if TYPE_CHECKING:
    from PIL.Image import Image

WORKER_ARG = "--windows-media-worker"
_MAX_SIDE = 1024
_MAX_HEADER = 64 * 1024
_MAX_REQUEST = 4096
_RASTER_SUFFIXES = frozenset({".bmp", ".gif", ".jpeg", ".jpg", ".png", ".tif", ".tiff"})
# Restrict parsers to standalone formats. In particular, QuickTime data references,
# playlists and project/document thumbnail handlers may dereference other resources.
_MEDIA_SUFFIXES = frozenset(
    {
        ".flac",
        ".mp3",
        ".wav",
        ".wave",
        ".avi",
        ".mkv",
        ".webm",
        ".mpeg",
        ".mpg",
    }
)


@dataclass(frozen=True)
class WindowsThumbnail:
    image: Image | None
    status: str


class _Worker:
    def __init__(self) -> None:
        self.process: Popen | None = None
        self.job = 0
        atexit.register(self.stop)

    def start(self) -> None:
        from tagstudio.previews.windows_shell import worker_job

        args = (
            [sys.executable, WORKER_ARG]
            if getattr(sys, "frozen", False)
            else [sys.executable, "-m", "tagstudio.previews.windows_media"]
        )
        # add the current source root for checkouts which import TagStudio via pytest's path.
        env = os.environ.copy()
        if not getattr(sys, "frozen", False):
            root = str(Path(__file__).resolve().parents[2])
            env["PYTHONPATH"] = os.pathsep.join(filter(None, (root, env.get("PYTHONPATH"))))
        self.process = Popen(
            args,
            stdin=PIPE,
            stdout=PIPE,
            stderr=DEVNULL,
            env=env,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        self.job = worker_job(self.process.pid)
        if not self.job:
            self.stop()
            raise OSError("Could not isolate Windows media worker")
        stdout = self.process.stdout
        assert stdout is not None
        self.responses: Queue[tuple[dict, bytes] | None] = Queue()
        Thread(target=self._receive, args=(stdout, self.responses), daemon=True).start()

    @staticmethod
    def _receive(stream: BinaryIO, responses: Queue) -> None:
        try:
            while header := stream.readline(_MAX_HEADER):
                if not header.endswith(b"\n"):
                    return
                description = json.loads(header)
                count = 0
                if description.get("status") in {"cached", "generated"}:
                    width, height = description.get("width", 0), description.get("height", 0)
                    if not all(type(d) is int and 1 <= d <= _MAX_SIDE for d in (width, height)):
                        return
                    count = width * height * 4
                raw = stream.read(count)
                if len(raw) != count:
                    return
                responses.put((description, raw))
        except OSError, ValueError, AttributeError:
            pass
        finally:
            stream.close()
            responses.put(None)

    def stop(self) -> None:
        from tagstudio.previews.windows_shell import close_handle

        process, self.process = self.process, None
        if self.job:
            close_handle(self.job)
            self.job = 0
        if process is not None:
            with suppress(OSError, TimeoutExpired):
                if process.poll() is None:
                    process.kill()
                process.wait(timeout=0.25)
            if process.stdin is not None:
                with suppress(OSError):
                    process.stdin.close()
            # The reader owns stdout. Exiting it after closing the job releases the pipe.

    def request(self, request: bytes, timeout: float) -> tuple[dict, bytes]:
        try:
            if self.process is None or self.process.poll() is not None:
                self.stop()
                self.start()
            assert self.process is not None and self.process.stdin is not None
            self.process.stdin.write(request)
            self.process.stdin.flush()
            response = self.responses.get(timeout=timeout)
            if response is not None:
                return response
        except Empty:
            self.stop()
            return {"status": "timeout"}, b""
        except OSError:
            pass
        self.stop()
        return {"status": "unavailable"}, b""


def _pool(count: int) -> Queue[_Worker]:
    slots: Queue[_Worker] = LifoQueue()
    if os.name == "nt":
        for _ in range(count):
            slots.put(_Worker())
    return slots


_thumbnail_workers = _pool(2)
_cache_workers = _pool(1)
_property_workers = _pool(2)
_association_workers = _pool(1)


def is_association_extension(extension: str) -> bool:
    return (
        2 <= len(extension) <= 65
        and extension.startswith(".")
        and all(char.isalnum() or char in "_+-" for char in extension[1:])
    )


def windows_association_image(extension: str) -> tuple[dict, bytes]:
    if os.name != "nt" or not is_association_extension(extension):
        return {"status": "unsupported"}, b""
    request = json.dumps(["association", extension, 0, 0]).encode("ascii") + b"\n"
    try:
        worker = _association_workers.get(timeout=0.15)
    except Empty:
        return {"status": "busy"}, b""
    try:
        return worker.request(request, timeout=2.0)
    finally:
        _association_workers.put(worker)


def _association_payload(extension: str) -> tuple[dict, bytes]:
    if not is_association_extension(extension):
        return {"status": "unsupported"}, b""
    from PySide6.QtGui import QImage

    from tagstudio.qt.windows_file_icons import _shell_icons

    image = _shell_icons().read(extension).convertToFormat(QImage.Format.Format_ARGB32)
    if image.isNull() or not (1 <= image.width() <= _MAX_SIDE and 1 <= image.height() <= _MAX_SIDE):
        return {"status": "unsupported"}, b""
    return {
        "status": "generated",
        "width": image.width(),
        "height": image.height(),
    }, bytes(image.constBits())


def _call(
    pool: Queue, operation: str, path: Path, size: int = 0, minimum: int = 0
) -> tuple[dict, bytes]:
    suffixes = _MEDIA_SUFFIXES if operation == "properties" else _MEDIA_SUFFIXES | _RASTER_SUFFIXES
    if os.name != "nt" or path.suffix.lower() not in suffixes:
        return {"status": "unsupported"}, b""
    request = json.dumps([operation, str(path.absolute()), size, minimum]).encode("ascii") + b"\n"
    if len(request) >= _MAX_REQUEST:
        return {"status": "unsupported"}, b""
    try:
        worker = pool.get(timeout=0.15)
    except Empty:
        return {"status": "busy"}, b""
    try:
        return worker.request(request, timeout=0.9 if operation == "properties" else 1.6)
    finally:
        pool.put(worker)


def is_offline_file(path: Path) -> bool:
    if os.name != "nt":
        return False
    from tagstudio.previews.windows_shell import is_offline_file as shell_is_offline_file

    return shell_is_offline_file(path)


def windows_thumbnail(
    path: Path, size: int, minimum: int, *, cache_only: bool = False
) -> WindowsThumbnail:
    from PIL import Image

    result, raw = _call(
        _cache_workers if cache_only else _thumbnail_workers,
        "cached" if cache_only else "thumbnail", path, size, minimum,
    )
    if result.get("status") in {"cached", "generated"}:
        dimensions = result["width"], result["height"]
        # Windows supplies premultiplied alpha. Pillow's RGBa conversion restores straight alpha.
        if result.get("alpha") is True:
            image = Image.frombytes("RGBA", dimensions, raw, "raw", "BGRA")
            image = Image.frombytes("RGBa", dimensions, image.tobytes()).convert("RGBA")
        else:
            image = Image.frombytes("RGB", dimensions, raw, "raw", "BGRX").convert("RGBA")
        return WindowsThumbnail(image, result["status"])
    return WindowsThumbnail(None, result.get("status", "unavailable"))


def windows_media_properties(path: Path) -> dict:
    result, _ = _call(_property_workers, "properties", path)
    return result.get("properties", {})


def run_worker() -> int:
    """Handle private piped requests without opening application data or starting Qt."""
    if os.name != "nt":
        return 1
    import ctypes as ct
    import msvcrt

    from tagstudio.previews import windows_shell

    # PyInstaller windowed builds use None for sys.std*. Retrieve inherited handles directly.
    handle = ct.WinDLL("kernel32").GetStdHandle
    handle.argtypes = [ct.c_uint32]
    handle.restype = ct.c_void_p
    file_type = ct.WinDLL("kernel32").GetFileType
    file_type.argtypes = [ct.c_void_p]
    file_type.restype = ct.c_uint32
    input_handle, output_handle = handle(-10), handle(-11)
    if file_type(input_handle) != 3 or file_type(output_handle) != 3:  # FILE_TYPE_PIPE
        return 1
    in_fd = msvcrt.open_osfhandle(input_handle, os.O_RDONLY | os.O_BINARY)
    out_fd = msvcrt.open_osfhandle(output_handle, os.O_WRONLY | os.O_BINARY)
    with (
        os.fdopen(in_fd, "rb") as source,
        os.fdopen(out_fd, "wb") as out,
        windows_shell.apartment() as initialized,
    ):
        if not initialized:
            return 1
        while actual := source.readline(_MAX_REQUEST):
            if not actual.endswith(b"\n"):
                return 1
            try:
                operation, filename, size, minimum = json.loads(actual)
                path = Path(filename)
                description, image = {"status": "unsupported"}, b""
                if operation == "association" and isinstance(filename, str):
                    description, image = _association_payload(filename)
                elif windows_shell.is_local_shell_path(path):
                    suffix = path.suffix.lower()
                    if operation == "properties" and suffix in _MEDIA_SUFFIXES:
                        description = {"properties": windows_shell.media_properties(path)}
                    elif (
                        operation in {"cached", "thumbnail"}
                        and suffix in _MEDIA_SUFFIXES | _RASTER_SUFFIXES
                        and 1 <= minimum <= size <= _MAX_SIDE
                    ):
                        description, image = windows_shell.thumbnail(
                            path, size, minimum, cache_only=operation == "cached"
                        )
                out.write(json.dumps(description).encode("ascii") + b"\n")
                out.write(image)
                out.flush()
            except BrokenPipeError:
                return 0
            except OSError, ValueError, TypeError:
                return 1
    return 0


if __name__ == "__main__":
    sys.exit(run_worker())
