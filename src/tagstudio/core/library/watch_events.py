# SPDX-FileCopyrightText: (c) TagStudio Contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Native Windows change notifications for an open library directory."""

import ctypes
import struct
import sys
import time
from collections.abc import Callable
from contextlib import ExitStack
from ctypes import wintypes
from dataclasses import dataclass
from enum import IntEnum
from os.path import abspath, samestat
from pathlib import Path, PureWindowsPath
from threading import Event, Lock, Thread, current_thread

import structlog

logger = structlog.get_logger(__name__)

_DIRECTORY = 0x10  # FILE_ATTRIBUTE_DIRECTORY
_DIR_NAME = 0x02  # FILE_NOTIFY_CHANGE_DIR_NAME
_CONTENT_FILTER = 0x01 | _DIR_NAME | 0x04 | 0x08 | 0x10  # Name, attributes, size, last write
_BUFFER_SIZE = 64 * 1024
_WAIT_TIMEOUT = 258
_IO_PENDING = 997
_NOTIFY_ENUM_DIR = 1022
_EXTENDED_UNSUPPORTED = frozenset({1, 50, 87, 120})
_INVALID_HANDLE = ctypes.c_void_p(-1).value
_ROOT_CHECK_SECONDS = 5
_FILETIME_UNIX_EPOCH = 116_444_736_000_000_000


class ChangeAction(IntEnum):
    ADDED = 1
    REMOVED = 2
    MODIFIED = 3
    RENAMED_OLD_NAME = 4
    RENAMED_NEW_NAME = 5


@dataclass(frozen=True)
class FileChange:
    path: Path
    action: ChangeAction
    file_id: int | None = None
    is_directory: bool | None = None
    birthtime_ns: int | None = None


def _parse_changes(data: bytes, *, extended: bool) -> list[FileChange]:
    # FileName begins before any trailing structure padding, at byte 84 or 12.
    header_size = 84 if extended else 12
    changes: list[FileChange] = []
    offset = 0
    while offset < len(data):
        if len(data) - offset < header_size:
            raise ValueError("Incomplete directory notification header")
        next_offset, action_number = struct.unpack_from("<II", data, offset)
        (name_length,) = struct.unpack_from("<I", data, offset + header_size - 4)
        name_start = offset + header_size
        name_end = name_start + name_length
        if not name_length or name_length % 2 or name_end > len(data):
            raise ValueError("Invalid directory notification file name length")
        if next_offset and (
            next_offset % 4
            or offset + next_offset < name_end
            or offset + next_offset + header_size > len(data)
        ):
            raise ValueError("Invalid directory notification record offset")

        name = data[name_start:name_end].decode("utf-16-le", errors="surrogatepass")
        path = PureWindowsPath(name)
        if path.anchor or not path.parts or ".." in path.parts or ":" in name or "\0" in name:
            raise ValueError("Invalid path in directory notification")
        if action_number in ChangeAction:
            file_id, is_directory, birthtime = None, None, None
            if extended:
                file_id = struct.unpack_from("<Q", data, offset + 64)[0] or None
                is_directory = bool(struct.unpack_from("<I", data, offset + 56)[0] & _DIRECTORY)
                ticks = struct.unpack_from("<q", data, offset + 8)[0]
                if ticks:
                    birthtime = (ticks - _FILETIME_UNIX_EPOCH) * 100
            changes.append(
                FileChange(
                    Path(*path.parts), ChangeAction(action_number), file_id, is_directory, birthtime
                )
            )
        if not next_offset:
            break
        offset += next_offset
    return changes


class _Overlapped(ctypes.Structure):
    _fields_ = [
        ("internal", ctypes.c_size_t),
        ("internal_high", ctypes.c_size_t),
        ("offset", wintypes.DWORD),
        ("offset_high", wintypes.DWORD),
        ("event", wintypes.HANDLE),
    ]


