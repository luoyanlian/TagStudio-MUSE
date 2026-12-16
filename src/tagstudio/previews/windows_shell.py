# SPDX-FileCopyrightText: (c) TagStudio Contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Win32 calls made by the disposable Windows media worker."""

import ctypes as ct
import os
import winreg
from collections.abc import Iterator
from contextlib import contextmanager
from ctypes import wintypes as wt
from pathlib import Path
from uuid import UUID

_ole = ct.WinDLL("ole32", use_last_error=True)
_shell = ct.WinDLL("shell32", use_last_error=True)
_props = ct.WinDLL("propsys", use_last_error=True)
_gdi = ct.WinDLL("gdi32", use_last_error=True)
_kernel = ct.WinDLL("kernel32", use_last_error=True)
_shlwapi = ct.WinDLL("shlwapi", use_last_error=True)

_THUMBNAIL_HANDLER = "{E357FCCD-A995-4576-B01F-234630154E96}"
_PROPERTY_HANDLERS = r"SOFTWARE\Microsoft\Windows\CurrentVersion\PropertySystem\PropertyHandlers"
_CACHE_ONLY = 0x1  # WTS_INCACHEONLY
_FORCE_EXTRACTION = 0x4  # WTS_FORCEEXTRACTION
_IN_PROCESS = 0x100  # WTS_EXTRACTINPROC (inside this disposable worker)
_LOW_QUALITY = 0x1  # WTS_LOWQUALITY
_RECALL_ATTRIBUTES = 0x1000 | 0x40000 | 0x400000  # OFFLINE, RECALL_ON_OPEN, RECALL_ON_DATA_ACCESS
_REPARSE_POINT = 0x400
_DIRECTORY = 0x10
_INVALID_ATTRIBUTES = 0xFFFFFFFF
_LOCAL_DRIVE_TYPES = {2, 3, 5, 6}  # removable, fixed, optical, RAM disk
_THUMBNAIL_MODULES = {"photometadatahandler.dll", "mfsrcsnk.dll", "wmpshell.dll", "mfplat.dll"}
_PROPERTY_MODULES = {
    "mfsrcsnk.dll",
    "mfmkvsrcsnk.dll",
    "msflacdecoder.dll",
    "mfmp4srcsnk.dll",
    "mfasfsrcsnk.dll",
}


class _GUID(ct.Structure):
    _fields_ = [("data", ct.c_ubyte * 16)]


def _guid(value: str) -> _GUID:
    return _GUID.from_buffer_copy(UUID(value).bytes_le)


class _PropertyKey(ct.Structure):
    _fields_ = [("format_id", _GUID), ("identifier", wt.DWORD)]


class _StringVector(ct.Structure):
    _fields_ = [("count", wt.ULONG), ("items", ct.POINTER(ct.c_wchar_p))]


class _VariantValue(ct.Union):
    _fields_ = [
        ("text", ct.c_wchar_p),
        ("texts", _StringVector),
        ("ui4", wt.ULONG),
        ("ui8", ct.c_uint64),
    ]


class _PropVariant(ct.Structure):
    _fields_ = [("kind", wt.USHORT), ("reserved", wt.USHORT * 3), ("value", _VariantValue)]


class _BitmapInfo(ct.Structure):
    _fields_ = [
        ("size", wt.DWORD),
        ("width", wt.LONG),
        ("height", wt.LONG),
        ("planes", wt.WORD),
        ("bits", wt.WORD),
        ("compression", wt.DWORD),
        ("byte_count", wt.DWORD),
        ("density_x", wt.LONG),
        ("density_y", wt.LONG),
        ("colors", wt.DWORD),
        ("important_colors", wt.DWORD),
    ]


_PVOID = ct.POINTER(ct.c_void_p)
_PGUID = ct.POINTER(_GUID)


def _bind(dll, name, restype, *argtypes):
    function = getattr(dll, name)
    function.argtypes = argtypes
    function.restype = restype
    return function


