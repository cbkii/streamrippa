"""Wrapper over a database that stores item IDs."""

import csv
import json
import logging
import os
import sqlite3
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import ClassVar, Final

logger = logging.getLogger("streamrip")


@dataclass
class SessionStats:
    """Counters for one rip session, used for the final summary."""

    succeeded: int = 0
    failed: int = 0
    skipped: int = 0
    retried: int = 0
    validation_failures: int = 0


class DatabaseInterface(ABC):
    @abstractmethod
    def create(self):
        pass

    @abstractmethod
    def contains(self, **items) -> bool:
        pass

    @abstractmethod
    def add(self, kvs) -> bool:
        """Insert a row and report dedupe status.

        Returns:
            True when the INSERT succeeded (new row), False when it failed due to
            ``sqlite3.IntegrityError`` (duplicate row).
        """
        pass

    @abstractmethod
    def remove(self, kvs):
        pass

    @abstractmethod
    def all(self) -> list:
        pass


class Dummy(DatabaseInterface):
    """This exists as a mock to use in case databases are disabled."""

    def create(self):
        pass

    def contains(self, **_):
        return False

    def add(self, *_):
        """Pretend insert succeeded for disabled-db/test paths.

        Returns:
            True when the INSERT succeeded (new row), False when it failed due to
            ``sqlite3.IntegrityError`` (duplicate row).
        """
        return True

    def remove(self, *_, **__):
        pass

    def all(self):
        return []


class DatabaseBase(DatabaseInterface):
    """A wrapper for an sqlite database."""

    structure: dict
    name: str

    def __init__(self, path: str):
        """Create a Database instance.

        :param path: Path to the database file.
        """
        assert self.structure != {}
        assert self.name
        assert path

        self.path = path

        if not os.path.exists(self.path):
            self.create()

    def create(self):
        """Create a database."""
        with sqlite3.connect(self.path) as conn:
            params = ", ".join(
                f"{key} {' '.join(map(str.upper, props))} NOT NULL"
                for key, props in self.structure.items()
            )
            command = f"CREATE TABLE {self.name} ({params})"

            logger.debug("executing %s", command)

            conn.execute(command)

    def keys(self):
        """Get the column names of the table."""
        return self.structure.keys()

    def contains(self, **items) -> bool:
        """Check whether items matches an entry in the table.

        :param items: a dict of column-name + expected value
        :rtype: bool
        """
        allowed_keys = set(self.structure.keys())
        assert all(
            key in allowed_keys for key in items.keys()
        ), f"Invalid key. Valid keys: {allowed_keys}"

        items = {k: str(v) for k, v in items.items()}

        with sqlite3.connect(self.path) as conn:
            conditions = " AND ".join(f"{key}=?" for key in items.keys())
            command = f"SELECT EXISTS(SELECT 1 FROM {self.name} WHERE {conditions})"

            logger.debug("Executing %s", command)

            return bool(conn.execute(command, tuple(items.values())).fetchone()[0])

    def add(self, items: tuple[str]) -> bool:
        """Add a row to the table.

        :param items: Column-name + value. Values must be provided for all cols.
        :type items: Tuple[str]
        :returns: ``True`` when INSERT succeeded (new row), ``False`` when
            INSERT hit ``sqlite3.IntegrityError`` (duplicate row).
        """
        assert len(items) == len(self.structure)

        params = ", ".join(self.structure.keys())
        question_marks = ", ".join("?" for _ in items)
        command = f"INSERT INTO {self.name} ({params}) VALUES ({question_marks})"

        logger.debug("Executing %s", command)
        logger.debug("Items to add: %s", items)

        with sqlite3.connect(self.path) as conn:
            try:
                conn.execute(command, tuple(items))
                return True
            except sqlite3.IntegrityError:
                return False

    def remove(self, **items):
        """Remove items from a table.

        Warning: NOT TESTED!

        :param items:
        """
        conditions = " AND ".join(f"{key}=?" for key in items.keys())
        command = f"DELETE FROM {self.name} WHERE {conditions}"

        with sqlite3.connect(self.path) as conn:
            logger.debug(command)
            conn.execute(command, tuple(items.values()))

    def all(self):
        """Iterate through the rows of the table."""
        with sqlite3.connect(self.path) as conn:
            return list(conn.execute(f"SELECT * FROM {self.name}"))

    def reset(self):
        """Delete the database file."""
        try:
            os.remove(self.path)
        except FileNotFoundError:
            pass