class _WinApi:
    def __init__(self):
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = wintypes.HANDLE
        dword = wintypes.DWORD
        boolean = wintypes.BOOL
        overlapped = ctypes.POINTER(_Overlapped)
        void_ptr = ctypes.c_void_p
        notify_args = (handle, void_ptr, dword, boolean, dword, ctypes.POINTER(dword), overlapped)

        self.open_file = kernel.CreateFileW
        self.open_file.argtypes = (wintypes.LPCWSTR, dword, dword, void_ptr, dword, dword, handle)
        self.open_file.restype = handle
        self.create_event = kernel.CreateEventW
        self.create_event.argtypes = (void_ptr, boolean, boolean, wintypes.LPCWSTR)
        self.create_event.restype = handle
        self.set_event = kernel.SetEvent
        self.set_event.argtypes = (handle,)
        self.set_event.restype = boolean
        self.reset_event = kernel.ResetEvent
        self.reset_event.argtypes = (handle,)
        self.reset_event.restype = boolean
        self.close_handle = kernel.CloseHandle
        self.close_handle.argtypes = (handle,)
        self.close_handle.restype = boolean
        self.read_changes = kernel.ReadDirectoryChangesW
        self.read_changes.argtypes = (*notify_args, void_ptr)
        self.read_changes.restype = boolean
        self.read_extended_changes = getattr(kernel, "ReadDirectoryChangesExW", None)
        if self.read_extended_changes is not None:
            self.read_extended_changes.argtypes = (*notify_args, void_ptr, ctypes.c_int)
            self.read_extended_changes.restype = boolean
        self.get_result = kernel.GetOverlappedResult
        self.get_result.argtypes = (handle, overlapped, ctypes.POINTER(dword), boolean)
        self.get_result.restype = boolean
        self.cancel_io = kernel.CancelIoEx
        self.cancel_io.argtypes = (handle, overlapped)
        self.cancel_io.restype = boolean
        self.wait = kernel.WaitForMultipleObjects
        self.wait.argtypes = (dword, ctypes.POINTER(handle), boolean, dword)
        self.wait.restype = dword

    def event(self) -> int:
        handle = self.create_event(None, 1, 0, None)  # Manual reset, initially unsignaled.
        if not handle:
            raise ctypes.WinError(ctypes.get_last_error())
        return handle

    def wait_for(self, handles: list[int], timeout_ms: int) -> int:
        native_handles = (wintypes.HANDLE * len(handles))(*handles)
        result = self.wait(len(handles), native_handles, 0, timeout_ms)  # Wait for any handle.
        if result != _WAIT_TIMEOUT and not 0 <= result < len(handles):
            raise ctypes.WinError(ctypes.get_last_error())
        return result


def _native_path(path: Path) -> str:
    name = str(path)
    if name.startswith(("\\\\?\\", "\\\\.\\")):
        return name
    if name.startswith("\\\\"):
        return "\\\\?\\UNC\\" + name[2:]
    return "\\\\?\\" + name


