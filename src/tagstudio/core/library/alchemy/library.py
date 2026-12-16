# SPDX-FileCopyrightText: (c) TagStudio Contributors
# SPDX-License-Identifier: GPL-3.0-only


import json
import os
import re
import shutil
import sqlite3
import stat
import sys
import time
import unicodedata
from collections.abc import Iterable, Iterator, Sequence
from contextlib import closing, suppress
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from datetime import UTC, datetime
from itertools import batched
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING
from uuid import uuid4

import structlog
from humanfriendly import format_timespan  # pyright: ignore[reportUnknownVariableType]
from sqlalchemy import (
    URL,
    ColumnExpressionArgument,
    Engine,
    NullPool,
    ScalarResult,
    Update,
    and_,
    asc,
    case,
    create_engine,
    delete,
    desc,
    event,
    exists,
    func,
    inspect,
    or_,
    select,
    text,
    update,
)
from sqlalchemy.dialects import sqlite
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import (
    InstanceState,
    Session,
    contains_eager,
    joinedload,
    make_transient,
    noload,
    selectinload,
)
from sqlalchemy.orm.attributes import flag_modified

from tagstudio.core.constants import (
    BACKUP_FOLDER_NAME,
    IGNORE_NAME,
    LEGACY_TAG_FIELD_IDS,
    RESERVED_NAMESPACE_PREFIX,
    RESERVED_TAG_END,
    RESERVED_TAG_START,
    SYSTEM_TAG_IDS,
    TAG_ARCHIVED,
    TAG_FAVORITE,
    TAG_META,
)
from tagstudio.core.library.alchemy import collections_new, default_color_groups, disconnected
from tagstudio.core.library.alchemy.constants import (
    DB_VERSION,
    DB_VERSION_CURRENT_KEY,
    DB_VERSION_INITIAL_KEY,
    JSON_FILENAME,
    SQL_FILENAME,
    TAG_CHILDREN_QUERY,
    default_field_templates,
)
from tagstudio.core.library.alchemy.db import Base as ModelBase
from tagstudio.core.library.alchemy.enums import MAX_SQL_VARIABLES, BrowsingState, SortingModeEnum
from tagstudio.core.library.alchemy.fields import (
    LEGACY_FIELD_MAP,
    BaseField,
    BaseFieldTemplate,
    DatetimeField,
    DatetimeFieldTemplate,
    TextField,
    TextFieldTemplate,
)
from tagstudio.core.library.alchemy.joins import CategoryExclusion, TagEntry, TagParent
from tagstudio.core.library.alchemy.migrations import DBMigrations, MigrationError
from tagstudio.core.library.alchemy.models import (
    Entry,
    Namespace,
    Tag,
    TagAlias,
    TagColorGroup,
    Version,
)
from tagstudio.core.library.alchemy.utils import sqlite_file_uri
from tagstudio.core.library.alchemy.visitors import SQLBoolExpressionBuilder
from tagstudio.core.library.custom_covers import resolve_custom_cover, write_custom_cover
from tagstudio.core.library.ignore import Ignore, is_globally_ignored, migrate_ext_list
from tagstudio.core.library.json.library import Library as JsonLibrary
from tagstudio.core.library.management import (
    MANAGEMENT_FILENAME,
    FileRules,
    ManagementFilters,
    sql_excluded,
)
from tagstudio.core.library.paths import directory_identity, internal_path_checker, management_path
from tagstudio.core.query_lang.exact import exact_tag_names, filename_search_rank
from tagstudio.core.utils.types import unwrap

if TYPE_CHECKING:
    from sqlalchemy import Select, Subquery


logger = structlog.get_logger(__name__)


class ReservedNamespaceError(Exception):
    """Raise during an unauthorized attempt to create or modify a reserved namespace value.

    Reserved namespace prefix: "tagstudio".
    """

    pass


def slugify(input_string: str, allow_reserved: bool = False) -> str:
    # Convert to lowercase and normalize unicode characters
    slug = unicodedata.normalize("NFKD", input_string.lower())

    # Remove non-word characters (except hyphens and spaces)
    slug = re.sub(r"[^\w\s-]", "", slug).strip()

    # Replace spaces with hyphens
    slug = re.sub(r"[-\s]+", "-", slug)

    if not allow_reserved and slug.startswith(RESERVED_NAMESPACE_PREFIX):
        raise ReservedNamespaceError

    return slug


def get_default_tags() -> tuple[Tag, ...]:
    """Return the built-in tags for a new TagStudio library."""
    meta_tag = Tag(
        id=TAG_META,
        name="Meta Tags",
        aliases={TagAlias(name="Meta"), TagAlias(name="Meta Tag")},
        is_category=True,
    )
    archive_tag = Tag(
        id=TAG_ARCHIVED,
        name="Archived",
        aliases={TagAlias(name="Archive")},
        parent_tags={meta_tag},
        is_hidden=True,
        color_slug="red",
        color_namespace="tagstudio-standard",
    )
    favorite_tag = Tag(
        id=TAG_FAVORITE,
        name="Favorite",
        aliases={
            TagAlias(name="Favorited"),
            TagAlias(name="Favorites"),
        },
        parent_tags={meta_tag},
        color_slug="yellow",
        color_namespace="tagstudio-standard",
    )

    return archive_tag, favorite_tag, meta_tag


# The difference in the number of default JSON tags vs default tags in the current version.
DEFAULT_TAG_DIFF: int = len(get_default_tags()) - len([TAG_ARCHIVED, TAG_FAVORITE])


@dataclass(frozen=True)
class SearchResult:
    """Wrapper for search results.

    Attributes:
        total_count(int): total number of items for given query, might be different than len(items).
        ids(list[int]): for current page (size matches filter.page_size).
    """

    total_count: int
    ids: list[int]
    groups: dict[int, int] = dataclass_field(default_factory=dict)
    matched_tags: dict[int, tuple[str, ...]] = dataclass_field(default_factory=dict)

    def __bool__(self) -> bool:
        """Boolean evaluation for the wrapper.

        :return: True if there are ids in the result.
        """
        return self.total_count > 0

    def __len__(self) -> int:
        """Return the total number of ids in the result."""
        return len(self.ids)

    def __getitem__(self, index: int) -> int:
        """Allow to access ids via index directly on the wrapper."""
        return self.ids[index]


@dataclass
class OpenLibraryResult:
    """The result of an attempt to open a TagStudio library."""

    success: bool
    library_path: Path | None = None
    error_title: str | None = None
    error_description: str | None = None
    needs_json_migration: bool = False