class Downloads(DatabaseBase):
    """A table that stores the downloaded IDs."""

    name = "downloads"
    structure: Final[dict] = {
        "id": ["text", "unique"],
    }


class Failed(DatabaseBase):
    """A table that stores information about failed downloads.

    The composite unique key ``(source, media_type, id)`` prevents false
    collisions where different sources or media types share the same ID string.
    """

    name = "failed_downloads"
    structure: Final[dict] = {
        "source": ["text"],
        "media_type": ["text"],
        "id": ["text"],
    }

    def create(self):
        """Create the failed_downloads table with a composite unique constraint."""
        with sqlite3.connect(self.path) as conn:
            conn.execute(
                f"CREATE TABLE {self.name} "
                "(source TEXT NOT NULL, media_type TEXT NOT NULL, id TEXT NOT NULL, "
                "UNIQUE(source, media_type, id))"
            )


class FailedTrackLog:
    """Human-readable CSV log for failed downloads.

    Writes one row per failed track with timestamp, source, media type, ID,
    title, artist, and the error message so users can audit and retry as needed.
    """

    FIELDNAMES: ClassVar[list[str]] = [
        "timestamp",
        "source",
        "media_type",
        "id",
        "title",
        "artist",
        "error",
    ]

    def __init__(self, path: str):
        self.path = path
        self._has_entries = False
        if not os.path.exists(path):
            with open(path, "w", newline="", encoding="utf-8") as f:
                writer = csv.DictWriter(f, fieldnames=self.FIELDNAMES)
                writer.writeheader()

    def log(
        self,
        source: str,
        media_type: str,
        id: str,
        title: str = "",
        artist: str = "",
        error: str = "",
    ):
        """Append a failed-download entry to the CSV log."""
        self._has_entries = True
        row = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "source": source,
            "media_type": media_type,
            "id": id,
            "title": title,
            "artist": artist,
            "error": error,
        }
        with open(self.path, "a", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=self.FIELDNAMES)
            writer.writerow(row)

    @property
    def has_entries(self) -> bool:
        """True if at least one entry was written in the current session."""
        return self._has_entries