_co_init = _bind(_ole, "CoInitializeEx", ct.c_long, ct.c_void_p, wt.DWORD)
_co_close = _bind(_ole, "CoUninitialize", None)
_co_create = _bind(
    _ole, "CoCreateInstance", ct.c_long, _PGUID, ct.c_void_p, wt.DWORD, _PGUID, _PVOID
)
_create_shell_item = _bind(
    _shell, "SHCreateItemFromParsingName", ct.c_long, wt.LPCWSTR, ct.c_void_p, _PGUID, _PVOID
)
_get_store = _bind(
    _shell,
    "SHGetPropertyStoreFromParsingName",
    ct.c_long,
    wt.LPCWSTR,
    ct.c_void_p,
    wt.DWORD,
    _PGUID,
    _PVOID,
)
_get_key = _bind(
    _props, "PSGetPropertyKeyFromName", ct.c_long, wt.LPCWSTR, ct.POINTER(_PropertyKey)
)
_clear_variant = _bind(_ole, "PropVariantClear", ct.c_long, ct.POINTER(_PropVariant))
_create_dc = _bind(_gdi, "CreateCompatibleDC", wt.HDC, wt.HDC)
_delete_dc = _bind(_gdi, "DeleteDC", wt.BOOL, wt.HDC)
_get_bits = _bind(
    _gdi,
    "GetDIBits",
    ct.c_int,
    wt.HDC,
    wt.HBITMAP,
    wt.UINT,
    wt.UINT,
    ct.c_void_p,
    ct.POINTER(_BitmapInfo),
    wt.UINT,
)
_file_attributes = _bind(_kernel, "GetFileAttributesW", wt.DWORD, wt.LPCWSTR)
_drive_type = _bind(_kernel, "GetDriveTypeW", wt.UINT, wt.LPCWSTR)
_system_directory = _bind(_kernel, "GetSystemDirectoryW", wt.UINT, wt.LPWSTR, wt.UINT)
_association = _bind(
    _shlwapi,
    "AssocQueryStringW",
    ct.c_long,
    wt.DWORD,
    wt.UINT,
    wt.LPCWSTR,
    wt.LPCWSTR,
    wt.LPWSTR,
    ct.POINTER(wt.DWORD),
)


class _JobLimits(ct.Structure):
    _fields_ = [
        ("process_time", ct.c_int64),
        ("job_time", ct.c_int64),
        ("flags", wt.DWORD),
        ("min_working_set", ct.c_size_t),
        ("max_working_set", ct.c_size_t),
        ("active_processes", wt.DWORD),
        ("affinity", ct.c_size_t),
        ("priority", wt.DWORD),
        ("scheduling", wt.DWORD),
    ]


class _ExtendedJobLimits(ct.Structure):
    _fields_ = [
        ("limits", _JobLimits),
        ("io_counters", ct.c_uint64 * 6),
        ("process_memory", ct.c_size_t),
        ("job_memory", ct.c_size_t),
        ("peak_process_memory", ct.c_size_t),
        ("peak_job_memory", ct.c_size_t),
    ]


close_handle = _bind(_kernel, "CloseHandle", wt.BOOL, wt.HANDLE)
_create_job = _bind(_kernel, "CreateJobObjectW", wt.HANDLE, ct.c_void_p, wt.LPCWSTR)
_set_job = _bind(
    _kernel, "SetInformationJobObject", wt.BOOL, wt.HANDLE, ct.c_int, ct.c_void_p, wt.DWORD
)
_open_process = _bind(_kernel, "OpenProcess", wt.HANDLE, wt.DWORD, wt.BOOL, wt.DWORD)
_assign_process = _bind(_kernel, "AssignProcessToJobObject", wt.BOOL, wt.HANDLE, wt.HANDLE)