class Library:
    """Class for the Library object, and all CRUD operations made upon it."""

    library_dir: Path | None = None
    management_rules: FileRules | None = None
    engine: Engine | None = None

    def __init__(self) -> None:
        self._management_dir: Path | None = None
        self.resource_root_identity: tuple[int, int] | None = None
        self.dupe_entries_count: int = -1  # NOTE: For internal management.
        self.dupe_files_count: int = -1
        self.ignored_entries_count: int = -1
        self.unlinked_entries_count: int = -1

    @property
    def management_dir(self) -> Path | None:
        if self.library_dir is None:
            return self._management_dir
        return management_path(self.library_dir, self._management_dir)

    @management_dir.setter
    def management_dir(self, value: Path | None) -> None:
        self._management_dir = value

    def resolve_custom_cover(self, filename: str | None) -> Path | None:
        return resolve_custom_cover(self.library_dir, filename, management_dir=self.management_dir)

    def close(self) -> None:
        engine = self.engine
        self.engine = None
        self.library_dir = None
        self._management_dir = None
        self.resource_root_identity = None
        self.management_rules = None
        self.folder = None

        self.dupe_entries_count = -1
        self.dupe_files_count = -1
        self.ignored_entries_count = -1
        self.unlinked_entries_count = -1

        if engine is not None:
            engine.dispose()

    def migrate_json_to_sqlite(self, json_lib: JsonLibrary):
        """Migrate JSON library data to the SQLite database."""
        logger.info("Starting Library Conversion...")
        start_time = time.time()

        # Tags
        for tag in json_lib.tags:
            color_namespace, color_slug = default_color_groups.json_to_sql_color(tag.color)
            disambiguation_id: int | None = None
            if tag.subtag_ids and tag.subtag_ids[0] != tag.id:
                disambiguation_id = tag.subtag_ids[0]
            self.add_tag(
                Tag(
                    id=tag.id,
                    name=tag.name,
                    shorthand=tag.shorthand,
                    color_namespace=color_namespace,
                    color_slug=color_slug,
                    disambiguation_id=disambiguation_id,
                )
            )
            # Apply user edits to built-in JSON tags.
            if tag.id in range(RESERVED_TAG_START, RESERVED_TAG_END + 1):
                updated_tag = self.get_tag(tag.id)
                if not updated_tag:
                    continue
                updated_tag.name = tag.name
                updated_tag.shorthand = tag.shorthand
                updated_tag.color_namespace = color_namespace
                updated_tag.color_slug = color_slug
                self.update_tag(updated_tag)  # NOTE: This just calls add_tag?

        # Tag Aliases
        for tag in json_lib.tags:
            for alias in tag.aliases:
                if not alias:
                    break
                # Only add new (user-created) aliases to the default tags.
                # This prevents pre-existing built-in aliases from being added as duplicates.
                if tag.id in range(RESERVED_TAG_START, RESERVED_TAG_END + 1):
                    for dt in get_default_tags():
                        if dt.id == tag.id and alias not in dt.alias_strings:
                            self.add_alias(name=alias, tag_id=tag.id)
                else:
                    self.add_alias(name=alias, tag_id=tag.id)

        # Parent Tags (Previously known as "Subtags" in JSON)
        for tag in json_lib.tags:
            for parent_id in tag.subtag_ids:
                self.add_parent_tag(parent_id=parent_id, child_id=tag.id)

        # Entries
        self.add_entries(
            [
                Entry(
                    path=entry.path / entry.filename,
                    fields=[],
                    id=entry.id + 1,  # NOTE: JSON IDs start at 0 instead of 1
                    date_added=datetime.now(),
                )
                for entry in json_lib.entries
            ]
        )

        for entry in json_lib.entries:
            for field in entry.fields:  # pyright: ignore[reportUnknownVariableType]
                for legacy_field_id, value in field.items():  # pyright: ignore[reportUnknownVariableType]
                    # Old tag fields get added as tags
                    if legacy_field_id in LEGACY_TAG_FIELD_IDS:
                        self.add_tags_to_entries(entry_ids=entry.id + 1, tag_ids=value)
                    else:
                        try:
                            # NOTE: JSON IDs start at 0 instead of 1
                            field_info = LEGACY_FIELD_MAP[legacy_field_id]
                            if field_info["type"] == TextField:
                                text_field = TextField(
                                    name=str(field_info["name"]),
                                    value=value,
                                    is_multiline=bool(field_info["is_multiline"]),
                                )
                                self.add_field_to_entries(
                                    entry_ids=(entry.id + 1), field=text_field
                                )
                            elif field_info["type"] == DatetimeField:
                                datetime_field = DatetimeField(
                                    name=str(field_info["name"]), value=value
                                )
                                self.add_field_to_entries(
                                    entry_ids=(entry.id + 1), field=datetime_field
                                )
                        except Exception as e:
                            logger.error(
                                "[Library][JSON Migration] Error reading field",
                                error=e,
                                entry_id=entry.id + 1,
                                legacy_field_id=legacy_field_id,
                                value=value,
                            )

        # extension include/exclude list
        (unwrap(self.management_dir) / IGNORE_NAME).write_text(
            migrate_ext_list([x.strip(".") for x in json_lib.ext_list], json_lib.is_exclude_list)
        )

        end_time = time.time()
        logger.info(f"Library Converted! ({format_timespan(end_time - start_time)})")

    def is_ignored_entry(self, filepath: Path) -> bool:
        if self.library_dir is None or not filepath.is_relative_to(self.library_dir):
            return False
        relative = filepath.relative_to(self.library_dir)
        if self.management_rules is not None:
            return self.management_rules.excludes(relative.as_posix())
        return bool(Ignore.compiled_patterns and Ignore.compiled_patterns.match(relative))

    def tag_display_name(self, tag: Tag | None) -> str:
        if not tag:
            return "<NO TAG>"

        if tag.disambiguation_id:
            with Session(self.engine) as session:
                disam_tag = session.scalar(select(Tag).where(Tag.id == tag.disambiguation_id))
                if not disam_tag:
                    return "<NO DISAM TAG>"
                disam_name = disam_tag.shorthand
                if not disam_name:
                    disam_name = disam_tag.name
                return f"{tag.name} ({disam_name})"
        else:
            return tag.name

    def open_library(
        self,
        library_dir: Path,
        in_memory: bool = False,
        *,
        allow_creation: bool = True,
        management_dir: Path | None = None,
    ) -> OpenLibraryResult:
        """Wrapper for open_sqlite_library and create_sqlite_library.

        Handles in-memory storage and checks whether a JSON-migration is necessary.
        """
        assert isinstance(library_dir, Path)

        if not in_memory and not library_dir.is_dir():
            raise FileNotFoundError(library_dir)
        directory = management_path(library_dir, management_dir)
        sql_path = directory / SQL_FILENAME
        json_path = directory / JSON_FILENAME
        if not in_memory and (directory.resolve() != directory or sql_path.resolve() != sql_path):
            raise ValueError("Unexpected library metadata location")

        is_new = not sql_path.is_file()
        if not in_memory:
            if allow_creation:
                self.verify_ts_folder(library_dir, management_dir=management_dir)
            if is_new and json_path.is_file():
                return OpenLibraryResult(
                    success=False,
                    library_path=library_dir,
                    error_description="[JSON] Legacy v9.4 library requires conversion to v9.5+",
                    needs_json_migration=True,
                )
            if is_new and not allow_creation:
                raise FileNotFoundError(library_dir)

        if is_new:
            return self.create_sqlite_library(library_dir, in_memory, management_dir=management_dir)

        return self.open_sqlite_library(library_dir, in_memory, management_dir=management_dir)

    @staticmethod
    def __get_engine(
        library_dir: Path,
        in_memory: bool,
        sql_filename: str,
        *,
        existing: bool = False,
        management_dir: Path | None = None,
    ):
        path = management_path(library_dir, management_dir) / sql_filename
        existing_file = existing and not in_memory
        database = ":memory:" if in_memory else str(path)
        if existing_file:
            database = sqlite_file_uri(path)
        connection_string = URL.create(
            drivername="sqlite",
            database=database,
            query={"mode": "rw", "uri": "true"} if existing_file else {},
        )
        # NOTE: File-based databases should use NullPool to create new DB connection in order to
        # keep connections on separate threads, which prevents the DB files from being locked
        # even after a connection has been closed.
        # SingletonThreadPool (the default for :memory:) should still be used for in-memory DBs.
        # More info can be found on the SQLAlchemy docs:
        # https://docs.sqlalchemy.org/en/20/changelog/migration_07.html
        # Under -> sqlite-the-sqlite-dialect-now-uses-nullpool-for-file-based-databases
        poolclass = None if in_memory else NullPool

        logger.info(
            "[Library] Creating SQLAlchemy Engine",
            connection_string=connection_string,
            poolclass=poolclass,
        )
        engine = create_engine(
            connection_string, poolclass=poolclass, connect_args={"autocommit": False}
        )
        is_internal = internal_path_checker(library_dir, management_dir)

        @event.listens_for(engine, "connect")
        def register_search_functions(connection: sqlite3.Connection, _record: object) -> None:
            connection.create_function(
                "tagstudio_internal_path", 1, is_internal, deterministic=True
            )
            connection.create_function(
                "tagstudio_global_ignore", 1, is_globally_ignored, deterministic=True
            )
            connection.create_function("tagstudio_casefold", 1, str.casefold, deterministic=True)
            connection.create_function(
                "tagstudio_file_excluded", 2, sql_excluded, deterministic=True
            )
            connection.create_function(
                "tagstudio_filename_rank", 3, filename_search_rank, deterministic=True
            )

        return engine

    def create_sqlite_library(
        self,
        library_dir: Path,
        in_memory: bool,
        sql_filename: str = SQL_FILENAME,
        *,
        management_dir: Path | None = None,
    ) -> OpenLibraryResult:
        identity = None if in_memory else directory_identity(library_dir)
        engine = self.__get_engine(
            library_dir, in_memory, sql_filename, management_dir=management_dir
        )
        try:
            self._initialize_sqlite_library(engine, management_path(library_dir, management_dir))
        except BaseException:
            engine.dispose()
            raise

        self.engine = engine
        self.library_dir = library_dir
        self.management_dir = management_dir
        self.resource_root_identity = identity
        return OpenLibraryResult(success=True, library_path=library_dir)

    @staticmethod
    def _initialize_sqlite_library(engine: Engine, directory: Path) -> None:
        logger.info(
            "[Library] Opening SQLite Library",
            management_dir=directory,
        )

        logger.info("[Library] Creating DB tables...")
        with engine.connect() as conn:
            ModelBase.metadata.create_all(conn)
            for sql in collections_new.SCHEMA:
                conn.exec_driver_sql(sql)
            conn.commit()

            # TODO - find a better way
            # is this the better way?
            # Could we perhaps update the row we are reading from here?
            result = conn.execute(text("SELECT SEQ FROM sqlite_sequence WHERE name='tags'"))
            autoincrement_val = result.scalar()
            if not autoincrement_val or autoincrement_val <= RESERVED_TAG_END:
                try:
                    conn.execute(
                        text(
                            "INSERT INTO tags "
                            "(id, name, color_namespace, color_slug, is_category, is_hidden) "
                            f"VALUES ({RESERVED_TAG_END}, 'temp', NULL, NULL, false, false)"
                        )
                    )
                    conn.execute(text(f"DELETE FROM tags WHERE id = {RESERVED_TAG_END}"))
                    conn.commit()
                except OperationalError as e:
                    logger.error("Could not initialize built-in tags", error=e)
                    conn.rollback()

        disconnected.ensure_schema(engine)

        with Session(engine) as session:
            # Add default tag color namespaces.
            namespaces = default_color_groups.namespaces()

            session.add_all(namespaces)
            session.flush()

            # Add default tag colors.
            tag_colors: list[TagColorGroup] = default_color_groups.standard()
            tag_colors += default_color_groups.pastels()
            tag_colors += default_color_groups.shades()
            tag_colors += default_color_groups.grayscale()
            tag_colors += default_color_groups.earth_tones()
            tag_colors += default_color_groups.neon()

            session.add_all(tag_colors)
            session.flush()

            # Add default tags.
            session.add_all(get_default_tags())
            session.flush()

            # Add default field templates
            session.add_all(default_field_templates())
            session.flush()

            # Ensure version rows are present
            session.add(Version(key="MUSE_INITIAL_SCAN", value=1))
            session.add(Version(key=DB_VERSION_INITIAL_KEY, value=DB_VERSION))
            session.add(Version(key=DB_VERSION_CURRENT_KEY, value=DB_VERSION))
            session.flush()

            # Generate default .ts_ignore file
            try:
                ts_ignore_template = (
                    Path(__file__).parents[3] / "resources/templates/ts_ignore_template.txt"
                )
                with (
                    ts_ignore_template.open("rb") as source,
                    (directory / IGNORE_NAME).open("xb") as destination,
                ):
                    shutil.copyfileobj(source, destination)
            except FileExistsError:
                pass
            except Exception as e:
                logger.error("[ERROR][Library] Could not generate '.ts_ignore' file!", error=e)

            session.execute(
                text("CREATE INDEX IF NOT EXISTS idx_tags_name_shorthand ON tags (name, shorthand)")
            )
            session.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS idx_tag_parents_child_id ON tag_parents (child_id)"
                )
            )
            session.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS idx_tag_entries_entry_id ON tag_entries (entry_id)"
                )
            )

            session.commit()

    def open_sqlite_library(
        self,
        library_dir: Path,
        in_memory: bool,
        sql_filename: str = SQL_FILENAME,
        *,
        management_dir: Path | None = None,
        allow_migration: bool = True,
    ) -> OpenLibraryResult:
        logger.info("[Library] Opening SQLite Library", library_dir=library_dir)
        identity = None if in_memory else directory_identity(library_dir)

        # migrate if necessary
        try:
            with DBMigrations(
                library_dir, sql_filename, management_dir=management_dir
            ) as migrations:
                if not allow_migration and migrations.loaded_db_version != DB_VERSION:
                    return OpenLibraryResult(success=False)
                # save backup if patches will be applied
                if migrations.required:
                    Library.save_library_backup_to_disk(
                        library_dir, sql_filename, management_dir=management_dir
                    )

                migrations.run()
        except MigrationError as e:
            return OpenLibraryResult(success=False, error_description=e.args[0])

        # open up-to-date library
        engine = self.__get_engine(
            library_dir, in_memory, sql_filename, existing=True, management_dir=management_dir
        )
        try:
            disconnected.ensure_schema(engine)
        except BaseException:
            engine.dispose()
            raise
        self.engine = engine
        self.library_dir = library_dir
        self.management_dir = management_dir
        self.resource_root_identity = identity
        return OpenLibraryResult(success=True, library_path=library_dir)

    @property
    def field_templates(self) -> Sequence[BaseFieldTemplate]:
        with Session(self.engine) as session:
            text_templates = list(session.scalars(select(TextFieldTemplate)))
            datetime_templates = list(session.scalars(select(DatetimeFieldTemplate)))
            return text_templates + datetime_templates

    def get_entry(self, entry_id: int) -> Entry | None:
        """Load entry without joins."""
        with Session(self.engine) as session:
            entry = session.scalar(select(Entry).where(Entry.id == entry_id))
            if not entry:
                return None
            session.expunge(entry)
            make_transient(entry)
            return entry

    def get_entry_full(
        self, entry_id: int, with_fields: bool = True, with_tags: bool = True
    ) -> Entry | None:
        """Load entry and join with all joins and all tags."""
        # NOTE: TODO: Currently this method makes multiple separate queries to the db and combines
        # those into a final Entry object (if using "with" args). This was done due to it being
        # much more efficient than the existing join query, however there likely exists a single
        # query that can accomplish the same task without exhibiting the same slowdown.
        with Session(self.engine) as session:
            tags: set[Tag] | None = None
            tag_stmt: Select[tuple[Tag]]
            entry_stmt = select(Entry).where(Entry.id == entry_id).limit(1)
            if with_fields:
                entry_stmt = (
                    entry_stmt.outerjoin(Entry.text_fields)
                    .outerjoin(Entry.datetime_fields)
                    .options(
                        selectinload(Entry.text_fields),
                        selectinload(Entry.datetime_fields),
                    )
                )
            # if with_tags:
            #     entry_stmt = entry_stmt.outerjoin(Entry.tags).options(selectinload(Entry.tags))
            if with_tags:
                tag_stmt = select(Tag).where(
                    and_(
                        TagEntry.tag_id == Tag.id,
                        TagEntry.entry_id == entry_id,
                    )
                )

            start_time = time.time()
            entry = session.scalar(entry_stmt)
            if with_tags:
                tags = set(session.scalars(tag_stmt))  # pyright: ignore[reportPossiblyUnboundVariable]
            end_time = time.time()
            logger.info(
                f"[Library] Time it took to get entry: "
                f"{format_timespan(end_time - start_time, max_units=5)}",
                with_fields=with_fields,
                with_tags=with_tags,
            )
            if not entry:
                return None
            session.expunge(entry)
            make_transient(entry)

            # Recombine the separately queried tags with the base entry object.
            if with_tags and tags:
                entry.tags = tags
            return entry

    def get_entries(self, entry_ids: Iterable[int], *, skip_missing: bool = False) -> list[Entry]:
        entry_ids = list(entry_ids)
        with Session(self.engine) as session:
            statement = select(Entry).where(Entry.id.in_(entry_ids))
            entries = dict((e.id, e) for e in session.scalars(statement))
            return [entries[id] for id in entry_ids if not skip_missing or id in entries]

    def get_entries_full(self, entry_ids: list[int] | set[int]) -> Iterator[Entry]:
        """Load entry and join with all joins and all tags."""
        with Session(self.engine) as session:
            statement = select(Entry).where(Entry.id.in_(set(entry_ids)))
            statement = (
                statement.outerjoin(Entry.text_fields)
                .outerjoin(Entry.datetime_fields)
                .outerjoin(Entry.tags)
            )
            statement = statement.options(
                selectinload(Entry.text_fields),
                selectinload(Entry.datetime_fields),
                selectinload(Entry.tags).options(
                    selectinload(Tag.aliases),
                    selectinload(Tag.parent_tags),
                ),
            )
            statement = statement.distinct()
            entries: ScalarResult[Entry] | list[Entry] = session.execute(statement).scalars()
            entries = entries.unique()

            entry_order_dict = {e_id: order for order, e_id in enumerate(entry_ids)}
            entries = sorted(entries, key=lambda e: entry_order_dict[e.id])

            for entry in entries:
                yield entry
                session.expunge(entry)

    def get_entry_full_by_path(self, path: Path) -> Entry | None:
        """Get the entry with the corresponding path."""
        with Session(self.engine) as session:
            stmt = select(Entry).where(Entry.path == path)
            stmt = (
                stmt.outerjoin(Entry.text_fields)
                .outerjoin(Entry.datetime_fields)
                .options(selectinload(Entry.text_fields), selectinload(Entry.datetime_fields))
            )
            stmt = (
                stmt.outerjoin(Entry.tags)
                .outerjoin(TagAlias)
                .options(
                    selectinload(Entry.tags).options(
                        joinedload(Tag.aliases),
                        joinedload(Tag.parent_tags),
                    )
                )
            )
            entry = session.scalar(stmt)
            if not entry:
                return None
            session.expunge(entry)
            make_transient(entry)
            return entry

    def get_tag_entries(
        self, tag_ids: Iterable[int], entry_ids: Iterable[int]
    ) -> dict[int, set[int]]:
        """Returns a dict of tag_id->(entry_ids with tag_id)."""
        tag_entries: dict[int, set[int]] = dict((id, set()) for id in tag_ids)
        with Session(self.engine) as session:
            statement = select(TagEntry).where(
                and_(TagEntry.tag_id.in_(tag_ids), TagEntry.entry_id.in_(entry_ids))
            )
            for tag_entry in session.scalars(statement).fetchall():
                tag_entries[tag_entry.tag_id].add(tag_entry.entry_id)
        return tag_entries

    @property
    def entries_count(self) -> int:
        with Session(self.engine) as session:
            return unwrap(session.scalar(select(func.count(Entry.id))))

    def has_entries_with_suffixes(self, suffixes: Iterable[str]) -> bool:
        """Check for an indexed suffix without loading file records or opening their contents."""
        with Session(self.engine) as session:
            query = select(Entry.id).where(Entry.suffix.in_(suffixes)).limit(1)
            return session.scalar(query) is not None

    def all_entries(self, with_joins: bool = False) -> Iterator[Entry]:
        """Load entries without joins."""
        with Session(self.engine) as session:
            stmt = select(Entry)
            if with_joins:
                # load Entry with all joins and all tags
                stmt = (
                    stmt.outerjoin(Entry.text_fields)
                    .outerjoin(Entry.datetime_fields)
                    .outerjoin(Entry.tags)
                )
                stmt = stmt.options(
                    contains_eager(Entry.text_fields),
                    contains_eager(Entry.datetime_fields),
                    contains_eager(Entry.tags),
                )

            stmt = stmt.distinct()

            entries = session.execute(stmt).scalars()
            if with_joins:
                entries = entries.unique()

            for entry in entries:
                yield entry
                session.expunge(entry)

    @property
    def tags(self) -> list[Tag]:
        with Session(self.engine) as session:
            # load all tags and join parent tags
            tags_query = select(Tag).options(selectinload(Tag.parent_tags))
            tags = session.scalars(tags_query).unique()
            tags_list = list(tags)

            for tag in tags_list:
                session.expunge(tag)

        return list(tags_list)

    def verify_ts_folder(
        self, library_dir: Path | None, *, management_dir: Path | None = None
    ) -> bool:
        """Verify/create folders required by TagStudio.

        Returns:
            bool: True if path exists, False if it needed to be created.
        """
        if library_dir is None:
            raise ValueError("No path set.")

        if not library_dir.exists():
            raise ValueError("Invalid library directory.")

        full_ts_path = management_path(library_dir, management_dir)
        if full_ts_path.exists():
            return True

        logger.info("creating library directory", dir=full_ts_path)
        full_ts_path.mkdir(parents=True, exist_ok=True)
        return False

    def add_entries(self, items: list[Entry]) -> list[int]:
        """Add multiple Entry records to the Library."""
        assert items

        with Session(self.engine) as session:
            # add all items

            try:
                session.add_all(items)
                session.commit()
            except IntegrityError:
                session.rollback()
                logger.error("IntegrityError")
                return []

            new_ids = [item.id for item in items]
            session.expunge_all()

        return new_ids

    def remove_entries(self, entry_ids: list[int]) -> None:
        """Remove Entry items matching supplied IDs from the Library."""
        with Session(self.engine) as session, session.begin():
            self._remove_entries(session, entry_ids)

    @staticmethod
    def _remove_entries(session: Session, entry_ids: Iterable[int]) -> None:
        for batch in batched(entry_ids, MAX_SQL_VARIABLES, strict=False):
            session.execute(delete(TagEntry).where(TagEntry.entry_id.in_(batch)))
            session.execute(delete(TextField).where(TextField.entry_id.in_(batch)))
            session.execute(delete(DatetimeField).where(DatetimeField.entry_id.in_(batch)))
            session.execute(delete(Entry).where(Entry.id.in_(batch)))

    def get_disconnected_ids(self, entry_ids: Iterable[int]) -> set[int]:
        if self.engine is None:
            return set()
        state = disconnected.STATE
        with Session(self.engine) as session:
            return set(session.scalars(
                select(state.c.entry_id).where(state.c.entry_id.in_(disconnected.scope_ids(entry_ids)))
            ))

    def has_entry_with_path(self, path: Path) -> bool:
        """Check if an entry with this path is in the library."""
        with Session(self.engine) as session:
            return session.query(exists().where(Entry.path == path)).scalar()

    def get_paths(self, limit: int = -1) -> list[str]:
        path_strings: list[str] = []
        with Session(self.engine) as session:
            if limit > 0:
                paths = session.scalars(select(Entry.path).limit(limit)).unique()
            else:
                paths = session.scalars(select(Entry.path)).unique()
            path_strings = list(map(lambda x: x.as_posix(), paths))
            return path_strings

    def search_library(
        self,
        search: BrowsingState,
        page_size: int | None,
        *,
        filters: ManagementFilters | None = None,
        rules: FileRules | None = None,
        probe: bool = False,
    ) -> SearchResult:
        """Filter library by search query.

        :return: number of entries matching the query and one page of results.
        """
        assert isinstance(search, BrowsingState)
        assert self.library_dir

        with Session(unwrap(self.engine), expire_on_commit=False) as session:
            statement = select(Entry.id).where(~func.tagstudio_internal_path(Entry.path))

            if (
                rules is not None and not rules.empty_enabled and rules.mode != "off"
                and (filters is None or not filters.disconnected_only)
            ):
                statement = statement.where(
                    ~func.tagstudio_file_excluded(Entry.path, rules.token())
                )
            if not search.show_hidden_entries:
                explicit_archive = filters is not None
                statement = statement.where(
                    Entry.id.not_in(self._hidden_entry_ids(explicit_archive))
                )
            if filters is not None:
                if filters.disconnected_only:
                    statement = statement.where(
                        Entry.id.in_(select(disconnected.STATE.c.entry_id))
                    )
                if filters.scope_entry_ids is not None:
                    statement = statement.where(
                        Entry.id.in_(disconnected.scope_ids(filters.scope_entry_ids))
                    )
                for mode, tag_id in (
                    (filters.archive, TAG_ARCHIVED),
                    (filters.favorite, TAG_FAVORITE),
                ):
                    if mode != "all":
                        tagged = Entry.id.in_(self._entry_ids_with_badge(tag_id))
                        statement = statement.where(tagged if mode == "only" else ~tagged)
                if filters.new_only:
                    statement = statement.where(Entry.is_new.is_(True))
                    if filters.batch_id:
                        statement = statement.where(Entry.id.in_(text(
                            "SELECT entry_id FROM muse_members WHERE batch_id=:batch"
                        ).bindparams(batch=filters.batch_id)))

            query = (search.query or "").strip()
            tag_names = exact_tag_names(query) if search.tag_search else set()
            if tag_names:
                grouped = self._tag_search_matches(tag_names, exact=search.exact_search)
                statement = statement.join(grouped, grouped.c.entry_id == Entry.id).add_columns(
                    grouped.c.search_group, grouped.c.matched_tags
                )
                if search.sorting_mode == SortingModeEnum.RELEVANCE:
                    statement = statement.order_by(grouped.c.search_group.desc())
                    if not search.exact_search:
                        statement = statement.order_by(grouped.c.exact_count.desc())
            elif query and not search.tag_search and (search.exact_search or search.literal_search):
                rank = func.tagstudio_filename_rank(
                    Entry.filename, query.casefold(), search.exact_search
                )
                statement = statement.where(rank > 0)
                if search.sorting_mode == SortingModeEnum.RELEVANCE:
                    statement = statement.order_by(rank.desc())
            elif ast := search.ast:
                start_time = time.time()
                statement = statement.where(SQLBoolExpressionBuilder(self).visit(ast))
                end_time = time.time()
                logger.info(
                    f"SQL Expression Builder finished ({format_timespan(end_time - start_time)})"
                )

            if probe:
                match = session.scalar(statement.order_by(None).limit(1))
                ids = [] if match is None else [match]
                return SearchResult(len(ids), ids, {}, {})

            statement = statement.distinct(Entry.id)

            sort_on: ColumnExpressionArgument = Entry.id
            match search.sorting_mode:
                case SortingModeEnum.RELEVANCE if query:
                    sort_on = func.lower(Entry.filename)
                case SortingModeEnum.DATE_ADDED:
                    sort_on = Entry.id
                case SortingModeEnum.FILE_NAME:
                    sort_on = func.lower(Entry.filename)
                case SortingModeEnum.PATH:
                    sort_on = func.lower(Entry.path)
                case SortingModeEnum.RANDOM:
                    sort_on = func.sin(Entry.id * search.random_seed)
                case SortingModeEnum.MODIFIED:
                    sort_on = Entry.filesystem_modified
                case SortingModeEnum.FILE_TYPE:
                    sort_on = func.nullif(func.lower(Entry.suffix), "")
                case SortingModeEnum.FILE_SIZE:
                    sort_on = Entry.file_size
                case SortingModeEnum.CREATED:
                    sort_on = Entry.filesystem_created

            statement = statement.order_by(
                sort_on.is_(None),
                asc(sort_on) if search.ascending else desc(sort_on), Entry.id
            )
            page = statement
            if page_size:
                page = (
                    statement.add_columns(func.count().over().label("total_count"))
                    .offset(search.page_index * page_size)
                    .limit(page_size)
                )

            logger.info(
                "searching library",
                filter=search,
                query_full=str(page.compile(compile_kwargs={
                    "literal_binds": filters is None or filters.scope_entry_ids is None,
                })),
            )

            start_time = time.time()
            # Keep only the ordered ID index and search labels. Avoid a second, full
            # list of SQLAlchemy rows for unlimited browsing and select-all.
            ids: list[int] = []
            groups: dict[int, int] = {}
            matched_tags: dict[int, tuple[str, ...]] = {}
            total_count = 0
            for row in session.execute(page.execution_options(yield_per=1024)):
                if page_size and not ids:
                    total_count = row.total_count
                ids.append(row[0])
                if tag_names:
                    groups[row[0]] = row.search_group
                    matched_tags[row[0]] = tuple(
                        sorted(
                            json.loads(row.matched_tags), key=lambda name: (name.casefold(), name)
                        )
                    )

            if not page_size:
                total_count = len(ids)
            elif not ids and search.page_index:
                total_count = unwrap(
                    session.scalar(
                        select(func.count()).select_from(statement.order_by(None).subquery())
                    )
                )
            end_time = time.time()
            logger.info(f"SQL Execution finished ({format_timespan(end_time - start_time)})")
            res = SearchResult(total_count, ids, groups, matched_tags)

            session.expunge_all()

            return res

    @staticmethod
    def _hidden_entry_ids(include_archived: bool = False) -> Select[tuple[int]]:
        hidden_tag_ids = select(Tag.id).where(Tag.is_hidden)
        if include_archived:
            hidden_tag_ids = hidden_tag_ids.where(Tag.id != TAG_ARCHIVED)
        return select(TagEntry.entry_id).where(TagEntry.tag_id.in_(hidden_tag_ids))

    @staticmethod
    def _entry_ids_with_badge(tag_id: int) -> Select[tuple[int]]:
        return (
            select(TagEntry.entry_id)
            .join(Entry, Entry.id == TagEntry.entry_id)
            .where(TagEntry.tag_id == tag_id)
        )

    def management_counts(self) -> tuple[int, int, int]:
        with Session(self.engine) as session:
            archived = session.scalar(
                select(func.count()).select_from(
                    self._entry_ids_with_badge(TAG_ARCHIVED).subquery()
                )
            )
            favorites = session.scalar(
                select(func.count()).select_from(
                    self._entry_ids_with_badge(TAG_FAVORITE).subquery()
                )
            )
            new = session.scalar(select(func.count(Entry.id)).where(Entry.is_new.is_(True)))
        return archived or 0, favorites or 0, new or 0

    def opposite_badges(self, entry_ids: set[int], badge: int) -> set[int]:
        opposite = {TAG_ARCHIVED: TAG_FAVORITE, TAG_FAVORITE: TAG_ARCHIVED}[badge]
        with Session(self.engine) as session:
            return entry_ids.intersection(session.scalars(self._entry_ids_with_badge(opposite)))

    def conflicting_badges(self, entry_ids: set[int]) -> set[int]:
        with Session(self.engine) as session:
            conflicts = self._entry_ids_with_badge(TAG_ARCHIVED).intersect(
                self._entry_ids_with_badge(TAG_FAVORITE)
            )
            return entry_ids.intersection(session.scalars(conflicts))

    def set_management_badge(self, entry_ids: Iterable[int], badge: int, *, enabled: bool) -> None:
        opposite = {TAG_ARCHIVED: TAG_FAVORITE, TAG_FAVORITE: TAG_ARCHIVED}[badge]
        ids = list(dict.fromkeys(entry_ids))
        with Session(self.engine) as session:
            batch_size = MAX_SQL_VARIABLES // 2
            for offset in range(0, len(ids), batch_size):
                batch = ids[offset : offset + batch_size]
                session.execute(
                    delete(TagEntry).where(
                        TagEntry.entry_id.in_(batch),
                        TagEntry.tag_id == (opposite if enabled else badge),
                    )
                )
                if enabled:
                    session.execute(
                        sqlite.insert(TagEntry)
                        .values([(badge, entry_id) for entry_id in batch])
                        .on_conflict_do_nothing()
                    )
            session.commit()

    def clear_new_status(self, entry_ids: Iterable[int]) -> int:
        ids = list(dict.fromkeys(entry_ids))
        changed = 0
        with Session(self.engine) as session:
            for offset in range(0, len(ids), MAX_SQL_VARIABLES):
                statement = (
                    update(Entry)
                    .where(Entry.id.in_(ids[offset : offset + MAX_SQL_VARIABLES]), Entry.is_new)
                    .values(is_new=False)
                    .returning(Entry.id)
                )
                changed += len(session.scalars(statement).all())
            session.commit()
        return changed

    def has_new_status(self, entry_ids: Iterable[int]) -> bool:
        ids = list(entry_ids)
        with Session(self.engine) as session:
            return any(
                session.scalar(
                    select(Entry.id)
                    .where(Entry.id.in_(ids[offset : offset + MAX_SQL_VARIABLES]), Entry.is_new)
                    .limit(1)
                )
                is not None
                for offset in range(0, len(ids), MAX_SQL_VARIABLES)
            )

    def blacklisted_entries(self, rules: FileRules) -> list[tuple[int, Path]]:
        return [(entry_id, path) for entry_id, path, _ in self.blacklisted_storage(rules)]

    def blacklisted_storage(self, rules: FileRules) -> list[tuple[int, Path, str | None]]:
        if rules.mode != "black" or rules.empty_enabled:
            return []
        with Session(self.engine) as session:
            return [
                (entry_id, path, cover)
                for entry_id, path, cover in session.execute(
                    select(Entry.id, Entry.path, Entry.custom_cover).where(
                        func.tagstudio_file_excluded(Entry.path, rules.token()) == 1
                    )
                )
            ]

    def detach_blacklisted_covers(self, entry_ids: set[int], rules: FileRules) -> list[Path]:
        """Detach only confirmed blacklisted entries and return now-unreferenced files."""
        if not entry_ids or rules.mode != "black" or rules.empty_enabled:
            return []
        ids = list(entry_ids)
        with Session(self.engine) as session:
            affected: set[str] = set()
            for offset in range(0, len(ids), MAX_SQL_VARIABLES // 2):
                selected = list(
                    session.scalars(
                        select(Entry).where(
                            Entry.id.in_(ids[offset : offset + MAX_SQL_VARIABLES // 2]),
                            Entry.custom_cover.is_not(None),
                            func.tagstudio_file_excluded(Entry.path, rules.token()) == 1,
                        )
                    )
                )
                for entry in selected:
                    if entry.custom_cover is not None:
                        affected.add(entry.custom_cover)
                        entry.custom_cover = None
            session.flush()
            if affected:
                affected.difference_update(
                    session.scalars(
                        select(Entry.custom_cover).where(Entry.custom_cover.is_not(None)).distinct()
                    )
                )
            session.commit()
        return [
            path
            for filename in affected
            if (path := self.resolve_custom_cover(filename)) is not None
        ]

    @staticmethod
    def _tag_search_matches(tag_names: set[str], *, exact: bool) -> Subquery:
        terms = func.json_each(json.dumps(sorted(tag_names))).table_valued("value")
        folded_name = func.tagstudio_casefold(Tag.name)
        matching_tags = (
            select(
                Tag.id,
                Tag.name,
                terms.c.value.label("term"),
                (folded_name == terms.c.value).label("exact"),
            )
            .select_from(Tag)
            .join(terms, func.instr(folded_name, terms.c.value) > 0)
            .where(Tag.id.not_in(SYSTEM_TAG_IDS))
            .cte()
        )
        matched_terms = matching_tags.c.term.distinct()
        matched_count = func.count(matched_terms)
        exact_count = func.count(matched_terms).filter(matching_tags.c.exact)
        tag_matches = (
            select(
                TagEntry.entry_id,
                exact_count.label("exact_count"),
                func.json_group_array(matching_tags.c.name.distinct()).label("matched_tags"),
            )
            .join(matching_tags, TagEntry.tag_id == matching_tags.c.id)
            .group_by(TagEntry.entry_id)
        )
        if not exact:
            return tag_matches.add_columns(matched_count.label("search_group")).subquery()

        user_tag_counts = (
            select(TagEntry.entry_id, func.count(folded_name.distinct()).label("tag_count"))
            .join(Tag, TagEntry.tag_id == Tag.id)
            .where(Tag.id.not_in(SYSTEM_TAG_IDS))
            .group_by(TagEntry.entry_id)
            .subquery()
        )
        name_count = len(tag_names)
        all_literal = exact_count == name_count
        group = case(
            (and_(all_literal, user_tag_counts.c.tag_count == name_count), 2),
            (all_literal, 1),
            else_=0,
        )
        return (
            tag_matches.join(user_tag_counts, user_tag_counts.c.entry_id == TagEntry.entry_id)
            .having(matched_count == name_count)
            .add_columns(group.label("search_group"))
            .subquery()
        )

    def user_tag_names(self) -> list[str]:
        """Return the names of tags available to the user's search picker."""
        statement = (
            select(Tag.name)
            .where(Tag.id.not_in(SYSTEM_TAG_IDS))
            .order_by(func.tagstudio_casefold(Tag.name), Tag.id)
        )
        with Session(self.engine) as session:
            return list(session.scalars(statement))

    def tag_search_candidates(
        self, term: str, selected: set[str], *, show_hidden: bool, limit: int = 100
    ) -> list[str]:
        folded_name = func.tagstudio_casefold(Tag.name)
        statement = select(Tag.name).where(Tag.id.not_in(SYSTEM_TAG_IDS))
        position = func.instr(folded_name, term.casefold())
        statement = statement.where(position > 0)
        if selected:
            matching_entries = (
                select(TagEntry.entry_id)
                .join(Tag, TagEntry.tag_id == Tag.id)
                .where(Tag.id.not_in(SYSTEM_TAG_IDS), folded_name.in_(selected))
                .group_by(TagEntry.entry_id)
                .having(func.count(func.distinct(folded_name)) == len(selected))
            )
            if not show_hidden:
                matching_entries = matching_entries.where(
                    TagEntry.entry_id.not_in(self._hidden_entry_ids())
                )
            compatible = select(TagEntry.tag_id).where(TagEntry.entry_id.in_(matching_entries))
            statement = statement.where(folded_name.not_in(selected)).order_by(
                Tag.id.in_(compatible).desc()
            )
        statement = statement.order_by(
            (position == 1).desc(), func.length(Tag.name), folded_name, Tag.id
        ).limit(limit)
        with Session(self.engine) as session:
            return list(session.scalars(statement))

    def search_tags(
        self, name: str | None, limit: int = 100, *, user_only: bool = False
    ) -> tuple[list[Tag], list[Tag]]:
        """Return a list of Tag records matching the query."""
        if limit <= 0:
            limit = sys.maxsize

        search_query: str = name.lower() if name else ""

        def sort_key(text: str):
            priority = text.startswith(search_query)
            p_ordering = len(text) if priority else sys.maxsize
            return not priority, p_ordering, text

        with Session(self.engine) as session:
            query = select(Tag.id, Tag.name)
            if user_only:
                query = query.where(Tag.id.not_in(SYSTEM_TAG_IDS))

            if limit > 0 and not search_query:
                query = query.order_by(Tag.name).limit(limit)

            if search_query:
                query = query.where(
                    or_(
                        Tag.name.icontains(search_query),
                        Tag.shorthand.icontains(search_query),
                    )
                )

            tags = list(session.execute(query))

            if search_query:
                query = select(TagAlias.tag_id, TagAlias.name).where(
                    TagAlias.name.icontains(search_query)
                )
                if user_only:
                    query = query.where(TagAlias.tag_id.not_in(SYSTEM_TAG_IDS))
                tags.extend(session.execute(query))

            tags.sort(key=lambda t: sort_key(t[1]))
            # Use order from Tag.name or TagAlias.name depending on which comes first for each tag.
            # Value=0 to avoid unnecessary copying of tag names.
            tag_ids = list(dict((id, 0) for id, _ in tags).keys())

            logger.info(
                "searching tags",
                search=search_query,
                limit=limit,
                statement=str(query),
                results=len(tag_ids),
            )
            tag_ids = tag_ids[:limit]

            all_ids = set(tag_ids)
            for tag_id in tag_ids:
                if len(all_ids) >= limit:
                    break
                for id in session.scalars(TAG_CHILDREN_QUERY, {"tag_id": tag_id}):
                    if user_only and id in SYSTEM_TAG_IDS:
                        continue
                    all_ids.add(id)
                    if len(all_ids) >= limit:
                        break

            hierarchy = self.get_tag_hierarchy(all_ids)

            direct_tags = [hierarchy.pop(id) for id in tag_ids]

            all_ids.difference_update(tag_ids)
            descendant_tags = [hierarchy.pop(id) for id in all_ids]
            descendant_tags.sort(key=lambda t: sort_key(t.name))

            return direct_tags, descendant_tags

    def add_field_template(self, field_template: BaseFieldTemplate) -> BaseFieldTemplate | None:
        """Add a new field template to the library."""
        if not (isinstance(field_template, (TextFieldTemplate, DatetimeFieldTemplate))):
            logger.error("[Library] BaseFieldTemplate attempted to be added to the library.")
            return None

        with Session(self.engine) as session:
            try:
                session.add(field_template)
                session.flush()
                make_transient(field_template)
                session.commit()
                return field_template
            except IntegrityError as e:
                logger.error(e)
                session.rollback()
                return None

    def update_field_template(self, old_field_type: str, field_template: BaseFieldTemplate) -> bool:
        """Update a field template in the library.

        old_field_class:str
        field_template: BaseFieldTemplate
        """
        with Session(self.engine) as session:
            logger.warning(f"Updating old type {old_field_type} to new {field_template.class_name}")
            is_same_type: bool = old_field_type == field_template.class_name
            try:
                update_stmt: Update | None = None
                # If the template is changing type, remove the old one and add the updated
                # template to the proper table.
                if not is_same_type:
                    old_template: BaseFieldTemplate | None = None
                    if old_field_type == "TextFieldTemplate":
                        old_template = session.scalar(
                            select(TextFieldTemplate)
                            .where(TextFieldTemplate.id == field_template.id)
                            .limit(1)
                        )
                    elif old_field_type == "DatetimeFieldTemplate":
                        old_template = session.scalar(
                            select(DatetimeFieldTemplate)
                            .where(DatetimeFieldTemplate.id == field_template.id)
                            .limit(1)
                        )
                    if old_template is None:
                        logger.error("[Library] old_template is None")
                        return False
                    session.delete(old_template)
                    session.flush()
                    field_template.id = None  # The id should not transfer between tables
                    session.add(field_template)
                    session.commit()
                # Otherwise, update the existing template in-place
                elif isinstance(field_template, TextFieldTemplate):
                    update_stmt = (
                        update(TextFieldTemplate)
                        .where(TextFieldTemplate.id == field_template.id)
                        .values(name=field_template.name, is_multiline=field_template.is_multiline)
                    )
                elif isinstance(field_template, DatetimeFieldTemplate):
                    update_stmt = (
                        update(DatetimeFieldTemplate)
                        .where(DatetimeFieldTemplate.id == field_template.id)
                        .values(name=field_template.name)
                    )
                if is_same_type:
                    if update_stmt is None:
                        return False
                    session.execute(update_stmt)
                    session.commit()

            except IntegrityError as e:
                logger.error(e)
                session.rollback()
                return False

        return True

    def remove_field_template(self, field_template: BaseFieldTemplate) -> bool:
        """Remove a field template from the library."""
        with Session(self.engine) as session:
            try:
                session_item: BaseFieldTemplate | None = None
                if isinstance(field_template, TextFieldTemplate):
                    session_item = session.scalar(
                        select(TextFieldTemplate)
                        .where(TextFieldTemplate.id == field_template.id)
                        .limit(1)
                    )
                elif isinstance(field_template, DatetimeFieldTemplate):
                    session_item = session.scalar(
                        select(DatetimeFieldTemplate)
                        .where(DatetimeFieldTemplate.id == field_template.id)
                        .limit(1)
                    )

                if session_item is not None:
                    session.delete(session_item)
                    session.commit()

            except IntegrityError as e:
                logger.error(e)
                session.rollback()
                return False

        return True

    def search_field_templates(self, name: str | None, limit: int = 100) -> list[BaseFieldTemplate]:
        """Return field template rows matching the query, detached from the session."""
        if limit <= 0:
            limit = sys.maxsize

        search_query: str = name.lower() if name else ""

        def sort_key(template: BaseFieldTemplate) -> tuple[str] | tuple[bool, int, str]:
            text = template.name.lower()
            if not search_query:
                return (text,)
            priority = text.startswith(search_query)
            p_ordering = len(text) if priority else sys.maxsize
            return (not priority, p_ordering, text)

        with Session(self.engine) as session:
            text_stmt = select(TextFieldTemplate)
            datetime_stmt = select(DatetimeFieldTemplate)
            if search_query:
                text_stmt = text_stmt.where(TextFieldTemplate.name.icontains(search_query))
                datetime_stmt = datetime_stmt.where(
                    DatetimeFieldTemplate.name.icontains(search_query)
                )

            field_templates: list[BaseFieldTemplate] = [
                *session.scalars(text_stmt),
                *session.scalars(datetime_stmt),
            ]
            field_templates.sort(key=sort_key)
            field_templates = field_templates[:limit]

            for ft in field_templates:
                session.expunge(ft)
                make_transient(ft)

            logger.info(
                "Searching field templates",
                search=search_query,
                limit=limit,
                results=len(field_templates),
            )
            return field_templates

    def update_entry_path(self, entry_id: int | Entry, path: Path) -> bool:
        """Set the path field of an entry.

        Returns True if the action succeeded and False if the path already exists.
        """
        if self.has_entry_with_path(path):
            return False
        if isinstance(entry_id, Entry):
            entry_id = entry_id.id

        with Session(self.engine) as session:
            update_stmt = (
                update(Entry)
                .where(
                    and_(
                        Entry.id == entry_id,
                    )
                )
                .values(path=path, filename=path.name, suffix=path.suffix.lstrip(".").lower())
            )

            session.execute(update_stmt)
            session.commit()
        return True

    def relink_watched_path(
        self,
        old: Path,
        new: Path,
        *,
        is_directory: bool,
        require_matching_identity_from: os.stat_result | None = None,
        allow_unknown_identity: bool = False,
    ) -> bool:
        """Move indexed paths while retaining their metadata and entry IDs.

        A stored file identity must match the destination when supplied. An older
        entry with no identity may still be moved after a confirmed live rename.
        """
        for path in (old, new):
            if path.is_absolute() or path.drive or not path.parts or ".." in path.parts:
                return False

        identity = self._file_identity(require_matching_identity_from)
        if require_matching_identity_from is not None and (is_directory or identity is None):
            return False

        with Session(self.engine) as session:
            if identity is not None:
                disconnected.lock_writes(session)
            if is_directory:
                query = select(Entry).where(
                    Entry.path.startswith(old.as_posix() + "/", autoescape=True)
                )
            else:
                query = select(Entry).where(Entry.path == old)
                if identity is not None:
                    match = Entry.file_identity == identity
                    if allow_unknown_identity:
                        match = or_(match, Entry.file_identity.is_(None))
                    query = query.where(match)
            entries = list(session.scalars(query))
            if not entries:
                return False
            for entry in entries:
                if not entry.path.is_relative_to(old):
                    continue
                destination = new / entry.path.relative_to(old) if is_directory else new
                entry.path = destination
                # Windows Path equality ignores case, but SQLite stores the spelling.
                flag_modified(entry, "path")
                entry.filename = destination.name
                entry.suffix = destination.suffix.lstrip(".").lower()
            try:
                if identity is not None:
                    state = disconnected.STATE
                    session.execute(delete(state).where(state.c.entry_id == entries[0].id))
                session.commit()
            except IntegrityError:
                session.rollback()
                return False
        return True

    @staticmethod
    def _file_identity(
        info: os.stat_result | None, *, require_single_link: bool = True
    ) -> str | None:
        # CPython's Windows lstat supplies the volume and file ID through Win32,
        # including FileIdInfo where available. Use creation time to guard reuse.
        if info is None or sys.platform != "win32" or not stat.S_ISREG(info.st_mode):
            return None
        birth = getattr(info, "st_birthtime_ns", 0)
        single_link_ok = not require_single_link or info.st_nlink == 1
        if info.st_dev and info.st_ino and birth and single_link_ok:
            return f"{info.st_dev:x}:{info.st_ino:x}:{birth:x}"
        return None

    def _recover_file_identity(self, session: Session, identity: str, path: Path) -> Entry | None:
        root = self.library_dir
        if root is None or not root.is_dir():
            return None
        matches = list(
            session.scalars(select(Entry).where(Entry.file_identity == identity).limit(2))
        )
        if len(matches) != 1:
            return None
        entry = matches[0]
        internal = internal_path_checker(root, self.management_dir)
        if internal(entry.path) or internal(path):
            return None
        # Case-only renames on Windows retain the same path identity.
        if entry.path != path:
            try:
                source = root.resolve() / entry.path
                if source.parent.resolve(strict=True) != source.parent:
                    return None
                source_identity = self._file_identity(source.lstat(), require_single_link=False)
            except OSError:
                if not disconnected.confirmed_absent(root.resolve(), entry.path):
                    return None
            else:
                if source_identity is None or source_identity == identity:
                    return None
        entry.path = path
        flag_modified(entry, "path")
        entry.filename = path.name
        entry.suffix = path.suffix.lstrip(".").lower()
        return entry

    def update_watched_files(
        self,
        files: dict[Path, tuple[datetime, bool]],
        *,
        added_ids: list[int] | None = None,
        observations: dict[Path, os.stat_result] | None = None,
    ) -> bool:
        """Index stable new files and refresh the modification time of tracked files."""
        if not files:
            return False
        with Session(self.engine) as session, session.begin():
            disconnected.lock_writes(session)
            changed, new_ids = self._apply_watched_files(session, files, observations)
        if added_ids is not None:
            added_ids.extend(new_ids)
        return changed

    def _apply_watched_files(
        self,
        session: Session,
        files: dict[Path, tuple[datetime, bool]],
        observations: dict[Path, os.stat_result] | None,
        *,
        importing: bool = False,
    ) -> tuple[bool, list[int]]:
        changed = False
        added: list[Entry] = []
        restored: set[int] = set()
        entries = {
            entry.path: entry
            for entry in session.scalars(select(Entry).where(Entry.path.in_(list(files))))
        }
        state = disconnected.STATE
        missing = set(session.scalars(select(state.c.entry_id).where(
            state.c.entry_id.in_(disconnected.scope_ids(entry.id for entry in entries.values()))
        )))
        for path, (modified, admit) in files.items():
            entry = entries.get(path)
            info = observations.get(path) if observations is not None else None
            if observations is None and self.library_dir is not None:
                with suppress(OSError):
                    info = (self.library_dir / path).lstat()
            identity = self._file_identity(info)
            if entry is not None and entry.id in missing:
                if info is None or not disconnected.matches_recorded_file(
                    self, entry, info, allow_different_volume=importing
                ):
                    continue
                restored.add(entry.id)
            if entry is None and identity and (admit or not is_globally_ignored(path)):
                entry = self._recover_file_identity(session, identity, path)
                if entry is not None:
                    restored.add(entry.id)
            if entry is not None:
                if entry.date_modified != modified:
                    entry.date_modified = modified
                    changed = True
                if info is not None and entry.file_identity != identity:
                    entry.file_identity = identity
                    changed = True
            elif admit:
                entry = Entry(
                    path=path, fields=[], date_added=datetime.now(), date_modified=modified
                )
                entry.is_new = False
                entry.file_identity = identity
                session.add(entry)
                added.append(entry)
                changed = True
            if entry is not None and info is not None and stat.S_ISREG(info.st_mode):
                birth = getattr(info, "st_birthtime", None)
                created = (
                    datetime.fromtimestamp(birth, UTC).replace(tzinfo=None)
                    if birth is not None
                    else None
                )
                modified_utc = datetime.fromtimestamp(info.st_mtime, UTC).replace(tzinfo=None)
                if (
                    entry.filesystem_created != created
                    or entry.filesystem_modified != modified_utc
                    or entry.file_size != info.st_size
                ):
                    entry.filesystem_created = created
                    entry.filesystem_modified = modified_utc
                    entry.file_size = info.st_size
                    changed = True
        if restored:
            session.execute(delete(state).where(
                state.c.entry_id.in_(disconnected.scope_ids(restored))
            ))
        session.flush()
        new_ids = [entry.id for entry in added]
        if new_ids and not importing:
            initial = session.get(Version, "MUSE_INITIAL_SCAN") is not None
            if initial:
                for member in added:
                    member.is_new = True
            collections_new.enroll(session, new_ids, initial=initial)
        return changed or bool(restored), new_ids

    def set_custom_cover(self, entry_id: int, payload: bytes) -> Path:
        """Publish a WebP revision before associating it with an entry."""
        with Session(self.engine) as session:
            cover = write_custom_cover(
                unwrap(self.library_dir), payload, management_dir=self.management_dir
            )
            try:
                self._set_custom_cover_reference(session, entry_id, cover.name)
            except Exception:
                try:
                    cover.unlink(missing_ok=True)
                except OSError:
                    logger.warning("Could not remove unpublished cover revision.", path=cover)
                raise
            session.commit()
        return cover

    def clear_custom_cover(self, entry_id: int) -> None:
        """Clear the cover reference and keep its file available for earlier backups."""
        with Session(self.engine) as session:
            self._set_custom_cover_reference(session, entry_id, None)
            session.commit()

    @staticmethod
    def _set_custom_cover_reference(session: Session, entry_id: int, filename: str | None) -> None:
        updated_id = session.scalar(
            update(Entry)
            .where(Entry.id == entry_id)
            .values(custom_cover=filename)
            .returning(Entry.id)
        )
        if updated_id is None:
            raise KeyError(entry_id)

    def remove_tag(self, tag_id: int) -> bool:
        with Session(self.engine, expire_on_commit=False) as session:
            try:
                session.execute(delete(TagAlias).where(TagAlias.tag_id == tag_id))
                session.execute(delete(TagEntry).where(TagEntry.tag_id == tag_id))
                session.execute(
                    delete(CategoryExclusion).where(
                        or_(
                            CategoryExclusion.tag_id == tag_id,
                            CategoryExclusion.category_id == tag_id,
                        )
                    )
                )
                session.execute(
                    delete(TagParent).where(
                        or_(TagParent.child_id == tag_id, TagParent.parent_id == tag_id)
                    )
                )
                session.execute(
                    update(Tag)
                    .where(Tag.disambiguation_id == tag_id)
                    .values(disambiguation_id=None)
                )
                session.execute(delete(Tag).where(Tag.id == tag_id))
                session.commit()

            except IntegrityError as e:
                logger.error(e)
                session.rollback()
                return False
        return True

    def remove_entry_field(
        self,
        field: BaseField,
        entry_ids: list[int],
    ) -> None:
        field_type = type(field)

        logger.info(
            "remove_entry_field",
            field=field,
            type=field_type,
            entry_ids=entry_ids,
        )

        with Session(self.engine) as session:
            # remove all fields matching entry and field_type
            delete_stmt = delete(field_type).where(
                and_(
                    field_type.id == field.id,
                )
            )

            session.execute(delete_stmt)
            session.commit()

    def update_text_field(
        self,
        entry_ids: list[int] | int,
        field: TextField,
        name: str,
        value: str,
        is_multiline: bool,
    ):
        """Update a TextField field on one or more Entries."""
        if isinstance(entry_ids, int):
            entry_ids = [entry_ids]

        field_type = type(field)

        with Session(self.engine) as session:
            update_stmt = (
                update(field_type)
                .where(and_(field_type.id == field.id, field_type.entry_id.in_(entry_ids)))
                .values(name=name, value=value, is_multiline=is_multiline)
            )

            session.execute(update_stmt)
            session.commit()

    def update_datetime_field(
        self,
        entry_ids: list[int] | int,
        field: DatetimeField,
        name: str,
        value: datetime,
    ):
        """Update a DatetimeField field on one or more Entries."""
        if isinstance(entry_ids, int):
            entry_ids = [entry_ids]

        field_type = type(field)

        with Session(self.engine) as session:
            update_stmt = (
                update(field_type)
                .where(and_(field_type.id == field.id, field_type.entry_id.in_(entry_ids)))
                .values(name=name, value=value)
            )

            session.execute(update_stmt)
            session.commit()

    def add_field_to_entries(self, entry_ids: list[int] | int, field: BaseField) -> bool:
        """Add a field object to an Entry."""
        if isinstance(entry_ids, int):
            entry_ids = [entry_ids]

        logger.info(
            "[Library] Adding field to entry",
            type=field.class_name,
            entry_ids=entry_ids,
            name=field.name,
            value=field.value,
        )

        with Session(self.engine) as session:
            for entry_id in entry_ids:
                try:
                    session.add(field.clone_with_entry_id(entry_id))
                    session.commit()
                except IntegrityError as e:
                    logger.error(e)
                    session.rollback()
                    return False

        return True

    def tag_from_strings(self, strings: list[str] | str) -> list[int]:
        """Create a Tag from a given string."""
        # TODO: Port over tag searching with aliases fallbacks
        # and context clue ranking for string searches.
        tags: list[int] = []

        if isinstance(strings, str):
            strings = [strings]

        with Session(self.engine) as session:
            for string in strings:
                tag = session.scalar(select(Tag).where(Tag.name == string))
                if tag:
                    tags.append(tag.id)
                else:
                    new = session.add(Tag(name=string))
                    if new:
                        tags.append(new.id)
                        session.flush()
            session.commit()
        return tags

    def add_namespace(self, namespace: Namespace) -> bool:
        """Add a namespace value to the library.

        Args:
            namespace(str): The namespace slug. No special characters
        """
        with Session(self.engine) as session:
            if not namespace.namespace:
                logger.warning("[LIBRARY][add_namespace] Namespace slug must not be empty")
                return False

            slug = namespace.namespace
            try:
                slug = slugify(namespace.namespace)
            except ReservedNamespaceError:
                logger.error(
                    f"[LIBRARY][add_namespace] Will not add a namespace with the reserved prefix:"
                    f"{RESERVED_NAMESPACE_PREFIX}",
                    namespace=namespace,
                )

            namespace_obj = Namespace(
                namespace=slug,
                name=namespace.name,
            )

            try:
                session.add(namespace_obj)
                session.commit()
                return True
            except IntegrityError:
                session.rollback()
                logger.error("IntegrityError")
                return False

    def delete_namespace(self, namespace: Namespace | str):
        """Delete a namespace and any connected data from the library."""
        if isinstance(namespace, str):
            if namespace.startswith(RESERVED_NAMESPACE_PREFIX):
                raise ReservedNamespaceError
        else:
            if namespace.namespace.startswith(RESERVED_NAMESPACE_PREFIX):
                raise ReservedNamespaceError

        with Session(self.engine, expire_on_commit=False) as session:
            try:
                namespace_: Namespace | None = None
                if isinstance(namespace, str):
                    namespace_ = session.scalar(
                        select(Namespace).where(Namespace.namespace == namespace)
                    )
                else:
                    namespace_ = namespace

                if not namespace_:
                    raise Exception
                session.delete(namespace_)
                session.flush()

                colors = session.scalars(
                    select(TagColorGroup).where(TagColorGroup.namespace == namespace_.namespace)
                )
                for color in colors:
                    session.delete(color)
                    session.flush()

                session.commit()

            except IntegrityError as e:
                logger.error(e)
                session.rollback()
                return None

    def add_tag(
        self,
        tag: Tag,
        parent_ids: list[int] | set[int] | None = None,
        aliases: Iterable[TagAlias] | None = None,
        exclusion_ids: list[int] | set[int] | None = None,
    ) -> Tag | None:
        with Session(self.engine, expire_on_commit=False) as session:
            try:
                session.add(tag)
                session.flush()

                if parent_ids is not None:
                    self.update_parent_tags(tag, parent_ids, session)
                    session.flush()

                if aliases is not None:
                    for a in aliases:
                        a.tag_id = tag.id
                    self.update_aliases(tag, aliases, session)
                    session.flush()

                if exclusion_ids is not None:
                    self._update_category_exclusion(tag, exclusion_ids, session)

                session.commit()
                session.expunge(tag)
                return tag

            except IntegrityError as e:
                logger.error(e)
                session.rollback()
                return None

    def add_tags_to_entries(
        self, entry_ids: int | Iterable[int], tag_ids: int | Iterable[int]
    ) -> int:
        """Add one or more tags to one or more entries.

        Returns:
            The total number of tags added across all entries.
        """
        total_added: int = 0
        logger.info(
            "[Library][add_tags_to_entries]",
            entry_ids=entry_ids,
            tag_ids=tag_ids,
        )

        entry_ids_ = [entry_ids] if isinstance(entry_ids, int) else entry_ids
        tag_ids_ = [tag_ids] if isinstance(tag_ids, int) else tag_ids
        values: list[tuple[int, int]] = []
        for tag_id in tag_ids_:
            values.extend((tag_id, entry_id) for entry_id in entry_ids_)

        with Session(self.engine, expire_on_commit=False) as session:
            for sub_list in [
                values[i : i + MAX_SQL_VARIABLES // 2]
                for i in range(0, len(values), MAX_SQL_VARIABLES // 2)
            ]:
                stmt = (
                    sqlite.insert(TagEntry)
                    .values(sub_list)
                    .on_conflict_do_nothing()
                    .returning(TagEntry)
                )
                added = session.scalars(stmt).all()
                total_added += len(added)
            session.commit()

        return total_added

    def remove_tags_from_entries(
        self, entry_ids: int | Iterable[int], tag_ids: int | Iterable[int]
    ):
        """Remove one or more tags from one or more entries."""
        logger.info(
            "[Library][remove_tags_from_entries]",
            entry_ids=entry_ids,
            tag_ids=tag_ids,
        )

        entry_ids_ = [entry_ids] if isinstance(entry_ids, int) else list(entry_ids)
        tag_ids_ = [tag_ids] if isinstance(tag_ids, int) else list(tag_ids)

        with Session(self.engine, expire_on_commit=False) as session:
            for tags_sub_list in [
                tag_ids_[i : i + MAX_SQL_VARIABLES // 2]
                for i in range(0, len(tag_ids_), MAX_SQL_VARIABLES // 2)
            ]:
                for entries_sub_list in [
                    entry_ids_[i : i + MAX_SQL_VARIABLES // 2]
                    for i in range(0, len(entry_ids_), MAX_SQL_VARIABLES // 2)
                ]:
                    stmt = delete(TagEntry).where(
                        and_(
                            TagEntry.tag_id.in_(tags_sub_list),
                            TagEntry.entry_id.in_(entries_sub_list),
                        )
                    )
                    session.execute(stmt)
            session.commit()

    def add_color(self, color_group: TagColorGroup) -> TagColorGroup | None:
        with Session(self.engine, expire_on_commit=False) as session:
            try:
                session.add(color_group)
                session.commit()
                session.expunge(color_group)
                return color_group

            except IntegrityError as e:
                logger.error(
                    "[Library] Could not add color, trying to update existing value instead.",
                    error=e,
                )
                session.rollback()
                return None

    def delete_color(self, color: TagColorGroup):
        with Session(self.engine, expire_on_commit=False) as session:
            try:
                session.delete(color)
                session.commit()

            except IntegrityError as e:
                logger.error(e)
                session.rollback()
                return None

    @staticmethod
    def save_library_backup_to_disk(
        library_dir: Path, sql_filename: str = SQL_FILENAME, *, management_dir: Path | None = None
    ) -> Path:
        """Save a database snapshot with its covers and rule files in a same-stem directory."""
        assert isinstance(library_dir, Path)
        source_path = management_path(library_dir, management_dir) / sql_filename
        backup_dir = source_path.parent / BACKUP_FOLDER_NAME
        if source_path.resolve() != source_path or backup_dir.resolve() != backup_dir:
            raise ValueError("Unexpected library backup location")
        backup_dir.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now(UTC).strftime("%Y_%m_%d_%H%M%S")
        target_path = backup_dir / f"ts_library_backup_{timestamp}_{uuid4().hex}.sqlite"
        target_companions = target_path.with_suffix("")
        source_uri = sqlite_file_uri(source_path.resolve())

        with TemporaryDirectory(dir=backup_dir, prefix=".tmp_backup_") as temp_dir:
            snapshot = Path(temp_dir) / target_path.name
            staged_companions = Path(temp_dir) / "companions"
            with (
                closing(sqlite3.connect(f"{source_uri}?mode=ro", uri=True)) as source,
                closing(sqlite3.connect(snapshot)) as destination,
            ):
                source.backup(destination)
                columns = {row[1] for row in destination.execute("PRAGMA table_info(entries)")}
                if "custom_cover" in columns:
                    for (filename,) in destination.execute(
                        "SELECT DISTINCT custom_cover FROM entries WHERE custom_cover IS NOT NULL"
                    ):
                        cover = resolve_custom_cover(
                            library_dir, filename, management_dir=management_dir
                        )
                        if cover is None:
                            logger.warning(
                                "Referenced custom cover is unavailable.", filename=filename
                            )
                            continue
                        staged_companions.mkdir(exist_ok=True)
                        shutil.copyfile(cover, staged_companions / cover.name)

            for name in (MANAGEMENT_FILENAME, IGNORE_NAME):
                configuration = source_path.parent / name
                if configuration.is_file() and configuration.resolve() == configuration:
                    staged_rules = staged_companions / "rules"
                    staged_rules.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(configuration, staged_rules / name)

            has_companions = staged_companions.exists()
            if has_companions:
                staged_companions.rename(target_companions)
            try:
                snapshot.rename(target_path)
            except OSError:
                if has_companions:
                    shutil.rmtree(target_companions)
                raise

        logger.info("Library backup saved to disk.", path=target_path)

        return target_path

    def get_tag(self, tag_id: int) -> Tag | None:
        with Session(self.engine) as session:
            tags_query = select(Tag).options(
                selectinload(Tag.parent_tags),
                selectinload(Tag.aliases),
                joinedload(Tag.color),
                selectinload(Tag.category_exclusions),
            )
            tag = session.scalar(tags_query.where(Tag.id == tag_id))

            if tag is not None:
                session.expunge(tag)

                for parent in tag.parent_tags:
                    session.expunge(parent)

                for alias in tag.aliases:
                    session.expunge(alias)

        return tag

    def get_tag_by_name(self, tag_name: str) -> Tag | None:
        with Session(self.engine) as session:
            statement = (
                select(Tag)
                .options(selectinload(Tag.parent_tags), selectinload(Tag.aliases))
                .outerjoin(TagAlias)
                .where(or_(Tag.name == tag_name, TagAlias.name == tag_name))
            )

            tag = session.scalar(statement)

            if tag is not None:
                session.expunge(tag)

                for parent in tag.parent_tags:
                    session.expunge(parent)

                for alias in tag.aliases:
                    session.expunge(alias)

        return tag

    def get_alias(self, tag_id: int, alias_id: int) -> TagAlias | None:
        with Session(self.engine) as session:
            alias_query = select(TagAlias).where(TagAlias.id == alias_id, TagAlias.tag_id == tag_id)

            return session.scalar(alias_query.where(TagAlias.id == alias_id))

    def get_tag_color(self, slug: str, namespace: str) -> TagColorGroup | None:
        with Session(self.engine) as session:
            statement = select(TagColorGroup).where(
                and_(TagColorGroup.slug == slug, TagColorGroup.namespace == namespace)
            )

            return session.scalar(statement)

    def get_tag_hierarchy(self, tag_ids: Iterable[int]) -> dict[int, Tag]:
        """Get a dictionary containing tags in `tag_ids` and all of their ancestor tags."""
        current_tag_ids: set[int] = set(tag_ids)
        all_tag_ids: set[int] = set()
        all_tags: dict[int, Tag] = {}
        all_tag_parents: dict[int, list[int]] = {}

        with Session(self.engine) as session:
            while len(current_tag_ids) > 0:
                all_tag_ids.update(current_tag_ids)
                statement = select(TagParent).where(TagParent.child_id.in_(current_tag_ids))
                tag_parents = session.scalars(statement).fetchall()
                current_tag_ids.clear()
                for tag_parent in tag_parents:
                    all_tag_parents.setdefault(tag_parent.child_id, []).append(tag_parent.parent_id)
                    current_tag_ids.add(tag_parent.parent_id)
                current_tag_ids = current_tag_ids.difference(all_tag_ids)

            statement = select(Tag).where(Tag.id.in_(all_tag_ids))
            statement = statement.options(
                noload(Tag.parent_tags),
                selectinload(Tag.aliases),
                selectinload(Tag.category_exclusions),
                joinedload(Tag.color),
            )
            tags = session.scalars(statement).fetchall()
            for tag in tags:
                all_tags[tag.id] = tag
            for tag in all_tags.values():
                try:
                    # Sqlalchemy tracks this as a change to the parent_tags field
                    tag.parent_tags = {all_tags[p] for p in all_tag_parents.get(tag.id, [])}
                    # When calling session.add with this tag instance sqlalchemy will
                    # attempt to create TagParents that already exist.

                    state: InstanceState[Tag] = inspect(tag)
                    # Prevent sqlalchemy from thinking fields are different from what's committed
                    # committed_state contains original values for fields that have changed.
                    # empty when no fields have changed
                    state.committed_state.clear()
                except KeyError as e:
                    logger.error(
                        "[LIBRARY][get_tag_hierarchy] Tag referenced by TagParent does not exist!",
                        error=e,
                    )

        return all_tags

    def add_parent_tag(self, parent_id: int, child_id: int) -> bool:
        if parent_id == child_id:
            return False

        # open session and save as parent tag
        with Session(self.engine) as session:
            parent_tag = TagParent(
                parent_id=parent_id,
                child_id=child_id,
            )

            try:
                session.add(parent_tag)
                session.commit()
                return True
            except IntegrityError:
                session.rollback()
                logger.error("IntegrityError")
                return False

    def add_alias(self, name: str, tag_id: int) -> bool:
        with Session(self.engine) as session:
            if not name:
                logger.warning("[LIBRARY][add_alias] Alias value must not be empty")
                return False
            alias = TagAlias(
                name=name,
                tag_id=tag_id,
            )

            try:
                session.add(alias)
                session.commit()
                return True
            except IntegrityError:
                session.rollback()
                logger.error("IntegrityError")
                return False

    def remove_parent_tag(self, base_id: int, remove_tag_id: int) -> bool:
        with Session(self.engine) as session:
            p_id = base_id
            r_id = remove_tag_id
            remove = session.query(TagParent).filter_by(parent_id=p_id, child_id=r_id).one()
            session.delete(remove)
            session.commit()

        return True

    def update_tag(
        self,
        tag: Tag,
        parent_ids: list[int] | set[int] | None = None,
        aliases: Iterable[TagAlias] | None = None,
        exclusion_ids: list[int] | set[int] | None = None,
    ) -> None:
        """Edit a Tag in the Library."""
        self.add_tag(tag, parent_ids, aliases, exclusion_ids)

    def update_color(self, old_color_group: TagColorGroup, new_color_group: TagColorGroup) -> None:
        """Update a TagColorGroup in the Library. If it doesn't already exist, create it."""
        with Session(self.engine) as session:
            existing_color = session.scalar(
                select(TagColorGroup).where(
                    and_(
                        TagColorGroup.namespace == old_color_group.namespace,
                        TagColorGroup.slug == old_color_group.slug,
                    )
                )
            )
            if existing_color:
                update_color_stmt = (
                    update(TagColorGroup)
                    .where(
                        and_(
                            TagColorGroup.namespace == old_color_group.namespace,
                            TagColorGroup.slug == old_color_group.slug,
                        )
                    )
                    .values(
                        slug=new_color_group.slug,
                        namespace=new_color_group.namespace,
                        name=new_color_group.name,
                        primary=new_color_group.primary,
                        secondary=new_color_group.secondary,
                        color_border=new_color_group.color_border,
                    )
                )
                session.execute(update_color_stmt)
                session.flush()
                update_tags_stmt = (
                    update(Tag)
                    .where(
                        and_(
                            Tag.color_namespace == old_color_group.namespace,
                            Tag.color_slug == old_color_group.slug,
                        )
                    )
                    .values(
                        color_namespace=new_color_group.namespace,
                        color_slug=new_color_group.slug,
                    )
                )
                session.execute(update_tags_stmt)
                session.commit()
                return

        # "if not existing_color", out of the session context
        self.add_color(new_color_group)

    def update_aliases(self, tag: Tag, aliases: Iterable[TagAlias], session: Session) -> bool:
        """Update TagAliases for a given Tag."""
        unique_alias_names: set[str] = set()
        # Remove aliases that are no longer on the Tag
        try:
            old_aliases = session.scalars(select(TagAlias).where(TagAlias.tag_id == tag.id)).all()
            unique_alias_names = set([x.name for x in old_aliases])
            old_alias_ids: list[int] = [a.id for a in old_aliases]
            for old_alias in old_aliases:
                if old_alias.id not in [a.id for a in aliases] or not old_alias.name:
                    logger.warning(
                        "[Library] Deleting removed alias", id=old_alias.id, name=old_alias.name
                    )
                    session.delete(old_alias)
            session.commit()
        except IntegrityError as e:
            session.rollback()
            logger.error("[Library] Could not update aliases", error=e)
            return False

        # Update or Add aliases
        for alias in aliases:
            # Sanitize alias names
            alias.name = alias.name.strip()
            if not alias.name or alias.name in unique_alias_names:
                continue

            try:
                if alias.id in old_alias_ids:
                    stmt = update(TagAlias).where(TagAlias.id == alias.id).values(name=alias.name)
                    session.execute(stmt)
                else:
                    session.add(alias)
            except IntegrityError as e:
                session.rollback()
                logger.error("[Library] Could not update or add alias", error=e)
                return False

        session.commit()

        return True

    def update_parent_tags(self, tag: Tag, parent_ids: list[int] | set[int], session: Session):
        if tag.id in parent_ids:
            parent_ids.remove(tag.id)

        if tag.disambiguation_id not in parent_ids:
            tag.disambiguation_id = None

        # load all tag's parent tags to know which to remove
        prev_parent_tags = session.scalars(
            select(TagParent).where(TagParent.child_id == tag.id)
        ).all()

        for parent_tag in prev_parent_tags:
            if parent_tag.parent_id not in parent_ids:
                session.delete(parent_tag)
            else:
                # no change, remove from list
                parent_ids.remove(parent_tag.parent_id)

                # create remaining items
        for parent_id in parent_ids:
            # add new parent tag
            parent_tag = TagParent(
                parent_id=parent_id,
                child_id=tag.id,
            )
            session.add(parent_tag)

    def _update_category_exclusion(
        self, tag: Tag, exclusion_ids: list[int] | set[int], session: Session
    ):
        prev_exclusions = session.scalars(
            select(CategoryExclusion).where(CategoryExclusion.tag_id == tag.id)
        ).all()

        for exclusion in prev_exclusions:
            if exclusion.category_id not in exclusion_ids:
                session.delete(exclusion)
            else:
                exclusion_ids.remove(exclusion.category_id)

        for exclusion_id in exclusion_ids:
            exclusion = CategoryExclusion(tag_id=tag.id, category_id=exclusion_id)
            session.add(exclusion)

    def get_version(self, key: str) -> int:
        """Get a version value from the DB.

        Args:
            key(str): The key for the name of the version type to set.
        """
        with Session(self.engine) as session:
            version = session.scalar(select(Version).where(Version.key == key))
            if version is None:
                logger.info(f"[Library] Couldn't get version of type '{key}'")
                return 0
            return version.value

    def mirror_entry_fields(self, entries: list[Entry]) -> None:
        """Mirror fields among multiple Entry items."""
        all_fields: set[BaseField] = set()
        logger.info("[Library][mirror_fields]", all_fields=all_fields)

        # Track all fields across all entries
        for entry in entries:
            for field in entry.fields:
                all_fields.add(field)
            logger.info(
                "[Library][mirror_fields]", entry_id=entry.id, field_count_before=len(entry.fields)
            )

        # Apply all (remaining) fields to all entries, avoiding duplicates
        for entry in entries:
            for field in all_fields:
                if field not in entry.fields:
                    self.add_field_to_entries(entry_ids=entry.id, field=field)

    def merge_entries(self, from_entry: Entry, into_entry: Entry) -> bool:
        """Add fields, tags, and any missing cover to the target and delete the source."""
        success = False

        try:
            badges = {tag.id for tag in from_entry.tags | into_entry.tags}
            if TAG_ARCHIVED in badges and TAG_FAVORITE in badges:
                # A repair cannot silently choose a side or create a new double status.
                return False
            self.mirror_entry_fields([from_entry, into_entry])
            tag_ids = [tag.id for tag in from_entry.tags]
            self.add_tags_to_entries(into_entry.id, tag_ids)
            with Session(self.engine) as session:
                source_cover = (
                    select(Entry.custom_cover).where(Entry.id == from_entry.id).scalar_subquery()
                )
                session.execute(
                    update(Entry)
                    .where(Entry.id == into_entry.id, Entry.custom_cover.is_(None))
                    .values(custom_cover=source_cover)
                )
                session.execute(text("""
                    UPDATE OR IGNORE muse_members SET entry_id=:target WHERE entry_id=:source
                """), {"target":into_entry.id, "source":from_entry.id})
                source_is_new = (
                    select(Entry.is_new).where(Entry.id == from_entry.id).scalar_subquery()
                )
                session.execute(
                    update(Entry)
                    .where(Entry.id == into_entry.id, source_is_new.is_(True))
                    .values(is_new=True)
                )
                session.execute(delete(TagEntry).where(TagEntry.entry_id == from_entry.id))
                session.execute(delete(Entry).where(Entry.id == from_entry.id))
                session.commit()
            success = True
        except Exception as e:
            logger.error(
                "[Library][merge_entries] Could not merge entires",
                error=e,
                from_entry_id=from_entry.id,
                into_entry_id=into_entry.id,
            )

        return success

    @property
    def tag_color_groups(self) -> dict[str, list[TagColorGroup]]:
        """Return every TagColorGroup in the library."""
        with Session(self.engine) as session:
            color_groups: dict[str, list[TagColorGroup]] = {}
            results = session.scalars(select(TagColorGroup).order_by(asc(TagColorGroup.namespace)))
            for color in results:
                if not color_groups.get(color.namespace):
                    color_groups[color.namespace] = []
                color_groups[color.namespace].append(color)
                session.expunge(color)

            # Add empty namespaces that are available for use.
            empty_namespaces = session.scalars(
                select(Namespace)
                .where(Namespace.namespace.not_in(color_groups.keys()))
                .order_by(asc(Namespace.namespace))
            )
            for en in empty_namespaces:
                if not color_groups.get(en.namespace):
                    color_groups[en.namespace] = []
                session.expunge(en)

        return dict(
            sorted(
                color_groups.items(),
                key=lambda kv: self.get_namespace_name(kv[0]).lower(),
            )
        )

    @property
    def namespaces(self) -> list[Namespace]:
        """Return every Namespace in the library."""
        with Session(self.engine) as session:
            namespaces = session.scalars(select(Namespace).order_by(asc(Namespace.name)))
            return list(namespaces)

    def get_namespace_name(self, namespace: str) -> str:
        with Session(self.engine) as session:
            result = session.scalar(select(Namespace).where(Namespace.namespace == namespace))
            if result:
                session.expunge(result)

        return "" if not result else result.name
