# SPDX-FileCopyrightText: (c) TagStudio Contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Portable library rules and the persistent controls that use them."""

import json
import os
import re
import sys
from dataclasses import asdict, dataclass, replace
from functools import lru_cache
from pathlib import Path, PurePosixPath
from tempfile import NamedTemporaryFile
from typing import Literal

from wcmatch import glob

from tagstudio.core.constants import IGNORE_NAME
from tagstudio.core.library.paths import internal_path_checker, management_path

type ListMode = Literal["off", "black", "white"]
type StatusFilter = Literal["all", "hide", "only"]
MANAGEMENT_FILENAME = "management.json"
_OLD_BLACK_SUFFIXES = ("aae", "json", "xmp")
DEFAULT_BLACK_SUFFIXES = (
    *_OLD_BLACK_SUFFIXES,
    "tmp",
    "temp",
    "crdownload",
    "part",
    "partial",
    "download",
    "opdownload",
)
_BLACKLIST_VERSION = 2
_TEMPORARY_HEADER = "# Temporary files and incomplete downloads"
_SUFFIX = re.compile(r"[^.\s/\\:*?\[\]{}]+(?:\.[^.\s/\\:*?\[\]{}]+)*")


def normalize_suffix(text: str) -> str:
    suffix = text.strip().removeprefix(".").casefold()
    if not _SUFFIX.fullmatch(suffix):
        raise ValueError("Invalid file suffix")
    return suffix


def normalize_folder(root: Path, text: str, *, management_dir: Path | None = None) -> str:
    if not text.strip():
        raise ValueError("Empty folder")
    root = root.resolve(strict=True)
    folder = (root / text.strip()).resolve(strict=True)
    relative = folder.relative_to(root)
    if not folder.is_dir() or internal_path_checker(root, management_dir)(relative):
        raise ValueError("Expected a subfolder inside the library")
    return relative.as_posix()


@lru_cache(maxsize=64)
def _suffix_endings(suffixes: tuple[str, ...]) -> tuple[str, ...]:
    return tuple("." + suffix for suffix in suffixes)


@lru_cache(maxsize=256)
def _folder_parts(folder: str) -> tuple[str, ...]:
    return PurePosixPath(folder.replace("\\", "/").casefold()).parts


def _inside_rule_folder(path: PurePosixPath, folders: tuple[str, ...]) -> bool:
    parent = tuple(part.casefold() for part in path.parts[:-1])
    return any(
        parent[: len(parts)] == parts for folder in folders if (parts := _folder_parts(folder))
    )


@dataclass(frozen=True)
class FileRules:
    mode: ListMode = "black"
    black_suffixes: tuple[str, ...] = ()
    black_folders: tuple[str, ...] = ()
    white_suffixes: tuple[str, ...] = ()
    legacy_patterns: tuple[str, ...] = ()
    legacy_suffixes: tuple[str, ...] = ()
    white_folders: tuple[str, ...] = ()

    @property
    def empty_enabled(self) -> bool:
        if self.mode == "white":
            return not (self.white_suffixes or self.white_folders)
        return self.mode == "black" and not (
            self.black_suffixes or self.black_folders or self.legacy_patterns
        )

    def excludes(self, path: str) -> bool:
        if self.mode == "off":
            return False
        # Avoid building a Path per SQL row for the common suffix-only preset.
        path = path.replace("\\", "/").rstrip("/")
        parent, _, basename = path.rpartition("/")
        name = basename.casefold()
        if self.mode == "white":
            suffix_allowed = not self.white_suffixes or name.endswith(
                _suffix_endings(self.white_suffixes)
            )
            folder_allowed = not self.white_folders or _inside_rule_folder(
                PurePosixPath(path), self.white_folders
            )
            return not (suffix_allowed and folder_allowed)
        if name.endswith(_suffix_endings(self.black_suffixes)):
            return True
        if parent and self.legacy_suffixes:
            endings = _suffix_endings(self.legacy_suffixes)
            if any(folder.casefold().endswith(endings) for folder in parent.split("/")):
                return True
        if not self.black_folders and not self.legacy_patterns:
            return False
        relative = PurePosixPath(path)
        return _inside_rule_folder(relative, self.black_folders) or _legacy_excludes(
            self.legacy_patterns, relative
        )

    def token(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False)


def restore_default_blacklist(rules: FileRules) -> FileRules:
    """Reset only the blacklist. Keep the active mode and the user's whitelist."""
    return replace(
        rules,
        black_suffixes=DEFAULT_BLACK_SUFFIXES,
        black_folders=(),
        legacy_patterns=(),
        legacy_suffixes=_OLD_BLACK_SUFFIXES,
    )


@lru_cache(maxsize=1)
def _original_template() -> str:
    template = Path(__file__).parents[2] / "resources/templates/ts_ignore_template.txt"
    return template.read_text(encoding="utf-8").partition(_TEMPORARY_HEADER)[0].strip()


def _saved_rules(data: dict) -> FileRules:
    rules = _as_rules(data["rules"])
    # Only the untouched legacy preset was imported with this exact directory behavior.
    # Once saved by this version even deleting all new suffixes is an explicit choice.
    if (
        "blacklist_version" not in data
        and rules.black_suffixes == _OLD_BLACK_SUFFIXES
        and rules.legacy_suffixes == _OLD_BLACK_SUFFIXES
        and not rules.black_folders
        and not rules.legacy_patterns
    ):
        return restore_default_blacklist(rules)
    return rules


