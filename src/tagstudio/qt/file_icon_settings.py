# SPDX-FileCopyrightText: (c) TagStudio Contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Global file icon settings and persistent managed WebP resources."""

import json
import re
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass, field, replace
from hashlib import sha256
from io import BytesIO
from os import fsync
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import uuid4

import structlog
from PIL import Image
from PySide6.QtCore import QLockFile

from tagstudio.core.file_icon_rules import (
    DEFAULT_CLASSIFICATION_VERSION,
    IconCategory,
    normalize_suffix,
)
from tagstudio.previews.cover_crop import COVER_SIZE, _check_webp_dimensions

logger = structlog.get_logger(__name__)
_SCHEMA_VERSION = 1
_ICON_ID = re.compile(r"icon-[a-f0-9]{32}\.webp\Z")
MAX_FILE_ICON_BYTES = 4 * 1024 * 1024
DEFAULT_AUTOMATIC_THUMBNAILS = True
_Revision = tuple[bytes | None, bytes | None]


@dataclass
class FileIconSettings:
    """An editable snapshot with the generation from which it was loaded."""

    style: str = "default"
    automatic_thumbnails: bool = DEFAULT_AUTOMATIC_THUMBNAILS
    overrides: dict[str, IconCategory | None] = field(default_factory=dict)
    custom_icons: dict[str, str] = field(default_factory=dict)
    _revision: _Revision | None = field(default=None, compare=False, repr=False)


@dataclass(frozen=True)
class _Config:
    raw: bytes | None
    settings: FileIconSettings | None

    @property
    def invalid(self) -> bool:
        return self.raw is not None and self.settings is None

    @property
    def digest(self) -> bytes | None:
        return None if self.raw is None else sha256(self.raw).digest()


def _normalize_keys[T](values: Mapping[str, T]) -> dict[str, T]:
    result: dict[str, T] = {}
    for key, value in values.items():
        if not isinstance(key, str):
            raise ValueError("Icon rules require text suffixes.")
        suffix = normalize_suffix(key)
        if suffix in result:
            raise ValueError(f"Duplicate file suffix: {suffix}")
        result[suffix] = value
    return result


def _parse(raw: bytes) -> FileIconSettings:
    data = json.loads(raw)
    if (
        not isinstance(data, dict)
        or type(data.get("version")) is not int
        or data["version"] != _SCHEMA_VERSION
    ):
        raise ValueError("Unsupported file icon configuration version.")
    style = data.get("style", "default")
    automatic = data.get("automatic_thumbnails", DEFAULT_AUTOMATIC_THUMBNAILS)
    overrides = data.get("overrides", {})
    icons = data.get("custom_icons", {})
    if not isinstance(style, str) or not style or not isinstance(automatic, bool):
        raise ValueError("Invalid file icon options.")
    if not isinstance(overrides, dict) or not isinstance(icons, dict):
        raise ValueError("Invalid file icon mapping.")
    if any(not isinstance(name, str) or not _ICON_ID.fullmatch(name) for name in icons.values()):
        raise ValueError("Invalid custom icon resource.")
    return FileIconSettings(
        style=style,
        automatic_thumbnails=automatic,
        overrides=_normalize_keys(
            {
                suffix: None if category is None else IconCategory(category)
                for suffix, category in overrides.items()
            }
        ),
        custom_icons=_normalize_keys(icons),
    )


def _encode(settings: FileIconSettings) -> bytes:
    return (
        json.dumps(
            {
                "version": _SCHEMA_VERSION,
                "defaults_version": DEFAULT_CLASSIFICATION_VERSION,
                "style": settings.style,
                "automatic_thumbnails": settings.automatic_thumbnails,
                "overrides": settings.overrides,
                "custom_icons": settings.custom_icons,
            },
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        )
        + "\n"
    ).encode("utf-8")