class UnresolvedQueryLog:
    """Human-readable CSV log for CSV rows that could not be resolved to a
    provider track during Exportify CSV import.

    These rows were not downloadable by any service/quality combination.
    They are logged here for audit and future retry rather than stored in the
    provider-backed failed-downloads DB (which requires a stable provider ID).
    """

    FIELDNAMES: ClassVar[list[str]] = [
        "timestamp",
        "track_name",
        "artists",
        "album",
        "release_date",
        "isrc",
        "spotify_uri",
        "primary_source",
        "fallback_source",
        "primary_candidate_id",
        "fallback_candidate_id",
        "reason",
        "row_index",
        "source_row_index",
        "original_position",
        "duration_ms",
        "session_country",
        "query_strategy",
        "attempted_query",
        "attempt_trace",
        "primary_confidence",
        "fallback_confidence",
        "primary_margin",
        "fallback_margin",
        "primary_reject_1",
        "primary_reject_2",
        "fallback_reject_1",
        "fallback_reject_2",
        "override_primary_source",
        "override_primary_candidate_id",
        "override_fallback_source",
        "override_fallback_candidate_id",
    ]

    def __init__(self, path: str):
        """
        Initialize the unresolved-query CSV log for the given path.

        If the file does not exist, create it and write the expected header. If the file exists, read and validate its header against FIELDNAMES; when the header is empty or differs, rotate the existing file to a UTC timestamped `.bak`, emit a warning, and create a new file with the correct header. Initializes the session entry flag to False.

        Parameters:
            path (str): Filesystem path to the unresolved-query CSV file.
        """
        self.path = path
        self._has_entries = False
        if not os.path.exists(path):
            self._write_header()
            return

        with open(path, "r", newline="", encoding="utf-8-sig") as f:
            reader = csv.reader(f)
            try:
                header = next(reader)
            except StopIteration:
                header = []

        if header != self.FIELDNAMES:
            timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            backup_path = f"{path}.{timestamp}.bak"
            os.replace(path, backup_path)
            logger.warning(
                "Detected unresolved-log header mismatch; rotated old log to %s",
                backup_path,
            )
            self._write_header()

    def _write_header(self) -> None:
        """
        Write the CSV header to self.path, creating or overwriting the file.

        Opens the file with UTF-8 encoding and platform-neutral newlines, then writes a header row using FIELDNAMES.
        """
        with open(self.path, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=self.FIELDNAMES)
            writer.writeheader()

    def log(
        self,
        track_name: str,
        artists: str,
        album: str,
        release_date: str,
        isrc: str,
        spotify_uri: str,
        primary_source: str,
        fallback_source: str,
        reason: str,
        row_index: int,
        source_row_index: int | None = None,
        original_position: int | None = None,
        duration_ms: int | None = None,
        primary_candidate_id: str = "",
        fallback_candidate_id: str = "",
        session_country: str = "",
        query_strategy: str = "",
        attempted_query: str = "",
        attempt_trace: str = "",
        primary_confidence: str = "",
        fallback_confidence: str = "",
        primary_margin: str = "",
        fallback_margin: str = "",
        primary_reject_1: str = "",
        primary_reject_2: str = "",
        fallback_reject_1: str = "",
        fallback_reject_2: str = "",
        override_primary_source: str = "",
        override_primary_candidate_id: str = "",
        override_fallback_source: str = "",
        override_fallback_candidate_id: str = "",
    ):
        """
        Append a timestamped unresolved-query row to the CSV log file.

        Parameters:
            track_name (str): Track title from the CSV row.
            artists (str): Artist(s) string from the CSV row.
            album (str): Album name from the CSV row.
            release_date (str): Release date string from the CSV row.
            isrc (str): ISRC identifier if present.
            spotify_uri (str): Original Spotify URI if present.
            primary_source (str): Primary provider/source attempted.
            fallback_source (str): Fallback provider/source attempted.
            reason (str): Short explanation why the row could not be resolved.
            row_index (int): Index or line number of the CSV row being logged.
            primary_candidate_id (str): Candidate ID returned by the primary source, if any.
            fallback_candidate_id (str): Candidate ID returned by the fallback source, if any.
            session_country (str): Session country code used for the attempt, if any.
            query_strategy (str): Strategy label used to build the attempted query.
            attempted_query (str): The actual query string that was attempted.
            attempt_trace (str): Debug/trace information describing attempt steps or failures.
        """
        self._has_entries = True
        row = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "track_name": track_name,
            "artists": artists,
            "album": album,
            "release_date": release_date,
            "isrc": isrc,
            "spotify_uri": spotify_uri,
            "primary_source": primary_source,
            "fallback_source": fallback_source,
            "primary_candidate_id": primary_candidate_id,
            "fallback_candidate_id": fallback_candidate_id,
            "reason": reason,
            "row_index": row_index,
            "source_row_index": (
                row_index if source_row_index is None else source_row_index
            ),
            "original_position": (
                original_position if original_position is not None else ""
            ),
            "duration_ms": duration_ms if duration_ms is not None else "",
            "session_country": session_country,
            "query_strategy": query_strategy,
            "attempted_query": attempted_query,
            "attempt_trace": attempt_trace,
            "primary_confidence": primary_confidence,
            "fallback_confidence": fallback_confidence,
            "primary_margin": primary_margin,
            "fallback_margin": fallback_margin,
            "primary_reject_1": primary_reject_1,
            "primary_reject_2": primary_reject_2,
            "fallback_reject_1": fallback_reject_1,
            "fallback_reject_2": fallback_reject_2,
            "override_primary_source": override_primary_source,
            "override_primary_candidate_id": override_primary_candidate_id,
            "override_fallback_source": override_fallback_source,
            "override_fallback_candidate_id": override_fallback_candidate_id,
        }
        with open(self.path, "a", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=self.FIELDNAMES)
            writer.writerow(row)

    @property
    def has_entries(self) -> bool:
        """True if at least one entry was written in the current session."""
        return self._has_entries