class _DirectoryRead:
    """One outstanding overlapped read with worker-owned buffer and handles."""

    def __init__(self, api: _WinApi, resources: ExitStack, path: Path, *, recursive: bool):
        self.api = api
        self.recursive = recursive
        self.filter = _CONTENT_FILTER if recursive else _DIR_NAME
        self.extended = recursive and api.read_extended_changes is not None
        self.handle = api.open_file(
            _native_path(path),
            0x0001,  # FILE_LIST_DIRECTORY
            0x0007,  # Share read, write, and delete.
            None,
            3,  # OPEN_EXISTING
            0x42000000,  # FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OVERLAPPED
            None,
        )
        if self.handle in (None, _INVALID_HANDLE):
            raise ctypes.WinError(ctypes.get_last_error(), str(path))
        resources.callback(api.close_handle, self.handle)
        self.event = api.event()
        resources.callback(api.close_handle, self.event)
        self.overlapped = _Overlapped(event=self.event)
        self.buffer = (ctypes.c_uint32 * (_BUFFER_SIZE // 4))()
        self.pending = False
        resources.callback(self.cancel)

    def arm(self) -> None:
        if not self.api.reset_event(self.event):
            raise ctypes.WinError(ctypes.get_last_error())
        self.overlapped = _Overlapped(event=self.event)
        args = (
            self.handle,
            self.buffer,
            _BUFFER_SIZE,
            self.recursive,
            self.filter,
            None,
            ctypes.byref(self.overlapped),
            None,
        )
        read_extended = self.api.read_extended_changes
        error = 0
        if self.extended and read_extended is not None:
            success = read_extended(*args, 2)  # ReadDirectoryNotifyExtendedInformation
            error = 0 if success else ctypes.get_last_error()
            if error in _EXTENDED_UNSUPPORTED:
                self.extended = False
        if not self.extended:
            success = self.api.read_changes(*args)
            error = 0 if success else ctypes.get_last_error()
        if error not in (0, _IO_PENDING):
            raise ctypes.WinError(error)
        self.pending = True

    def finish(self) -> bytes:
        count = wintypes.DWORD()
        success = self.api.get_result(
            self.handle, ctypes.byref(self.overlapped), ctypes.byref(count), 0
        )
        self.pending = False
        if success:
            return ctypes.string_at(self.buffer, count.value)
        error = ctypes.get_last_error()
        if self.extended and error in _EXTENDED_UNSUPPORTED:
            self.extended = False
            return b""
        if error == _NOTIFY_ENUM_DIR:
            return b""
        raise ctypes.WinError(error)

    def cancel(self) -> None:
        if self.pending:
            overlapped = ctypes.byref(self.overlapped)
            self.api.cancel_io(self.handle, overlapped)
            # The kernel can access the OVERLAPPED and buffer until completion.
            count = wintypes.DWORD()
            self.api.get_result(self.handle, overlapped, ctypes.byref(count), 1)
            self.pending = False


class WindowsDirectoryWatcher:
    """Forward recursive changes and gaps from a single native worker thread.

    Callbacks run on the worker. Cancellation on close makes an outstanding
    read complete before the worker returns and releases its handles.
    """

    def __init__(
        self,
        root: Path,
        on_events: Callable[[list[FileChange]], None],
        on_gap: Callable[[], None],
    ):
        self.root = Path(abspath(root))
        self.on_events = on_events
        self.on_gap = on_gap
        self._lock = Lock()
        self._stop = Event()
        self._ready = Event()
        self._start_delayed = False
        self._thread: Thread | None = None
        self._stop_handle: int | None = None
        self._api: _WinApi | None = None

    def start(self) -> None:
        """Start listening, allowing a short initial arm before an opening scan."""
        with self._lock:
            if self._thread is not None or self._stop.is_set():
                return
            if sys.platform != "win32":
                raise OSError("Windows directory notifications require Windows")
            self._api = _WinApi()
            self._stop_handle = self._api.event()
            self._thread = Thread(
                target=self._run,
                args=(self._api, self._stop_handle),
                name="TagStudio directory watcher",
                daemon=True,
            )
            self._thread.start()
        if not self._ready.wait(0.1):
            with self._lock:
                self._start_delayed = not self._ready.is_set()

    def close(self, *, wait: bool = True) -> Thread | None:
        """Stop listening and wait for any callback already running."""
        with self._lock:
            self._stop.set()
            if self._api is not None and self._stop_handle is not None:
                self._api.set_event(self._stop_handle)
            thread = self._thread
        if wait and thread is not None and thread is not current_thread():
            thread.join()
        return thread

    def _report_gap(self) -> None:
        if not self._stop.is_set():
            self.on_gap()

    def _run(self, api: _WinApi, stop_handle: int) -> None:
        delay_ms = 250
        disconnected = False

        def attached() -> None:
            nonlocal disconnected, delay_ms
            with self._lock:
                delayed_start = self._start_delayed
                self._start_delayed = False
                self._ready.set()
            if disconnected or delayed_start:
                self._report_gap()
            disconnected = False
            delay_ms = 250

        try:
            while not self._stop.is_set():
                try:
                    self._watch(api, stop_handle, attached)
                except OSError as error:
                    self._ready.set()
                    if not disconnected:
                        logger.warning(
                            "Directory watcher disconnected", path=self.root, error=error
                        )
                        disconnected = True
                        self._report_gap()
                    api.wait_for([stop_handle], delay_ms)
                    delay_ms = min(delay_ms * 2, 5000)
        finally:
            with self._lock:
                api.close_handle(stop_handle)
                self._stop_handle = None
                self._ready.set()

    def _watch(self, api: _WinApi, stop_handle: int, attached: Callable[[], None]) -> None:
        identity = self.root.stat()
        with ExitStack() as resources:
            main = _DirectoryRead(api, resources, self.root, recursive=True)
            main.arm()
            readers = [main]
            if self.root.parent != self.root:
                # The root handle does not report a rename of the root itself.
                # Parent access may be restricted even when the library is accessible.
                try:
                    with ExitStack() as parent_resources:
                        parent = _DirectoryRead(
                            api, parent_resources, self.root.parent, recursive=False
                        )
                        parent.arm()
                        resources.enter_context(parent_resources.pop_all())
                    readers.insert(0, parent)
                except OSError as error:
                    logger.debug(
                        "Directory watcher cannot monitor parent", path=self.root, error=error
                    )

            if not samestat(self.root.stat(), identity):
                raise OSError("Library directory changed while opening its watcher")
            attached()
            handles = [stop_handle, *(reader.event for reader in readers)]
            next_root_check = time.monotonic() + _ROOT_CHECK_SECONDS
            while not self._stop.is_set():
                timeout = max(0, int((next_root_check - time.monotonic()) * 1000))
                ready = api.wait_for(handles, timeout)
                if ready == 0:
                    break
                if ready == _WAIT_TIMEOUT or time.monotonic() >= next_root_check:
                    if not samestat(self.root.stat(), identity):
                        raise OSError("Library directory was replaced")
                    next_root_check = time.monotonic() + _ROOT_CHECK_SECONDS
                    if ready == _WAIT_TIMEOUT:
                        continue

                reader = readers[ready - 1]
                extended = reader.extended
                data = reader.finish()
                reader.arm()  # Start the next read before parsing or calling the consumer.
                if not data:
                    self._report_gap()
                    continue
                try:
                    changes = _parse_changes(data, extended=extended)
                except ValueError as error:
                    logger.warning(
                        "Invalid directory watcher notifications", path=self.root, error=error
                    )
                    self._report_gap()
                    continue
                if reader is main:
                    if changes and not self._stop.is_set():
                        self.on_events(changes)
                elif any(change.path.name.lower() == self.root.name.lower() for change in changes):
                    raise OSError("Library directory name changed")
