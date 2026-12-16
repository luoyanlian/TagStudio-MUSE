# SPDX-FileCopyrightText: (c) TagStudio Contributors
# SPDX-License-Identifier: GPL-3.0-only

from collections.abc import Iterator
from dataclasses import dataclass, field

from sqlalchemy.engine import Engine

from tagstudio.core.library.alchemy import disconnected
from tagstudio.core.library.alchemy.library import Library
from tagstudio.core.library.alchemy.models import Entry


@dataclass
class UnlinkedRegistry:
    """Expose the shared persisted records to the existing repair tool."""

    lib: Library
    files_fixed_count: int = 0
    unlinked_entries: list[Entry] = field(default_factory=list)
    _displayed: list[disconnected.MissingRecord] = field(default_factory=list, init=False)
    _scanned_engine: Engine | None = field(default=None, init=False)

    @property
    def unlinked_entries_count(self) -> int:
        return len(self.unlinked_entries)

    def reset(self) -> None:
        self.unlinked_entries.clear()
        self._displayed.clear()
        self._scanned_engine = None

    def refresh_unlinked_files(self) -> Iterator[int]:
        self.reset()
        engine = self.lib.engine
        if engine is None:
            return
        yield 0
        scanned = disconnected.reconcile(self.lib)
        if self.lib.engine is not engine:
            return
        self._scanned_engine = engine
        self._displayed = disconnected.records(self.lib, entry_ids=scanned.missing_ids)
        self.unlinked_entries = self.lib.get_entries(
            [record.entry_id for record in self._displayed], skip_missing=True
        )
        yield self.lib.entries_count

    def fix_unlinked_entries(self) -> Iterator[int]:
        self.files_fixed_count = 0
        if self._scanned_engine is None or self._scanned_engine is not self.lib.engine:
            return
        yield 0
        count = len(self._displayed)
        result = disconnected.repair(self.lib, self._displayed)
        self.files_fixed_count = len(result.restored_ids)
        self._forget(set(result.restored_ids))
        yield count

    def remove_unlinked_entries(self) -> None:
        if self._scanned_engine is None or self._scanned_engine is not self.lib.engine:
            return
        result = disconnected.clear(self.lib, self._displayed)
        self._forget(set(result.restored_ids) | set(result.removed_ids))

    def _forget(self, resolved: set[int]) -> None:
        self._displayed = [record for record in self._displayed if record.entry_id not in resolved]
        self.unlinked_entries = [
            entry for entry in self.unlinked_entries if entry.id not in resolved
        ]
