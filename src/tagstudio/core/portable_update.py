# SPDX-FileCopyrightText: (c) TagStudio Contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Verify local Windows release files and archive obsolete, previously verified files."""

import json
import ntpath
import re
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from hashlib import sha256
from pathlib import Path

import structlog

from tagstudio.core.constants import FORK_VERSION, PRODUCT_NAME
from tagstudio.core.library.alchemy.constants import DB_VERSION
from tagstudio.core.utils.local_files import (
    ensure_local_directory,
    hash_file,
    local_stat,
    write_local_bytes,
)

RELEASE_MANIFEST = "release_manifest.json"
INSTALLED_MANIFEST = "installed_manifest.json"
CONFIG_FORMAT = 1
LOCAL_RELEASE_SERIES = "local-test"
STABLE_RELEASE_SERIES = "SR"
# Frozen into the program. A manifest alone cannot opt a test binary into SR.
RUNNING_SERIES = LOCAL_RELEASE_SERIES
_LICENSE_FILES = frozenset(
    {"LICENSE", "LICENSES/SOURCE.md", "LICENSES/THIRD_PARTY_NOTICES.md", "tools/FFmpeg-LICENSE.txt"}
)
_MANIFEST_FORMAT = 1
_DIGEST = re.compile(r"[a-f0-9]{64}\Z")
_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9.+-]{0,79}\Z")
_REQUIRED_FILES = frozenset(
    {
        f"{PRODUCT_NAME}.exe",
        "portable.flag",
        "_internal/base_library.zip",
        "tools/ffmpeg.exe",
        "tools/ffprobe.exe",
    }
)
_ROOT_FILES = frozenset(
    {
        f"{PRODUCT_NAME}.exe",
        "portable.flag",
        "LICENSE",
        "FFmpeg-source.md",
        "使用说明.md",
        "更新说明.md",
        "Update.md",
    }
)
_TOOL_FILES = frozenset({"ffmpeg.exe", "ffprobe.exe", "FFmpeg-LICENSE.txt"})
_PROTECTED_DIRECTORIES = frozenset(
    {"userdata", ".tagstudio", "config", "libraries", "backups", "custom_covers", "thumbs"}
)
_MAX_MANIFEST_SIZE = 8 * 1024 * 1024

type UpdateProgress = Callable[[str, int | None, int | None], None]

logger = structlog.get_logger(__name__)


class PortableUpdateError(OSError):
    """The local portable release could not be verified or published."""


@dataclass(frozen=True)
class ManagedFile:
    size: int
    sha256: str


@dataclass(frozen=True)
class ReleaseManifest:
    format: int
    product: str
    version: str
    release_series: str
    build_id: str
    config_format: int
    database_format: int
    files: dict[str, ManagedFile]


@dataclass(frozen=True)
class PreparedUpdate:
    root: Path
    user_data: Path
    manifest: ReleaseManifest
    release_bytes: bytes
    previous_manifest: ReleaseManifest | None
    previous_bytes: bytes | None
    warnings: tuple[str, ...]


def _progress(
    callback: UpdateProgress | None,
    stage: str,
    count: int | None = None,
    total: int | None = None,
) -> None:
    if callback is not None:
        callback(stage, count, total)