def worker_job(pid: int) -> int:
    """Bind a helper to its parent lifetime and cap its committed memory."""
    handle = _create_job(None, None)
    if not handle:
        return 0
    limits = _ExtendedJobLimits()
    limits.limits.flags = 0x2000 | 0x100  # KILL_ON_JOB_CLOSE | PROCESS_MEMORY
    limits.process_memory = 768 * 1024 * 1024
    process = _open_process(0x100 | 0x1, 0, pid)  # PROCESS_SET_QUOTA | PROCESS_TERMINATE
    try:
        if (
            process
            and _set_job(handle, 9, ct.byref(limits), ct.sizeof(limits))
            and _assign_process(handle, process)
        ):
            return handle
        close_handle(handle)
        return 0
    finally:
        if process:
            close_handle(process)


def _com_method(pointer, index, restype, *argtypes):
    table = ct.cast(pointer, ct.POINTER(ct.POINTER(ct.c_void_p))).contents
    return ct.WINFUNCTYPE(restype, ct.c_void_p, *argtypes)(table[index])


@contextmanager
def _release(pointer: ct.c_void_p) -> Iterator[ct.c_void_p]:
    try:
        yield pointer
    finally:
        if pointer:
            _com_method(pointer, 2, wt.ULONG)(pointer)


@contextmanager
def apartment() -> Iterator[bool]:
    initialized = _co_init(None, 2 | 4) >= 0  # STA, disable OLE1 DDE
    try:
        yield initialized
    finally:
        if initialized:
            _co_close()


def is_local_shell_path(path: Path) -> bool:
    """Reject devices, URLs, UNC, mapped network drives, links and cloud placeholders."""
    if (
        not path.is_absolute()
        or len(path.drive) != 2
        or path.drive[1] != ":"
        or any(":" in part or part == ".." for part in path.parts[1:])
        or _drive_type(path.anchor) not in _LOCAL_DRIVE_TYPES
    ):
        return False
    for current in (*reversed(path.parents), path):
        attributes = _file_attributes(str(current))
        if attributes == _INVALID_ATTRIBUTES or attributes & (_RECALL_ATTRIBUTES | _REPARSE_POINT):
            return False
    return not bool(attributes & _DIRECTORY)


def is_offline_file(path: Path) -> bool:
    """Detect a recall-on-access file without opening its content."""
    flags = _file_attributes(str(path))
    return flags != _INVALID_ATTRIBUTES and bool(flags & _RECALL_ATTRIBUTES)


def _registry_default(base: int, path: str) -> str:
    try:
        with winreg.OpenKey(base, path) as key:
            value, _ = winreg.QueryValueEx(key, "")
            return value if isinstance(value, str) else ""
    except OSError:
        return ""


def _uses_windows_handler(clsid: str, modules: set[str]) -> bool:
    try:
        clsid = f"{{{UUID(clsid)}}}"
    except ValueError:
        return False
    key = rf"CLSID\{clsid}"
    if _registry_default(winreg.HKEY_CLASSES_ROOT, key + r"\TreatAs"):
        return False
    target = os.path.expandvars(
        _registry_default(winreg.HKEY_CLASSES_ROOT, key + r"\InprocServer32")
    )
    module = Path(target)
    directory = ct.create_unicode_buffer(260)
    return (
        bool(_system_directory(directory, len(directory)))
        and module.parent == Path(directory.value)
        and module.name.lower() in modules
    )


def _can_extract(suffix: str) -> bool:
    handler = ct.create_unicode_buffer(64)
    length = wt.DWORD(len(handler))
    # ASSOCSTR_SHELLEXTENSION uses the effective association, including user overrides.
    result = _association(0, 16, suffix, _THUMBNAIL_HANDLER, handler, ct.byref(length))
    if result != 0:
        # Windows uses a perceived-type registration for its built-in photo provider.
        perceived_type = _registry_value(suffix, "PerceivedType")
        if perceived_type != "image":
            return False
        source = rf"SystemFileAssociations\image\shellex\{_THUMBNAIL_HANDLER}"
        return _uses_windows_handler(
            _registry_default(winreg.HKEY_CLASSES_ROOT, source), _THUMBNAIL_MODULES
        )
    return _uses_windows_handler(handler.value, _THUMBNAIL_MODULES)


