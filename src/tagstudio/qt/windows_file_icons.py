# SPDX-FileCopyrightText: (c) TagStudio Contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Read Windows Shell icons by file type without inspecting the library files."""

import ctypes
import sys
from collections import OrderedDict
from contextlib import suppress
from ctypes import wintypes
from functools import cache, cached_property, lru_cache
from uuid import UUID
from weakref import ref

from PySide6.QtCore import QObject, Qt, QThreadPool, Signal, Slot
from PySide6.QtGui import QImage

from tagstudio.previews.windows_media import is_association_extension, windows_association_image

_FILE_ATTRIBUTE_NORMAL = 0x80
_SHGFI_USEFILEATTRIBUTES = 0x10
_SHGFI_ICON = 0x100
_SHGFI_SYSICONINDEX = 0x4000
_SHIL_JUMBO = 4
_ILD_TRANSPARENT = 1
_RPC_E_CHANGED_MODE = -2147417850
_COINIT_APARTMENTTHREADED = 2


class _ShellFileInfo(ctypes.Structure):
    _fields_ = [
        ("icon", wintypes.HICON),
        ("index", ctypes.c_int),
        ("attributes", wintypes.DWORD),
        ("display_name", wintypes.WCHAR * 260),
        ("type_name", wintypes.WCHAR * 80),
    ]


class _ShellStockIcon(ctypes.Structure):
    _fields_ = [
        ("size", wintypes.DWORD),
        ("icon", wintypes.HICON),
        ("index", ctypes.c_int),
        ("resource_index", ctypes.c_int),
        ("resource_path", wintypes.WCHAR * 260),
    ]


class _ImageListId(ctypes.Structure):
    _fields_ = [
        ("data1", ctypes.c_uint32),
        ("data2", ctypes.c_uint16),
        ("data3", ctypes.c_uint16),
        ("data4", ctypes.c_ubyte * 8),
    ]


_IID_IMAGE_LIST = _ImageListId.from_buffer_copy(
    UUID("46eb5926-582e-4017-9fdf-e8998daa0950").bytes_le
)


class _ShellIcons:
    def __init__(self) -> None:
        shell = ctypes.WinDLL("shell32")
        user = ctypes.WinDLL("user32")
        components = ctypes.WinDLL("ole32")
        controls = ctypes.WinDLL("comctl32")

        self.file_info = shell.SHGetFileInfoW
        self.file_info.argtypes = (
            wintypes.LPCWSTR,
            wintypes.DWORD,
            ctypes.POINTER(_ShellFileInfo),
            wintypes.UINT,
            wintypes.UINT,
        )
        self.file_info.restype = ctypes.c_size_t
        self.stock_info = shell.SHGetStockIconInfo
        self.stock_info.argtypes = ctypes.c_int, wintypes.UINT, ctypes.POINTER(_ShellStockIcon)
        self.stock_info.restype = wintypes.LONG
        self.destroy_icon = user.DestroyIcon
        self.destroy_icon.argtypes = (wintypes.HICON,)
        self.destroy_icon.restype = wintypes.BOOL
        self.get_image_list = shell.SHGetImageList
        self.get_image_list.argtypes = (
            ctypes.c_int,
            ctypes.POINTER(_ImageListId),
            ctypes.POINTER(ctypes.c_void_p),
        )
        self.get_image_list.restype = wintypes.LONG
        self.get_image_list_icon = controls.ImageList_GetIcon
        self.get_image_list_icon.argtypes = wintypes.HANDLE, ctypes.c_int, wintypes.UINT
        self.get_image_list_icon.restype = wintypes.HICON
        self.release = ctypes.WINFUNCTYPE(wintypes.ULONG, ctypes.c_void_p)
        self.initialize = components.CoInitializeEx
        self.initialize.argtypes = ctypes.c_void_p, wintypes.DWORD
        self.initialize.restype = wintypes.LONG
        self.uninitialize = components.CoUninitialize
        self.uninitialize.argtypes = ()
        self.uninitialize.restype = None

    @cached_property
    def placeholder_indexes(self) -> set[int]:
        indexes: set[int] = set()
        # SIID_DOCNOASSOC and SIID_DOCASSOC are the generic document images.
        for stock_id in (0, 1):
            info = _ShellStockIcon(size=ctypes.sizeof(_ShellStockIcon))
            if self.stock_info(stock_id, _SHGFI_SYSICONINDEX, ctypes.byref(info)) == 0:
                indexes.add(info.index)
        return indexes

    def read(self, extension: str) -> QImage:
        result = self.initialize(None, _COINIT_APARTMENTTHREADED)
        if result < 0 and result != _RPC_E_CHANGED_MODE:
            return QImage()
        info = _ShellFileInfo()
        try:
            success = self.file_info(
                extension,
                _FILE_ATTRIBUTE_NORMAL,
                ctypes.byref(info),
                ctypes.sizeof(info),
                _SHGFI_USEFILEATTRIBUTES | _SHGFI_ICON | _SHGFI_SYSICONINDEX,
            )
            if not success or info.index in self.placeholder_indexes:
                return QImage()
            large = self.jumbo_image(info.index)
            return QImage.fromHICON(info.icon) if large.isNull() and info.icon else large
        finally:
            if info.icon:
                self.destroy_icon(info.icon)
            if result >= 0:
                self.uninitialize()

    def jumbo_image(self, index: int) -> QImage:
        image_list = ctypes.c_void_p()
        result = self.get_image_list(
            _SHIL_JUMBO, ctypes.byref(_IID_IMAGE_LIST), ctypes.byref(image_list)
        )
        if result < 0 or not image_list:
            return QImage()
        try:
            icon = self.get_image_list_icon(image_list, index, _ILD_TRANSPARENT)
            if not icon:
                return QImage()
            try:
                return QImage.fromHICON(icon)
            finally:
                self.destroy_icon(icon)
        finally:
            # SHGetImageList supplies an IImageList. Release is IUnknown's third method.
            vtable = ctypes.cast(image_list, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))
            self.release(vtable.contents[2])(image_list)


