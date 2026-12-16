# SPDX-FileCopyrightText: (c) TagStudio Contributors
# SPDX-License-Identifier: GPL-3.0-only


import json
import os
import re
import shutil
import sys
from collections.abc import Callable
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile

import structlog
from PySide6.QtCore import QLockFile, QSettings

from tagstudio.core.enums import AppCacheItems
from tagstudio.core.portable_runtime import portable_root, prepare_portable_runtime
from tagstudio.core.utils.local_files import (
    ensure_local_directory,
    hash_file,
    local_stat,
    write_local_bytes,
)
from tagstudio.qt.app_settings import AppSettings

logger = structlog.get_logger(__name__)

_RELATIVE_PREFIX = "portable-relative:"
_MIGRATION_STATE = ".global-config-migration.json"
_ASSETS = {
    "appearance": re.compile(r"background-[a-f0-9]{64}\.png\Z"),
    "file-icon-images": re.compile(r"icon-[a-f0-9]{32}\.webp\Z"),
}
_PROFILE_NAMES = ("file-icons.backup.json", "file-icons.json", "settings.toml")


@dataclass(frozen=True)
class ConfigFiles:
    settings_path: Path
    ui_cache: QSettings
    portable_root: Path | None
    user_data_dir: Path


def _portable_file(root: Path, path: Path, suffix: str) -> Path:
    """Resolve CLI overrides relative to the EXE and reject redirections or aliases."""
    if not path.is_absolute():
        if path.anchor:
            raise OSError(f"Invalid portable path: {path}")
        path = root / path
    relative = path.relative_to(root)
    if (
        path.suffix.lower() != suffix
        or ".." in relative.parts
        or any(":" in part for part in relative.parts)
    ):
        raise OSError(f"Invalid portable path: {path}")
    metadata = local_stat(root, path)
    if not path.resolve().is_relative_to(root) or (metadata is not None and metadata.st_nlink > 1):
        raise OSError(f"Linked portable file: {path}")
    return path


def _installed_ui_cache() -> QSettings:
    return QSettings(
        QSettings.Format.IniFormat,
        QSettings.Scope.UserScope,
        "TagStudio",
        "TagStudio",
    )


def _copy_missing_file(
    root: Path,
    source: Path,
    destination: Path,
    *,
    edit_copy: Callable[[Path], None] | None = None,
) -> bool:
    if local_stat(root, destination) is not None:
        return False

    ensure_local_directory(root, destination.parent)
    staged_path: Path | None = None
    try:
        with (
            source.open("rb") as original,
            NamedTemporaryFile(dir=destination.parent, delete=False, suffix=".ini") as staged,
        ):
            staged_path = Path(staged.name)
            shutil.copyfileobj(original, staged)
            staged.flush()
            os.fsync(staged.fileno())
        if hash_file(staged_path) != hash_file(source):
            raise OSError(f"Legacy configuration changed while copying: {source}")
        if edit_copy is not None:
            edit_copy(staged_path)
        try:
            local_stat(root, destination)
            if sys.platform == "win32":
                # Windows rename fails if another process has created the destination.
                staged_path.rename(destination)
            else:
                destination.hardlink_to(staged_path)
        except FileExistsError:
            return False
    finally:
        if staged_path is not None:
            staged_path.unlink(missing_ok=True)
    return True


def _legacy_profile(directory: Path, settings: Path) -> dict[Path, Path]:
    if local_stat(directory, directory, directory=True) is None:
        return {}
    files: dict[Path, Path] = {}
    for subdirectory, pattern in _ASSETS.items():
        assets = directory / subdirectory
        if local_stat(directory, assets, directory=True) is None:
            continue
        for asset in assets.iterdir():
            if pattern.fullmatch(asset.name) and local_stat(directory, asset) is not None:
                files[Path(subdirectory) / asset.name] = asset
    for name in _PROFILE_NAMES:
        path = settings if name == "settings.toml" else directory / name
        if local_stat(directory, path) is not None:
            files[Path(name)] = path
    return files


def _backup_and_publish(
    root: Path,
    user_data: Path,
    phase: str,
    files: dict[Path, Path],
    *,
    edit_copy: Callable[[Path], None] | None = None,
) -> bool:
    if not files:
        return True
    fingerprints = {path: hash_file(source) for path, source in files.items()}
    snapshot = sha256(
        json.dumps(
            {path.as_posix(): digest for path, digest in fingerprints.items()}, sort_keys=True
        ).encode("utf-8")
    ).hexdigest()[:16]
    backup = user_data / "backups" / "legacy-global-config" / phase / snapshot
    for relative, source in files.items():
        retained = backup / relative
        _copy_missing_file(root, source, retained)
        if hash_file(retained) != fingerprints[relative]:
            raise OSError(f"Legacy configuration changed or its backup is invalid: {source}")
    if (
        phase == "profile"
        and Path("settings.toml") in files
        and local_stat(root, user_data / "settings.toml") is None
    ):
        try:
            AppSettings.read_settings(backup / "settings.toml")
        except ValueError as error:
            logger.warning("Damaged same-directory settings preserved", backup=backup, error=error)
            return False
    for relative in files:
        retained = backup / relative
        _copy_missing_file(root, retained, user_data / relative, edit_copy=edit_copy)
    return True


def _read_migration_state(root: Path, path: Path) -> set[str]:
    if local_stat(root, path) is None:
        return set()
    try:
        data = json.loads(path.read_bytes())
    except ValueError as error:
        raise OSError("The global configuration migration record is damaged.") from error
    if (
        not isinstance(data, dict)
        or data.get("format") != 1
        or not isinstance(completed := data.get("completed"), list)
        or any(phase not in ("profile", "recents") for phase in completed)
    ):
        raise OSError("The global configuration migration record is invalid.")
    return set(completed)