def _read(path: Path) -> _Config:
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return _Config(None, None)

    try:
        return _Config(raw, _parse(raw))
    except TypeError, ValueError, RecursionError:
        return _Config(raw, None)


def _atomic_write(path: Path, data: bytes) -> None:
    staged: Path | None = None
    try:
        with NamedTemporaryFile(dir=path.parent, suffix=".tmp", delete=False) as stream:
            staged = Path(stream.name)
            stream.write(data)
            stream.flush()
            fsync(stream.fileno())
        staged.replace(path)
    finally:
        if staged is not None:
            with suppress(OSError):
                staged.unlink(missing_ok=True)


def decode_file_icon(payload: bytes) -> Image.Image:
    if len(payload) > MAX_FILE_ICON_BYTES:
        raise ValueError("The icon file is too large.")
    _check_webp_dimensions(payload, max_edge=COVER_SIZE)
    try:
        with Image.open(BytesIO(payload), formats=["WEBP"]) as image:
            if max(image.size) > COVER_SIZE or getattr(image, "is_animated", False):
                raise ValueError("Expected a static WebP icon up to 512 × 512 pixels.")
            return image.convert("RGBA")
    except (OSError, SyntaxError, Image.DecompressionBombError) as error:
        raise ValueError("Could not decode the custom icon.") from error


def _revision(primary: _Config, backup: _Config) -> _Revision:
    # A failed replace may leave a refreshed backup, which does not invalidate a good primary.
    return primary.digest, backup.digest if primary.settings is None else None


def _warning(primary: _Config, backup: _Config) -> str | None:
    if primary.settings is None and backup.settings is not None:
        return "file_icons.config_recovered"
    if primary.invalid or backup.invalid:
        return "file_icons.config_invalid"
    return None


def _references(config: _Config) -> set[str]:
    return set(config.settings.custom_icons.values()) if config.settings is not None else set()