@cache
def _shell_icons() -> _ShellIcons:
    return _ShellIcons()


def _load_shell_icon(extension: str) -> QImage:
    result, raw = windows_association_image(extension)
    if result.get("status") != "generated":
        return QImage()
    width, height = result["width"], result["height"]
    return QImage(raw, width, height, width * 4, QImage.Format.Format_ARGB32).copy()


@lru_cache(maxsize=256)
def _cached_icon(extension: str) -> QImage:
    # Retain both successful and unavailable results only for this process.
    try:
        return _load_shell_icon(extension)
    except AttributeError, OSError, RuntimeError:
        return QImage()


def association_icon(suffix: str) -> QImage:
    """Return the Shell image for the final suffix, or a null image for fallback."""
    extension = suffix.rpartition(".")[2].lower()
    return _cached_icon(f".{extension}") if extension else QImage()


class DeferredAssociationIcons(QObject):
    """Fetch icons off the event loop and favor suffixes from the latest viewport."""

    ready = Signal(str)
    _finished = Signal(str, QImage)
    _MAX_PENDING = 96
    _MAX_IMAGES = 128

    def __init__(self) -> None:
        super().__init__()
        self._pending: OrderedDict[str, None] = OrderedDict()
        self._images: OrderedDict[str, QImage] = OrderedDict()
        self._active: str | None = None
        self._finished.connect(self._complete, Qt.ConnectionType.QueuedConnection)

    def image(self, suffix: str) -> QImage:
        suffix = suffix.rpartition(".")[2].lower()
        if sys.platform != "win32" or not is_association_extension("." + suffix):
            return QImage()
        if suffix in self._images:
            self._images.move_to_end(suffix)
            return self._images[suffix]
        if suffix != self._active:
            self._pending[suffix] = None
            self._pending.move_to_end(suffix)
            if len(self._pending) > self._MAX_PENDING:
                self._pending.popitem(last=False)
            self._start()
        return QImage()

    def _start(self) -> None:
        if self._active is not None or not self._pending:
            return
        suffix, _ = self._pending.popitem()
        self._active = suffix
        owner = ref(self)

        def read() -> None:
            icon = association_icon(suffix)
            if (receiver := owner()) is not None:
                with suppress(RuntimeError):
                    receiver._finished.emit(suffix, icon)

        QThreadPool.globalInstance().start(read)

    @Slot(str, QImage)
    def _complete(self, suffix: str, icon: QImage) -> None:
        self._images[suffix] = icon
        if len(self._images) > self._MAX_IMAGES:
            self._images.popitem(last=False)
        self._active = None
        if not icon.isNull():
            self.ready.emit(suffix)
        self._start()