def _migrate_portable_config(root: Path, user_data: Path, *, profile: bool, recents: bool) -> None:
    phases = {name for name, enabled in (("profile", profile), ("recents", recents)) if enabled}
    if not phases:
        return
    legacy = root / "config"
    marker = user_data / _MIGRATION_STATE
    completed = _read_migration_state(root, marker)
    if phases.issubset(completed):
        return

    lock_path = user_data / ".global-config-migration.lock"
    local_stat(root, lock_path)
    lock = QLockFile(str(lock_path))
    lock.setStaleLockTime(0)
    if not lock.tryLock(0):
        raise OSError("Another process is preparing portable configuration.")
    try:
        completed = _read_migration_state(root, marker)
        if "profile" in phases - completed:
            local_stat(root, legacy, directory=True)
            files = _legacy_profile(legacy, legacy / "settings.toml")
            if _backup_and_publish(root, user_data, "profile", files):
                completed.add("profile")
        if "recents" in phases - completed:
            local_stat(root, legacy, directory=True)
            old_cache = legacy / "ui.ini"
            if local_stat(root, old_cache) is not None:
                _backup_and_publish(
                    root,
                    user_data,
                    "recents",
                    {Path("ui.ini"): old_cache},
                    edit_copy=lambda path: _rebase_copied_recents(
                        QSettings(str(path), QSettings.Format.IniFormat), root
                    ),
                )
            completed.add("recents")
        write_local_bytes(
            root,
            marker,
            json.dumps({"format": 1, "completed": sorted(completed)}).encode("utf-8"),
        )
    finally:
        lock.unlock()


def read_portable_settings(path: Path) -> AppSettings:
    """Recover from an invalid portable profile while keeping its original bytes."""
    try:
        return AppSettings.read_settings(path)
    except ValueError as error:
        damaged = path.read_bytes()
        name = f"{sha256(damaged).hexdigest()}.toml"
        backup = path.parent / "backups" / "damaged-settings" / name
        if local_stat(path.parent, backup) is None:
            write_local_bytes(path.parent, backup, damaged)
        logger.warning("Damaged portable settings preserved", path=path, backup=backup, error=error)
        return AppSettings(loaded_from=path)


def encode_library_path(path: Path, portable_root: Path | None) -> str:
    """Use a tagged relative path for a library on the same drive as the app."""
    if portable_root is None:
        return str(path)

    absolute_path = Path(os.path.abspath(path))
    try:
        relative = Path(os.path.relpath(absolute_path, portable_root))
    except ValueError:
        return str(absolute_path)
    return _RELATIVE_PREFIX + relative.as_posix()


def decode_library_path(value: object, portable_root: Path | None) -> Path | None:
    """Resolve a tagged cache value against the executable directory."""
    if not isinstance(value, str) or not value:
        return None
    if not value.startswith(_RELATIVE_PREFIX):
        path = Path(value)
        return path if portable_root is None or path.is_absolute() else None
    if portable_root is None:
        return None

    relative = value.removeprefix(_RELATIVE_PREFIX)
    path = Path(relative)
    if not relative or path.anchor:
        return None
    return Path(os.path.abspath(portable_root / path))


def _rebase_copied_recents(cache: QSettings, portable_root: Path) -> None:
    keys = cache.allKeys()
    if cache.status() != QSettings.Status.NoError:
        raise OSError(f"Cannot read portable UI configuration at {cache.fileName()}.")
    for key in keys:
        if key == AppCacheItems.LAST_LIBRARY or key.startswith(f"{AppCacheItems.LIBS_LIST}/"):
            raw = cache.value(key, "", type=str)
            path = decode_library_path(raw, portable_root)
            if path is not None:
                cache.setValue(key, encode_library_path(path, portable_root))
    cache.sync()
    if cache.status() != QSettings.Status.NoError:
        raise OSError(f"Cannot update portable UI configuration at {cache.fileName()}.")


def open_config_files(
    installed_settings: Path,
    settings_override: str | Path | None,
    cache_override: str | Path | None,
) -> ConfigFiles:
    """Select application config paths and migrate files from the same portable root."""
    root = portable_root()
    settings = Path(settings_override) if settings_override else installed_settings
    cache_path = Path(cache_override) if cache_override else None
    user_data = root / "UserData" if root is not None else settings.absolute().parent / "UserData"
    if root is not None:
        try:
            from tagstudio.core.library.transfer import apply_pending_user_data_restore

            if apply_pending_user_data_restore(user_data) is not None:
                # A restore replaces the entire UserData tree, including Temp.
                prepare_portable_runtime()
            ensure_local_directory(root, user_data)
            settings = _portable_file(
                root, settings if settings_override else user_data / "settings.toml", ".toml"
            )
            cache_path = _portable_file(root, cache_path or user_data / "ui.ini", ".ini")
            local_stat(root, Path(f"{cache_path}.lock"))
            for name in _PROFILE_NAMES[:-1]:
                local_stat(root, settings.parent / name)
            for name in _ASSETS:
                local_stat(root, settings.parent / name, directory=True)
            _migrate_portable_config(
                root,
                user_data,
                profile=not settings_override,
                recents=not cache_override,
            )
        except (OSError, ValueError) as error:
            raise OSError(
                f"Cannot prepare portable configuration in {user_data}: {error}"
            ) from error

    cache = (
        _installed_ui_cache()
        if cache_path is None
        else QSettings(str(cache_path), QSettings.Format.IniFormat)
    )
    if root is not None and not cache.isWritable():
        raise OSError(f"Cannot write portable UI configuration at {cache.fileName()}.")
    return ConfigFiles(settings, cache, root, user_data)