def _encode(data: object) -> bytes:
    return (json.dumps(data, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")


def _build_id(manifest: ReleaseManifest) -> str:
    content = asdict(manifest)
    content.pop("build_id")
    return sha256(_encode(content)).hexdigest()


def _unique_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate manifest key: {key}")
        result[key] = value
    return result


def _managed_path(relative: str) -> bool:
    parts = relative.split("/")
    if any(
        not part
        or part in (".", "..")
        or "\\" in part
        or ":" in part
        or ntpath.isreserved(part)
        or part.casefold() in _PROTECTED_DIRECTORIES
        for part in parts
    ):
        return False
    if len(parts) == 1:
        return relative in _ROOT_FILES
    if parts[0] == "tools":
        return len(parts) == 2 and parts[1] in _TOOL_FILES
    return parts[0] in ("_internal", "LICENSES")


def _version_number(version: str) -> tuple[int, int, int]:
    if not re.fullmatch(r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*))?", version):
        raise ValueError("Unsupported portable release version.")
    major, minor, *patch = version.split(".")
    return int(major), int(minor), int(patch[0]) if patch else 0


def _parse_manifest(data: object) -> ReleaseManifest:
    if not isinstance(data, dict):
        raise ValueError("Manifest must be an object.")
    fields = set(ReleaseManifest.__dataclass_fields__)
    if set(data) != fields or data["product"] != PRODUCT_NAME:
        raise ValueError("The manifest is for a different product or has unexpected fields.")
    for key in ("format", "config_format", "database_format"):
        if type(data[key]) is not int or data[key] < 1:
            raise ValueError(f"Invalid manifest format field: {key}")
    if data["format"] != _MANIFEST_FORMAT:
        raise ValueError("Unsupported manifest format.")
    for key in ("version", "release_series"):
        if not isinstance(data[key], str) or not _IDENTIFIER.fullmatch(data[key]):
            raise ValueError(f"Invalid manifest field: {key}")
    if data["release_series"] not in (LOCAL_RELEASE_SERIES, STABLE_RELEASE_SERIES):
        raise ValueError("Unknown release series.")
    version = _version_number(data["version"])
    if not isinstance(data["build_id"], str) or not _DIGEST.fullmatch(data["build_id"]):
        raise ValueError("Invalid build identifier.")
    entries = data["files"]
    if not isinstance(entries, dict) or not _REQUIRED_FILES.issubset(entries):
        raise ValueError("The manifest omits essential files.")
    folded_names: set[str] = set()
    files: dict[str, ManagedFile] = {}
    for path, file in entries.items():
        folded = path.casefold()
        if not _managed_path(path) or folded in folded_names:
            raise ValueError(f"Unmanaged, unsafe or duplicate program path: {path}")
        folded_names.add(folded)
        if (
            not isinstance(file, dict)
            or set(file) != {"size", "sha256"}
            or type(file["size"]) is not int
            or file["size"] < 0
            or not isinstance(file["sha256"], str)
            or not _DIGEST.fullmatch(file["sha256"])
        ):
            raise ValueError(f"Invalid file record: {path}")
        files[path] = ManagedFile(file["size"], file["sha256"])
    needs_notices = data["release_series"] == STABLE_RELEASE_SERIES or version >= (1, 7, 7)
    if needs_notices and any(path not in files or not files[path].size for path in _LICENSE_FILES):
        raise ValueError("The release omits a required license or source notice.")
    manifest = ReleaseManifest(
        format=data["format"],
        product=data["product"],
        version=data["version"],
        release_series=data["release_series"],
        build_id=data["build_id"],
        config_format=data["config_format"],
        database_format=data["database_format"],
        files=files,
    )
    if manifest.build_id != _build_id(manifest):
        raise ValueError("The manifest does not match the build identifier.")
    return manifest


def _read_bytes(root: Path, path: Path) -> bytes | None:
    metadata = local_stat(root, path)
    if metadata is None:
        return None
    if metadata.st_size > _MAX_MANIFEST_SIZE:
        raise ValueError("The manifest is unexpectedly large.")
    return path.read_bytes()


def _read_manifest(root: Path) -> tuple[ReleaseManifest, bytes]:
    raw = _read_bytes(root, root / RELEASE_MANIFEST)
    if raw is None:
        raise ValueError("The release manifest is missing. Extract the complete ZIP again.")
    return _parse_manifest(json.loads(raw, object_pairs_hook=_unique_pairs)), raw


def write_release_manifest(
    staging_root: Path, *, version: str, release_series: str = LOCAL_RELEASE_SERIES
) -> ReleaseManifest:
    """Record files from a clean, newly built distribution staging directory."""
    files: dict[str, ManagedFile] = {}
    for path in sorted(staging_root.rglob("*")):
        relative = path.relative_to(staging_root).as_posix()
        if relative == RELEASE_MANIFEST:
            continue
        if path.is_dir():
            local_stat(staging_root, path, directory=True)
            if path.name.casefold() in _PROTECTED_DIRECTORIES:
                raise ValueError(f"Protected directory in release staging: {relative}")
            continue
        if not _managed_path(relative):
            raise ValueError(f"Unexpected program file in release staging: {relative}")
        info = local_stat(staging_root, path)
        if info is None:
            raise ValueError(f"Missing staged program file: {relative}")
        files[relative] = ManagedFile(info.st_size, hash_file(path))
    manifest = ReleaseManifest(
        format=_MANIFEST_FORMAT,
        product=PRODUCT_NAME,
        version=version,
        release_series=release_series,
        build_id="",
        config_format=CONFIG_FORMAT,
        database_format=DB_VERSION,
        files=files,
    )
    manifest = replace(manifest, build_id=_build_id(manifest))
    _parse_manifest(asdict(manifest))
    write_local_bytes(staging_root, staging_root / RELEASE_MANIFEST, _encode(asdict(manifest)))
    return manifest


def _verify_file(root: Path, relative: str, entry: ManagedFile, *, digest: bool) -> None:
    path = root / relative
    attributes = local_stat(root, path)
    if attributes is None:
        raise PortableUpdateError(f"Missing program file: {relative}")
    if entry.size != attributes.st_size:
        raise PortableUpdateError(f"Program file size mismatch: {relative}")
    if digest and entry.sha256 != hash_file(path):
        raise PortableUpdateError(f"Program file digest mismatch: {relative}")


def _installed_manifest(raw: bytes) -> ReleaseManifest:
    receipt = json.loads(raw, object_pairs_hook=_unique_pairs)
    if not isinstance(receipt, dict) or receipt.get("verified") is not True:
        raise ValueError("Missing successful verification record.")
    return _parse_manifest(receipt.get("manifest"))


def _check_target(current: ReleaseManifest) -> None:
    if (
        current.version != FORK_VERSION
        or current.release_series != RUNNING_SERIES
        or current.config_format != CONFIG_FORMAT
        or current.database_format != DB_VERSION
    ):
        raise PortableUpdateError("The release manifest is incompatible with the running build.")


def _check_previous(
    root: Path, current: ReleaseManifest, raw: bytes | None
) -> ReleaseManifest | None:
    _check_target(current)
    recovery = (
        "请保留整个旧目录与 UserData，使用配套备份恢复。详见更新说明.md。\n"
        "Keep the old folder and UserData. Restore a matching backup. See Update.md."
    )
    if raw is None:
        libraries = root / "UserData" / "Libraries"
        if local_stat(root, libraries, directory=True) and any(
            entry.name != ".registry.lock" for entry in libraries.iterdir()
        ):
            raise PortableUpdateError(
                f"Missing installation record for existing libraries. {recovery}"
            )
        return None
    try:
        previous = _installed_manifest(raw)
    except (ValueError, RecursionError) as error:
        raise PortableUpdateError(f"Invalid installation record. {recovery}") from error
    if previous.release_series != current.release_series:
        raise PortableUpdateError(f"Cross-series overlay is unsafe. {recovery}")
    if (
        _version_number(previous.version) > _version_number(current.version)
        or previous.database_format not in {402, 403, DB_VERSION}
        or previous.config_format != CONFIG_FORMAT
    ):
        raise PortableUpdateError(f"Incompatible data format or downgrade. {recovery}")
    return previous


def preflight_portable_series(root: Path) -> None:
    """Refuse incompatible profiles before Qt can save preferences or open a library."""
    current, _ = _read_manifest(root)
    _check_previous(root, current, _read_bytes(root, root / "UserData" / INSTALLED_MANIFEST))


def prepare_portable_update(
    portable_root: Path | None, user_data_dir: Path, *, progress: UpdateProgress | None = None
) -> PreparedUpdate | None:
    """Verify the current package without recording a successful installation."""
    if portable_root is None:
        return None
    root = portable_root
    if user_data_dir != root / "UserData":
        raise PortableUpdateError("Portable UserData must be beside the executable.")
    _progress(progress, "check")
    try:
        current, release_bytes = _read_manifest(root)
        previous_bytes = _read_bytes(root, user_data_dir / INSTALLED_MANIFEST)
        previous = _check_previous(root, current, previous_bytes)
        warnings: list[str] = []
        if previous is None and ((root / "config").exists() or (root / "TagStudio.exe").exists()):
            warnings.append("No previous verified manifest was found. Old files retained.")

        if previous and previous.build_id == current.build_id:
            for relative in _REQUIRED_FILES | (_LICENSE_FILES & current.files.keys()):
                _verify_file(root, relative, current.files[relative], digest=False)
            return None

        total = len(current.files)
        _progress(progress, "verify", 0, total)
        for count, (relative, entry) in enumerate(current.files.items(), 1):
            _verify_file(root, relative, entry, digest=True)
            _progress(progress, "verify", count, total)
        return PreparedUpdate(
            root, user_data_dir, current, release_bytes, previous, previous_bytes, tuple(warnings)
        )
    except PortableUpdateError:
        raise
    except (OSError, ValueError, RecursionError) as error:
        raise PortableUpdateError(f"Could not verify the portable release: {error}") from error


def _quarantine(update: PreparedUpdate, progress: UpdateProgress | None) -> list[str]:
    previous = update.previous_manifest
    if update.previous_bytes is None:
        return []
    previous_id = (
        sha256(update.previous_bytes).hexdigest() if previous is None else previous.build_id
    )
    archive = update.user_data / "backups" / "program-updates"
    archive /= f"{previous_id[:16]}-to-{update.manifest.build_id[:16]}"
    _progress(progress, "backup")
    ensure_local_directory(update.root, archive)
    previous_record = archive / "previous-installed-manifest.json"
    if local_stat(update.root, previous_record) is None:
        write_local_bytes(update.root, previous_record, update.previous_bytes)
    if previous is None:
        return []

    current = {path.casefold() for path in update.manifest.files}
    old_program_files = {
        path: entry for path, entry in previous.files.items() if path.casefold() not in current
    }
    warnings: list[str] = []
    if old_program_files:
        _progress(progress, "cleanup", 0, len(old_program_files))
    for index, (relative, entry) in enumerate(old_program_files.items(), 1):
        source = update.root / relative
        try:
            metadata = local_stat(update.root, source)
            if metadata is not None:
                if metadata.st_nlink != 1:
                    raise OSError("The file has multiple hard links.")
                _verify_file(update.root, relative, entry, digest=True)
                destination = archive / "program-files" / relative
                ensure_local_directory(update.root, destination.parent)
                if local_stat(update.root, destination) is not None:
                    raise OSError("An archived copy already exists.")
                latest = local_stat(update.root, source)
                if latest is None or (
                    latest.st_ino,
                    latest.st_dev,
                    latest.st_size,
                    latest.st_mtime_ns,
                ) != (metadata.st_ino, metadata.st_dev, metadata.st_size, metadata.st_mtime_ns):
                    raise OSError("The file changed during verification.")
                source.rename(destination)
        except OSError as error:
            warnings.append(f"Kept {relative}: {error}")
        _progress(progress, "cleanup", index, len(old_program_files))
    return warnings


def finalize_portable_update(
    update: PreparedUpdate | None, *, progress: UpdateProgress | None = None
) -> tuple[str, ...]:
    """Publish a successful record after application initialization and safe archival."""
    if update is None:
        return ()
    from PySide6.QtCore import QLockFile

    root = update.root
    installed = update.user_data / INSTALLED_MANIFEST
    try:
        ensure_local_directory(root, update.user_data)
        lock_path = update.user_data / ".portable-update.lock"
        local_stat(root, lock_path)
        lock = QLockFile(str(lock_path))
        lock.setStaleLockTime(0)
        if not lock.tryLock(0):
            raise PortableUpdateError("Another process is publishing the portable installation.")
        try:
            if _read_bytes(root, root / RELEASE_MANIFEST) != update.release_bytes:
                raise PortableUpdateError("The release selection changed during verification.")
            latest = _read_bytes(root, installed)
            if latest != update.previous_bytes:
                raise PortableUpdateError("The installed state changed during verification.")
            warnings = (*update.warnings, *_quarantine(update, progress))
            _progress(progress, "finalize")
            receipt = {"verified": True, "manifest": asdict(update.manifest), "warnings": warnings}
            write_local_bytes(root, installed, _encode(receipt))
        finally:
            lock.unlock()
        for warning in warnings:
            logger.warning("Portable update", detail=warning)
        return warnings
    except PortableUpdateError:
        raise
    except (OSError, ValueError, RecursionError) as error:
        raise PortableUpdateError(f"Could not finish the portable update: {error}") from error