def _telemetry_json_default(value):
    """JSON encoding for read-only mappings and sets found in resolver explanations."""
    from collections.abc import Mapping, Set
    if isinstance(value, Mapping):
        return dict(value)
    if isinstance(value, Set):
        return sorted(value, key=str)
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


class CsvResolverTelemetryLog:
    """Append-only JSONL telemetry log for CSV resolver scoring outcomes."""

    def __init__(self, path: str):
        self.path = path
        self._enabled = bool(path)

    @property
    def enabled(self) -> bool:
        return self._enabled

    def log(self, payload: dict) -> None:
        if not self._enabled:
            return
        # Telemetry is diagnostic only: an unencodable value or a write error must
        # never fail track resolution (explanation signals are read-only mappings).
        try:
            line = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=_telemetry_json_default)
        except (TypeError, ValueError) as exc:
            logger.warning("Skipped unencodable CSV resolver telemetry record: %s", exc)
            return
        try:
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(line)
                f.write("\n")
        except OSError as exc:
            logger.warning("Failed to write CSV resolver telemetry: %s", exc)


@dataclass(slots=True)
class Database:
    downloads: DatabaseInterface
    failed: DatabaseInterface
    failed_log: FailedTrackLog | None = field(default=None)
    unresolved_log: UnresolvedQueryLog | None = field(default=None)
    stats: SessionStats = field(default_factory=SessionStats)

    def downloaded(self, item_id: str, source: str | None = None) -> bool:
        """Check whether an item has been downloaded.

        When *source* is provided the check uses a source-prefixed key
        (``"source:id"``) so that Deezer ID 123 and Qobuz ID 123 are kept
        separate.  For backward compatibility a legacy plain-``id`` record
        is also accepted as a hit.
        """
        if source:
            source_key = f"{source}:{item_id}"
            if self.downloads.contains(id=source_key):
                return True
        return self.downloads.contains(id=item_id)

    def set_downloaded(
        self,
        item_id: str,
        source: str | None = None,
        *,
        count_stats: bool = True,
    ):
        """Record that an item has been downloaded.

        When *source* is provided the key written is ``"source:id"`` so
        that different sources with colliding numeric IDs do not interfere.
        """
        key = f"{source}:{item_id}" if source else item_id
        inserted = self.downloads.add((key,))
        if not count_stats:
            return
        if inserted is False:
            self.stats.skipped += 1
        else:
            self.stats.succeeded += 1

    def set_skipped(self):
        """Increment the skipped counter (track already downloaded or file exists)."""
        self.stats.skipped += 1

    def add_retry(self):
        """Increment the retry counter."""
        self.stats.retried += 1

    def get_failed_downloads(self) -> list[tuple[str, str, str]]:
        return self.failed.all()

    def set_failed(
        self,
        source: str,
        media_type: str,
        id: str,
        title: str = "",
        artist: str = "",
        error: str = "",
        is_validation_failure: bool = False,
    ):
        """Record a failed download in the SQLite database and, if configured,
        append a row to the human-readable CSV log."""
        inserted = self.failed.add((source, media_type, id))
        # Keep DB-backed failure stats deduped across retry/repair runs:
        # self.failed tracks unique (source, media_type, id) keys and
        # self.stats.failed should only advance on first insertion.
        # By contrast, the CSV audit log intentionally appends every attempt for
        # full traceability; that divergence is deliberate. validation_failures is
        # incremented unconditionally by design whenever is_validation_failure=True.
        if inserted is not False:
            self.stats.failed += 1
        if is_validation_failure:
            self.stats.validation_failures += 1
        if self.failed_log is not None:
            self.failed_log.log(
                source, media_type, id, title=title, artist=artist, error=error
            )

    def clear_failed(self, source: str, media_type: str, id: str):
        """Remove an item from the failed store after it has been successfully recovered.

        This keeps ``rip repair`` idempotent: once an item is successfully
        downloaded it is removed from the failed store so it is not re-queued
        on the next repair run.
        """
        self.failed.remove(source=source, media_type=media_type, id=id)