class FileIconStore:
    """Store one profile's icon configuration alongside the global settings."""

    def __init__(self, settings_path: Path) -> None:
        parent = settings_path.parent
        default_name = settings_path.name.casefold() == "settings.toml"
        prefix = "" if default_name else f"{settings_path.name}."
        self.config_path = parent / f"{prefix}file-icons.json"
        self.backup_path = parent / f"{prefix}file-icons.backup.json"
        self.resource_dir = parent / f"{prefix}file-icon-images"
        self.warning: str | None = None
        self.has_saved_profile = False

    def load(self) -> FileIconSettings:
        """Load the current snapshot, with a diagnostically safe recovery fallback."""
        errors = False

        def read(path: Path) -> _Config:
            nonlocal errors
            try:
                return _read(path)
            except OSError:
                errors = True
                logger.warning("Could not read file icon configuration.", path=path)
                return _Config(None, None)

        primary = read(self.config_path)
        backup = read(self.backup_path)
        self.warning = "file_icons.config_unreadable" if errors else _warning(primary, backup)
        self.has_saved_profile = primary.settings is not None or backup.settings is not None
        settings = primary.settings or backup.settings or FileIconSettings()
        return replace(settings, _revision=None if errors else _revision(primary, backup))

    def resolve_icon(self, resource_id: str) -> Path | None:
        """Return a managed existing regular icon path without following redirections."""
        if not _ICON_ID.fullmatch(resource_id):
            return None
        path = self.resource_dir / resource_id
        try:
            if (
                self.resource_dir.is_symlink()
                or self.resource_dir.is_junction()
                or path.is_symlink()
                or not path.is_file()
            ):
                return None
        except OSError:
            return None
        return path

    def save(
        self,
        draft: FileIconSettings,
        pending: Mapping[str, bytes],
        *,
        recover: bool = False,
    ) -> FileIconSettings:
        """Publish new images before configuration and preserve backup references."""
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        lock = QLockFile(str(self.config_path.with_suffix(".lock")))
        lock.setStaleLockTime(0)
        if not lock.tryLock(0):
            raise OSError("Another process is saving file icon settings.")
        try:
            return self._save_locked(draft, _normalize_keys(pending), recover=recover)
        finally:
            lock.unlock()

    def restore_preferences(
        self, previous: FileIconSettings, written: FileIconSettings
    ) -> FileIconSettings:
        """Restore settings after the first-run profile save fails, with a revision check."""
        if previous._revision not in (None, (None, None)):
            return self.save(replace(previous, _revision=written._revision), {})
        lock = QLockFile(str(self.config_path.with_suffix(".lock")))
        lock.setStaleLockTime(0)
        if not lock.tryLock(0):
            raise OSError("Another process is saving file icon settings.")
        try:
            current = _read(self.config_path)
            backup = _read(self.backup_path)
            if backup.raw is not None or _revision(current, backup) != written._revision:
                raise OSError("File icon settings changed on disk during setup.")
            self.config_path.unlink()
            self.has_saved_profile = False
        finally:
            lock.unlock()
        return previous

    def _save_locked(
        self, draft: FileIconSettings, pending: Mapping[str, bytes], *, recover: bool
    ) -> FileIconSettings:
        primary = _read(self.config_path)
        backup = _read(self.backup_path)
        revision = _revision(primary, backup)
        if draft._revision != revision and not (
            draft._revision is None and revision == (None, None)
        ):
            raise OSError("File icon settings changed on disk. Reopen the settings and retry.")
        if _warning(primary, backup) and not recover:
            raise OSError("File icon settings require explicit recovery before saving.")

        new_ids = {suffix: f"icon-{uuid4().hex}.webp" for suffix in pending}
        settings = _parse(_encode(replace(draft, custom_icons=draft.custom_icons | new_ids)))
        encoded = _encode(settings)

        for payload in pending.values():
            decode_file_icon(payload)
        staged_ids: set[str] = set()
        try:
            if pending:
                self.resource_dir.mkdir(exist_ok=True)
                if self.resource_dir.is_symlink() or self.resource_dir.is_junction():
                    raise OSError("Custom icon directory must be managed directly.")
            for suffix, payload in pending.items():
                resource_id = new_ids[suffix]
                _atomic_write(self.resource_dir / resource_id, payload)
                staged_ids.add(resource_id)
                written = self.resolve_icon(resource_id)
                if written is None or written.read_bytes() != payload:
                    raise OSError("Could not verify the new custom icon.")

            if recover:
                for name, config in (("file-icons", primary), ("file-icons.backup", backup)):
                    if config.invalid and config.raw is not None:
                        preserved = self.config_path.with_name(f"{name}.corrupt-{uuid4().hex}.json")
                        _atomic_write(preserved, config.raw)

            if primary.settings is not None and primary.raw is not None:
                _atomic_write(self.backup_path, primary.raw)
            _atomic_write(self.config_path, encoded)
        except OSError, ValueError:
            self._remove_resources(staged_ids)
            raise

        if not primary.invalid and not backup.invalid:
            old_ids = _references(primary) | _references(backup)
            pinned_ids = set(settings.custom_icons.values()) | (
                _references(primary) if primary.settings is not None else _references(backup)
            )
            self._remove_resources(old_ids - pinned_ids)
        self.warning = None
        if primary.settings is None and backup.invalid:
            # The new primary is committed. Replace the unusable backup with these same
            # known good settings without treating backup repair as a failed primary commit.
            try:
                _atomic_write(self.backup_path, encoded)
            except OSError:
                self.warning = "file_icons.config_invalid"
                logger.warning("Could not repair file icon backup.", path=self.backup_path)
        return replace(settings, _revision=(sha256(encoded).digest(), None))

    def _remove_resources(self, ids: set[str]) -> None:
        for resource_id in ids:
            path = self.resolve_icon(resource_id)
            if path is not None:
                try:
                    path.unlink()
                except OSError:
                    logger.warning("Could not clean up custom icon.", path=path)