@dataclass(frozen=True)
class ManagementFilters:
    archive: StatusFilter = "all"
    favorite: StatusFilter = "all"
    new_only: bool = False
    batch_id: str | None = None
    disconnected_only: bool = False
    scope_entry_ids: tuple[int, ...] | None = None

    def change(self, field: Literal["archive", "favorite"], value: StatusFilter):
        other = "favorite" if field == "archive" else "archive"
        if value == "only" or (value != "all" and getattr(self, other) == "only"):
            return replace(self, **{field: value, other: "all"})
        return replace(self, **{field: value})


def _as_rules(data: dict) -> FileRules:
    mode = data.get("mode", "black")
    if mode not in ("off", "black", "white"):
        raise ValueError("Unknown file rules mode")
    groups = {}
    for key in (
        "black_suffixes",
        "black_folders",
        "white_suffixes",
        "white_folders",
        "legacy_patterns",
        "legacy_suffixes",
    ):
        values = data.get(key, ())
        if not isinstance(values, (list, tuple)) or any(not isinstance(x, str) for x in values):
            raise ValueError(f"Invalid file rules: {key}")
        if key.endswith("_suffixes"):
            groups[key] = tuple(dict.fromkeys(normalize_suffix(value) for value in values))
        else:
            groups[key] = tuple(values)
    return FileRules(mode=mode, **groups)


@lru_cache(maxsize=32)
def _decode_rules(token: str) -> FileRules:
    return _as_rules(json.loads(token))


def sql_excluded(path: str, rules_token: str) -> bool:
    rules = _decode_rules(rules_token)
    if rules.black_folders or rules.white_folders or rules.legacy_patterns:
        return _cached_exclusion(path, rules)
    return rules.excludes(path)


@lru_cache(maxsize=32768)
def _cached_exclusion(path: str, rules: FileRules) -> bool:
    # Share the parsed preset rather than retaining a fresh copy of the entire
    # JSON parameter that SQLite hands to each row callback.
    return rules.excludes(path)


@lru_cache(maxsize=32)
def _legacy_rules(patterns: tuple[str, ...]):
    case = glob.IGNORECASE if sys.platform == "win32" else glob.CASE
    rules = []
    for rule in patterns:
        negated = rule.startswith("!")
        raw = (rule[1:] if negated else rule).rstrip("/")
        if raw.lstrip("/"):
            compiled = glob.compile(
                raw.lstrip("/"), flags=case | glob.GLOBSTAR | glob.DOTGLOB | glob.FORCEUNIX
            )
            rules.append((compiled, negated, rule.endswith("/"), "/" in raw))
    return rules


def _legacy_excludes(patterns: tuple[str, ...], path: PurePosixPath) -> bool:
    if not patterns:
        return False

    def matches(candidate: PurePosixPath, *, directory: bool) -> bool:
        excluded = False
        for glob_rule, negated, directory_only, anchored in _legacy_rules(patterns):
            if (directory or not directory_only) and glob_rule.match(
                candidate.as_posix() if anchored else candidate.name
            ):
                excluded = not negated
        return excluded

    return matches(path, directory=False) or any(
        parent.parts and matches(parent, directory=True) for parent in path.parents
    )


def load_management(
    root: Path, *, management_dir: Path | None = None
) -> tuple[FileRules, ManagementFilters]:
    directory = management_path(root, management_dir)
    config = directory / MANAGEMENT_FILENAME
    if directory.resolve() != directory or config.resolve() != config:
        raise ValueError("Unexpected library metadata location")
    if config.is_file():
        data = json.loads(config.read_text(encoding="utf-8"))
        values = data.get("filters", {})
        filters = ManagementFilters()
        for field in ("archive", "favorite"):
            value = values.get(field, "all")
            if value in ("all", "hide", "only"):
                filters = filters.change(field, value)
        batch = values.get("batch_id")
        only = values.get("new_only") is True
        if not only or not isinstance(batch, str) or not re.fullmatch("[0-9a-f]{32}", batch):
            batch = None
        return _saved_rules(data), replace(filters, new_only=only, batch_id=batch)

    ignore = directory / IGNORE_NAME
    if not ignore.is_file() or ignore.resolve() != ignore:
        return FileRules(), ManagementFilters()
    text = ignore.read_text(encoding="utf-8-sig")
    if text.strip() == _original_template():
        return restore_default_blacklist(FileRules()), ManagementFilters()
    patterns = tuple(
        line for raw in text.splitlines() if (line := raw.strip()) and not line.startswith("#")
    )
    # Keep the ordered rule set intact if it contains exceptions or complex glob patterns.
    if not all(line.startswith("*.") and _SUFFIX.fullmatch(line[2:]) for line in patterns):
        return FileRules(legacy_patterns=patterns), ManagementFilters()
    suffixes = tuple(dict.fromkeys(normalize_suffix(rule[2:]) for rule in patterns))
    # A folder named archive.part should not hide completed files within it.
    legacy = suffixes
    if _TEMPORARY_HEADER in text.splitlines():
        legacy = tuple(suffix for suffix in suffixes if suffix in _OLD_BLACK_SUFFIXES)
    return FileRules(black_suffixes=suffixes, legacy_suffixes=legacy), ManagementFilters()


def save_management(
    root: Path, rules: FileRules, filters: ManagementFilters, *, management_dir: Path | None = None
) -> None:
    directory = management_path(root, management_dir)
    if directory.resolve() != directory:
        raise ValueError("Unexpected library metadata location")
    path = directory / MANAGEMENT_FILENAME
    temporary = None
    try:
        with NamedTemporaryFile(dir=directory, mode="w", encoding="utf-8", delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(
                {
                    "blacklist_version": _BLACKLIST_VERSION,
                    "rules": asdict(rules),
                    "filters": asdict(filters),
                },
                stream,
                ensure_ascii=False,
            )
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