def _registry_value(path: str, name: str) -> str:
    try:
        with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, path) as key:
            value, _ = winreg.QueryValueEx(key, name)
            return value if isinstance(value, str) else ""
    except OSError:
        return ""


def _looks_standalone(path: Path) -> bool:
    """Confirm files match a standalone parser before opening a handler."""
    try:
        with path.open("rb") as source:
            leading = source.read(12)
            suffix = path.suffix.lower()
            if suffix == ".mp3":
                if not leading.startswith(b"ID3"):
                    return len(leading) == 12 and leading[0] == 255 and leading[1] & 224 == 224
                size = 0
                for value in leading[6:10]:
                    size = (size << 7) | value
                # An ID3 picture can be an external link. A large tag is handled locally.
                if len(leading) < 10 or size > 16 * 1024 * 1024:
                    return False
                return b"-->\0" not in leading[10:] + source.read(max(0, size - 2))
            if suffix in {".wav", ".wave"}:
                return leading[:4] in {b"RIFF", b"RF64"} and leading[8:] == b"WAVE"
            if suffix == ".avi":
                return leading[:4] == b"RIFF" and leading[8:] == b"AVI "
            magic = {
                ".bmp": (b"BM",),
                ".gif": (b"GIF87a", b"GIF89a"),
                ".jpg": (b"\xff\xd8",),
                ".jpeg": (b"\xff\xd8",),
                ".png": (b"\x89PNG\r\n\x1a\n",),
                ".tif": (b"II*\0", b"MM\0*"),
                ".tiff": (b"II*\0", b"MM\0*"),
                ".flac": (b"fLaC",),
                ".mkv": (b"\x1aE\xdf\xa3",),
                ".webm": (b"\x1aE\xdf\xa3",),
                ".mpeg": (b"\x00\x00\x01",),
                ".mpg": (b"\x00\x00\x01",),
            }
            return leading.startswith(magic.get(suffix, ()))
    except OSError:
        return False


def _copy_bitmap(shared: ct.c_void_p, minimum: int) -> tuple[dict, bytes] | None:
    size = wt.SIZE()
    if _com_method(shared, 4, ct.c_long, ct.POINTER(wt.SIZE))(shared, ct.byref(size)) < 0:
        return None
    width, height = size.cx, size.cy
    if not (0 < min(width, height) <= max(width, height) <= 1024) or max(width, height) < minimum:
        return None
    bitmap = wt.HBITMAP()
    if _com_method(shared, 3, ct.c_long, ct.POINTER(wt.HBITMAP))(shared, ct.byref(bitmap)) < 0:
        return None
    alpha = wt.DWORD()
    has_alpha = (
        _com_method(shared, 5, ct.c_long, ct.POINTER(wt.DWORD))(shared, ct.byref(alpha)) >= 0
        and alpha.value == 2  # WTSAT_ARGB
    )
    dc = _create_dc(None)
    if not dc:
        return None
    try:
        # Negative height produces top-down BGRA, which can be loaded without row reversal.
        info = _BitmapInfo(ct.sizeof(_BitmapInfo), width, -height, 1, 32)
        pixels = ct.create_string_buffer(width * height * 4)
        if _get_bits(dc, bitmap, 0, height, pixels, ct.byref(info), 0) != height:
            return None
        return {"width": width, "height": height, "alpha": has_alpha}, pixels.raw
    finally:
        _delete_dc(dc)
        # The shared bitmap owns the HBITMAP and releases it with the COM interface.


