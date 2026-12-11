"""Executor dead-letter store for tool outcomes the controller may have missed.

A call costs one small acceptance marker, committed without fsync (WAL with
synchronous=NORMAL), so a reconnecting or restarted executor never reports an
accepted call as unknown, which the controller would treat as never run and
replay. Results are stored only when their delivery may have failed. An
acknowledgement deletes a stored result, stored results expire after a day and
markers after a week. This is not a second tool audit store.
"""

from __future__ import annotations

import asyncio
import functools
import hashlib
import json
import logging
import os
import sqlite3
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)
_RESULT_TTL_SECONDS = 24 * 3600
_MARKER_TTL_SECONDS = 7 * 24 * 3600
_SWEEP_INTERVAL_SECONDS = 3600.0
MAX_STORED_RESULT_BYTES = 16 * 1024 * 1024
# The previous journal, which stored every result until acknowledged.
_LEGACY_JOURNAL_NAME = "calls.sqlite3"


class CallJournal:
    """Acceptance markers plus a bounded dead-letter store for undelivered results.

    All SQLite work runs on one journal thread over one connection, so journal
    operations never contend with each other or occupy the shared thread pool.
    """

    def __init__(self, path: Path, *, max_bytes: int = 256 * 1024 * 1024) -> None:
        self.path = path
        self.max_bytes = max_bytes
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="call-journal")
        # Used only on the journal thread.
        self._db: sqlite3.Connection | None = None
        self._sweep_due = 0.0
        # The process accepting calls; its unacknowledged markers never expire.
        self._instance_id = ""

    @classmethod
    def from_environment(cls, path: Path) -> CallJournal:
        """Build the journal at its default size cap."""
        return cls(path)

    async def _run[T](self, operation: Callable[..., T], *args: Any) -> T:
        if time.monotonic() >= self._sweep_due:
            # Queued ahead of this operation on the journal thread, not awaited.
            self._sweep_due = time.monotonic() + _SWEEP_INTERVAL_SECONDS
            self._executor.submit(self._sweep_in_background, self._instance_id)
        return await asyncio.get_running_loop().run_in_executor(
            self._executor, functools.partial(self._call, operation, *args)
        )

    def _call[T](self, operation: Callable[..., T], *args: Any) -> T:
        try:
            return operation(self._connection(), *args)
        except sqlite3.Error:
            # A broken connection is reopened by the next operation.
            if self._db is not None:
                self._db.close()
                self._db = None
            raise

    def _connection(self) -> sqlite3.Connection:
        if self._db is not None:
            return self._db
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if self.path.is_symlink():
            raise OSError("Executor receipt journal must not be a symlink")
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
        os.close(fd)
        if os.name == "posix":
            self.path.chmod(0o600)
        db = sqlite3.connect(self.path, timeout=5, check_same_thread=False)
        try:
            db.row_factory = sqlite3.Row
            # auto_vacuum only takes effect before the first table is created.
            db.execute("PRAGMA auto_vacuum=INCREMENTAL")
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA synchronous=NORMAL")
            with db:
                db.execute(
                    "CREATE TABLE IF NOT EXISTS calls (call_id TEXT PRIMARY KEY, "
                    "digest TEXT NOT NULL, instance_id TEXT NOT NULL, scope TEXT NOT NULL, "
                    "created_at REAL NOT NULL, acknowledged INTEGER NOT NULL DEFAULT 0, "
                    "result TEXT, stored_at REAL, legacy_imported INTEGER NOT NULL DEFAULT 0)"
                )
                db.execute("BEGIN IMMEDIATE")
                if "legacy_imported" not in {
                    row["name"] for row in db.execute("PRAGMA table_info(calls)")
                }:
                    db.execute(
                        "ALTER TABLE calls ADD COLUMN legacy_imported INTEGER NOT NULL DEFAULT 0"
                    )
                db.execute(
                    "CREATE TABLE IF NOT EXISTS legacy_receipts_imported ("
                    "id TEXT PRIMARY KEY, digest TEXT NOT NULL)"
                )
                db.execute("CREATE INDEX IF NOT EXISTS calls_created ON calls(created_at)")
                db.execute(
                    "CREATE INDEX IF NOT EXISTS calls_stored ON calls(stored_at) "
                    "WHERE stored_at IS NOT NULL"
                )
            self._import_legacy_receipts(db)
            self._sweep(db, self._instance_id)
        except BaseException:
            db.close()
            raise
        self._db = db
        return db

    def _import_legacy_receipts(self, db: sqlite3.Connection) -> None:
        """Migrate the 0.22.2 journal without losing evidence needed for settlement."""
        legacy = self.path.with_name(_LEGACY_JOURNAL_NAME)
        if legacy == self.path:
            return
        if legacy.is_symlink():
            raise OSError("Legacy executor receipt journal must not be a symlink")
        if not legacy.exists():
            return
        # A committed marker makes a retry after interrupted file cleanup safe.
        db.execute("PRAGMA synchronous=FULL")
        try:
            db.execute("ATTACH DATABASE ? AS legacy", (str(legacy),))
            try:
                with db:
                    db.execute("BEGIN IMMEDIATE")
                    if db.execute("PRAGMA legacy.integrity_check(1)").fetchone()[0] != "ok":
                        raise sqlite3.DatabaseError(
                            "Legacy executor journal failed integrity check"
                        )
                    # Check the full 0.22.2 receipt schema before retiring the source.
                    db.execute("SELECT settled_at FROM legacy.receipts LIMIT 0")
                    identities = db.execute("SELECT id FROM legacy.identity LIMIT 2").fetchall()
                    source_id = identities[0]["id"] if len(identities) == 1 else None
                    if not isinstance(source_id, str) or not source_id:
                        raise sqlite3.DatabaseError(
                            "Legacy executor journal has no unique identity"
                        )
                    source_digest = self._legacy_receipt_digest(db)
                    imported = db.execute(
                        "SELECT digest FROM legacy_receipts_imported WHERE id=?", (source_id,)
                    ).fetchone()
                    if imported is not None and imported["digest"] != source_digest:
                        raise sqlite3.DatabaseError("Legacy executor journal changed after import")
                    if imported is None:
                        # A missing table/column or a conflicting call aborts the
                        # entire copy. Never silently omit evidence.
                        now = time.time()
                        db.execute(
                            "INSERT INTO calls("
                            "call_id,digest,instance_id,scope,created_at,acknowledged,result,"
                            "stored_at,legacy_imported) "
                            "SELECT call_id,digest,instance_id,scope,?,acknowledged,"
                            "CASE WHEN acknowledged=0 THEN result END,"
                            "CASE WHEN acknowledged=0 AND result IS NOT NULL THEN ? END,1 "
                            "FROM legacy.receipts",
                            (now, now),
                        )
                        db.execute(
                            "INSERT INTO legacy_receipts_imported(id,digest) VALUES (?,?)",
                            (source_id, source_digest),
                        )
            finally:
                db.execute("DETACH DATABASE legacy")
            if db.execute("PRAGMA wal_checkpoint(FULL)").fetchone()[0]:
                raise sqlite3.OperationalError("Executor receipt journal checkpoint incomplete")
        finally:
            db.execute("PRAGMA synchronous=NORMAL")
        for suffix in ("", "-journal", "-wal", "-shm"):
            legacy.with_name(legacy.name + suffix).unlink(missing_ok=True)

    @staticmethod
    def _legacy_receipt_digest(db: sqlite3.Connection) -> str:
        # Bind retry cleanup to the migrated evidence, not just the file name.
        # Stream the rows without loading already-settled payloads.
        digest = hashlib.sha256()
        for row in db.execute(
            "SELECT call_id,digest,instance_id,scope,acknowledged,"
            "CASE WHEN acknowledged=0 THEN result END AS pending_result "
            "FROM legacy.receipts ORDER BY call_id"
        ):
            try:
                scope = json.loads(row["scope"])
                payload = row["pending_result"]
                if (
                    any(
                        not isinstance(row[key], str) or not row[key]
                        for key in ("call_id", "digest", "instance_id", "scope")
                    )
                    or row["acknowledged"] not in (0, 1)
                    or not isinstance(scope, dict)
                    or (payload is not None and not isinstance(json.loads(payload), dict))
                ):
                    raise ValueError("Invalid legacy receipt")
                digest.update(json.dumps(tuple(row), separators=(",", ":")).encode())
            except (TypeError, ValueError, RecursionError) as exc:
                raise sqlite3.DatabaseError("Invalid legacy executor receipt data") from exc
        return digest.hexdigest()

    def _sweep(self, db: sqlite3.Connection, instance_id: str) -> None:
        now = time.time()
        with db:
            # A call this process accepted may still be running, so its marker
            # stays until it is acknowledged or the process is gone.
            db.execute(
                "DELETE FROM calls WHERE created_at < ? AND (instance_id != ? OR acknowledged)",
                (now - _MARKER_TTL_SECONDS, instance_id),
            )
            db.execute(
                "UPDATE calls SET result=NULL,stored_at=NULL WHERE stored_at < ?",
                (now - _RESULT_TTL_SECONDS,),
            )
        # Each result row of the pragma frees one page.
        db.execute("PRAGMA incremental_vacuum").fetchall()
        self._sweep_due = time.monotonic() + _SWEEP_INTERVAL_SECONDS

    def _sweep_in_background(self, instance_id: str) -> None:
        try:
            self._call(self._sweep, instance_id)
        except (OSError, sqlite3.Error) as exc:
            logger.warning("Executor receipt sweep failed error_type=%s", type(exc).__name__)

    @staticmethod
    def _identity(params: dict[str, Any]) -> tuple[str, str]:
        metadata = params.get("runtime_metadata") or {}
        scope = json.dumps(
            {
                "execution_scope_id": params.get("execution_scope_id"),
                "session_id": metadata.get("session_id"),
                "turn_id": metadata.get("turn_id"),
            },
            sort_keys=True,
        )
        execution = {
            "scope": scope,
            "tool_name": params.get("tool_name"),
            "arguments": params.get("arguments"),
        }
        digest = hashlib.sha256(
            json.dumps(execution, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        return digest, scope

    async def accept(self, params: dict[str, Any], instance_id: str) -> bool:
        """Return true only for the first admission of this call identity."""
        self._instance_id = instance_id
        return await self._run(self._accept, params, instance_id)

    def _accept(self, db: sqlite3.Connection, params: dict[str, Any], instance_id: str) -> bool:
        digest, scope = self._identity(params)
        with db:
            inserted = db.execute(
                "INSERT OR IGNORE INTO calls(call_id,digest,instance_id,scope,created_at) "
                "VALUES (?,?,?,?,?)",
                (params["call_id"], digest, instance_id, scope, time.time()),
            ).rowcount
        if inserted:
            return True
        prior = db.execute(
            "SELECT digest FROM calls WHERE call_id=?", (params["call_id"],)
        ).fetchone()
        if prior["digest"] != digest:
            raise ValueError("Conflicting executor call identity")
        return False

    async def complete(
        self,
        call_id: str,
        result: dict[str, Any],
        *,
        params: dict[str, Any] | None = None,
        instance_id: str | None = None,
    ) -> None:
        """Store a result whose delivery may have failed, until acknowledged."""
        try:
            await self._run(self._complete, call_id, result, params, instance_id)
        except (OSError, ValueError, sqlite3.Error) as exc:
            logger.error(
                "Executor receipt failed call_id=%s operation=complete error_type=%s",
                call_id,
                type(exc).__name__,
            )
            raise

    def _complete(
        self,
        db: sqlite3.Connection,
        call_id: str,
        result: dict[str, Any],
        params: dict[str, Any] | None,
        instance_id: str | None,
    ) -> None:
        encoded = json.dumps(result, separators=(",", ":"))
        size = len(encoded.encode())
        with db:
            prior = db.execute("SELECT * FROM calls WHERE call_id=?", (call_id,)).fetchone()
            if prior is None:
                raise ValueError("Executor result has no committed acceptance")
            if (instance_id is not None and prior["instance_id"] != instance_id) or (
                params is not None and prior["digest"] != self._identity(params)[0]
            ):
                raise ValueError("Terminal receipt does not belong to the accepting execution")
            if prior["acknowledged"]:
                return
            if prior["result"] is not None:
                if prior["result"] != encoded:
                    raise ValueError("Conflicting terminal executor receipt")
                return
            if size > MAX_STORED_RESULT_BYTES or not self._make_room(db, size):
                logger.warning(
                    "Executor result too large to keep call_id=%s bytes=%d", call_id, size
                )
                return
            db.execute(
                "UPDATE calls SET result=?,stored_at=? WHERE call_id=?",
                (encoded, time.time(), call_id),
            )

    def _make_room(self, db: sqlite3.Connection, size: int) -> bool:
        """Evict the oldest stored results until the file fits within its cap."""
        while True:
            pages, free, page_size = (
                db.execute(f"PRAGMA {name}").fetchone()[0]
                for name in ("page_count", "freelist_count", "page_size")
            )
            if (pages - free) * page_size + size <= self.max_bytes:
                return True
            evicted = db.execute(
                "UPDATE calls SET result=NULL,stored_at=NULL WHERE call_id IN ("
                "SELECT call_id FROM calls WHERE stored_at IS NOT NULL AND legacy_imported=0 "
                "ORDER BY stored_at LIMIT 1)"
            ).rowcount
            if not evicted:
                return False

    async def fetch(
        self,
        call_id: str,
        instance_id: str,
        *,
        scope: dict[str, Any] | None = None,
        require_scope: bool = False,
    ) -> dict[str, Any] | None:
        """Report a call's journal evidence; ``None`` when it was never accepted here."""
        try:
            return await self._run(self._fetch, call_id, instance_id, scope, require_scope)
        except (OSError, ValueError, sqlite3.Error) as exc:
            logger.error(
                "Executor receipt failed call_id=%s operation=fetch error_type=%s",
                call_id,
                type(exc).__name__,
            )
            raise

    def _fetch(
        self,
        db: sqlite3.Connection,
        call_id: str,
        instance_id: str,
        scope: dict[str, Any] | None,
        require_scope: bool,
    ) -> dict[str, Any] | None:
        row = db.execute("SELECT * FROM calls WHERE call_id=?", (call_id,)).fetchone()
        if row is None:
            return None
        if require_scope and not self._matches_scope(row["scope"], scope):
            return {
                "call_id": call_id,
                "executor_instance_id": instance_id,
                "state": "indeterminate",
            }
        report: dict[str, Any] = {
            "call_id": call_id,
            "executor_instance_id": instance_id,
            "accepted_executor_instance_id": row["instance_id"],
            "durable_receipt": True,
            "state": (
                "terminal"
                if row["result"] is not None
                else "terminal_result_unavailable"
                if row["acknowledged"]
                else "indeterminate"
            ),
        }
        if row["result"] is not None:
            report["result"] = json.loads(row["result"])
        return report

    @staticmethod
    def _matches_scope(stored: str, scope: dict[str, Any] | None) -> bool:
        if not scope:
            return False
        expected = json.loads(stored)
        return all(
            isinstance(scope.get(key), str) and bool(scope[key]) and scope[key] == expected.get(key)
            for key in ("session_id", "turn_id")
        )

    async def acknowledge(
        self,
        call_id: str,
        *,
        scope: dict[str, Any] | None = None,
        require_scope: bool = False,
    ) -> bool:
        """Record canonical settlement and delete the call's stored result."""
        return await self._run(self._acknowledge, call_id, scope, require_scope)

    def _acknowledge(
        self,
        db: sqlite3.Connection,
        call_id: str,
        scope: dict[str, Any] | None,
        require_scope: bool,
    ) -> bool:
        row = db.execute(
            "SELECT scope, legacy_imported, acknowledged, result IS NOT NULL AS has_result "
            "FROM calls WHERE call_id=?",
            (call_id,),
        ).fetchone()
        if row is None or (require_scope and not self._matches_scope(row["scope"], scope)):
            return False
        if row["legacy_imported"] and not row["acknowledged"] and not row["has_result"]:
            return False
        with db:
            db.execute(
                "UPDATE calls SET acknowledged=1,result=NULL,stored_at=NULL WHERE call_id=?",
                (call_id,),
            )
        return True