def thumbnail(
    path: Path, size: int, minimum: int, *, cache_only: bool = False
) -> tuple[dict, bytes]:
    cache = ct.c_void_p()
    cache_class = _guid("50EF4544-AC9F-4A8E-B21B-8A26180DB13F")
    cache_iid = _guid("F676C15D-596A-4CE2-8234-33996F445DB1")
    item_iid = _guid("43826D1E-E718-42EE-BC55-A1E261C37BFE")
    if _co_create(ct.byref(cache_class), None, 1, ct.byref(cache_iid), ct.byref(cache)) < 0:
        return {"status": "unavailable"}, b""
    with _release(cache):
        item = ct.c_void_p()
        if _create_shell_item(str(path), None, ct.byref(item_iid), ct.byref(item)) < 0:
            return {"status": "unavailable"}, b""
        with _release(item):
            get_thumb = _com_method(
                cache,
                3,
                ct.c_long,
                ct.c_void_p,
                wt.UINT,
                wt.UINT,
                _PVOID,
                ct.POINTER(wt.UINT),
                ct.c_void_p,
            )
            rejected = False
            for source in (("cached",) if cache_only else ("cached", "generated")):
                if source == "cached":
                    flags = _CACHE_ONLY
                elif not _can_extract(path.suffix.lower()) or not _looks_standalone(path):
                    break
                else:
                    flags = _IN_PROCESS | (_FORCE_EXTRACTION if rejected else 0)
                bitmap = ct.c_void_p()
                quality = wt.UINT()
                status = get_thumb(
                    cache, item, size, flags, ct.byref(bitmap), ct.byref(quality), None
                )
                with _release(bitmap):
                    if status >= 0 and bitmap:
                        result = (
                            None if quality.value & _LOW_QUALITY else _copy_bitmap(bitmap, minimum)
                        )
                        if result is not None:
                            description, raw = result
                            return description | {"status": source}, raw
                        rejected = True
            return {"status": "insufficient" if rejected else "miss"}, b""


_PROPERTY_NAMES = {
    "title": "System.Title",
    "artist": "System.Music.Artist",
    "album_artist": "System.Music.AlbumArtist",
    "album": "System.Music.AlbumTitle",
    "duration": "System.Media.Duration",
}


def _variant_value(variant: _PropVariant) -> str | list[str] | float | None:
    value = variant.value
    if variant.kind in {8, 31}:  # VT_BSTR, VT_LPWSTR
        return value.text[:1024] if value.text else None
    if variant.kind == 0x101F and value.texts.items:  # VT_VECTOR | VT_LPWSTR
        return [text[:1024] for text in value.texts.items[: min(value.texts.count, 32)] if text]
    if variant.kind == 21:  # VT_UI8, the documented type of System.Media.Duration
        return value.ui8 / 10_000_000
    return None


def media_properties(path: Path) -> dict:
    handler = _registry_default(
        winreg.HKEY_LOCAL_MACHINE, rf"{_PROPERTY_HANDLERS}\{path.suffix.lower()}"
    )
    if not _uses_windows_handler(handler, _PROPERTY_MODULES) or not _looks_standalone(path):
        return {}
    store = ct.c_void_p()
    iid = _guid("886D8EEB-8CF2-4446-8D02-CDBA1DBDCF99")
    # Include only file-handler properties. GPS_READWRITE and GPS_OPENSLOWITEM are excluded.
    if _get_store(str(path), None, 1, ct.byref(iid), ct.byref(store)) < 0:
        return {}
    properties = {}
    with _release(store):
        get_value = _com_method(
            store, 5, ct.c_long, ct.POINTER(_PropertyKey), ct.POINTER(_PropVariant)
        )
        for name, canonical in _PROPERTY_NAMES.items():
            key = _PropertyKey()
            if _get_key(canonical, ct.byref(key)) < 0:
                continue
            variant = _PropVariant()
            try:
                if (
                    get_value(store, ct.byref(key), ct.byref(variant)) >= 0
                    and (value := _variant_value(variant)) is not None
                ):
                    properties[name] = value
            finally:
                _clear_variant(ct.byref(variant))
    return properties
