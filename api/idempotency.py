"""Idempotency: Idempotency-Key + sha256(payload) stored with the response.

Semantics (ADR 0004, SQLite store for v1):
- same key + same payload hash -> replay the stored response, no model call,
  meta.replayed = true.
- same key + different payload hash -> idempotency_conflict (409).
- TTL 24h.

The store is a thin interface so the gateway-era Postgres swap is one adapter.
`payload_hash` and the SQLite store are real (T11); the endpoint wiring (replay /
409 / replayed:true) lands in T12.
"""

from __future__ import annotations

import hashlib
import logging
import os
import sqlite3
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from typing import Protocol

logger = logging.getLogger("extract.api")

# How often the serving path reclaims expired rows. Without it the file grows until the disk
# fills and readiness fails; lazy expiry on get() only ever removes a key that is asked for.
SWEEP_INTERVAL_S = 3600.0


def payload_hash(body: bytes) -> str:
    """Stable sha256 of the raw request body."""
    return hashlib.sha256(body).hexdigest()


@dataclass(frozen=True)
class StoredResponse:
    payload_sha256: str
    response_json: str
    status_code: int
    created_at_epoch: float


class EphemeralStoreError(RuntimeError):
    """The store file lives on the container's root filesystem, not on a persistent mount."""


class IdempotencyStore(Protocol):
    @property
    def store_id(self) -> str:
        """Stable identity of this store, so a client or probe can see two stores serving."""
        ...

    def get(self, key: str) -> StoredResponse | None: ...

    def put(self, key: str, stored: StoredResponse) -> None: ...

    def sweep(self) -> int:
        """Delete entries older than the TTL; return how many were removed."""
        ...

    def probe(self) -> None:
        """Raise unless the store can durably write right now (the readiness check)."""
        ...


class SqliteIdempotencyStore:
    """File-backed idempotency store (ADR 0004).

    One connection is opened per operation (so each request thread gets its own and
    sqlite's default same-thread check is satisfied), with a busy timeout so brief
    write contention waits rather than failing. Entries older than the TTL are treated
    as absent on read and removed; `sweep` reclaims them in bulk, once when the store opens
    and then from `put` at most every `sweep_interval_s`, so the serving path keeps the
    file bounded by one TTL of traffic.
    """

    def __init__(
        self,
        db_path: str,
        ttl_hours: int = 24,
        *,
        busy_timeout_s: float = 5.0,
        require_persistent_mount: bool = False,
        sweep_interval_s: float = SWEEP_INTERVAL_S,
    ) -> None:
        self._db_path = db_path
        self._ttl_hours = ttl_hours
        self._busy_timeout_s = busy_timeout_s
        self._require_persistent_mount = require_persistent_mount
        self._sweep_interval_s = sweep_interval_s
        self._sweep_lock = threading.Lock()
        self._store_id = self._init_db()
        self._last_sweep = time.monotonic()
        self._sweep_logged()

    @property
    def store_id(self) -> str:
        return self._store_id

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self._db_path, timeout=self._busy_timeout_s)

    def _init_db(self) -> str:
        with closing(self._connect()) as conn:
            # WAL lets readers proceed alongside a single writer under the request
            # threadpool (ADR 0004's concurrency rationale). It is a persistent property of
            # the db file, so enabling it once at init suffices; both journal modes are
            # ACID, so this is best-effort (a filesystem that rejects WAL still yields a
            # correct store, just with the default rollback journal).
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(
                "CREATE TABLE IF NOT EXISTS idempotency ("
                " key TEXT PRIMARY KEY,"
                " payload_sha256 TEXT NOT NULL,"
                " response_json TEXT NOT NULL,"
                " status_code INTEGER NOT NULL,"
                " created_at_epoch REAL NOT NULL)"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS readiness_probe ("
                " id INTEGER PRIMARY KEY CHECK (id = 1),"
                " probed_at_epoch REAL NOT NULL)"
            )
            # The store's identity is minted once and lives in the file, so it survives
            # restarts and redeploys onto the same disk, and a second disk (a second replica,
            # or a lost disk replaced by an empty one) shows up as a different id (ADR 0004).
            conn.execute(
                "CREATE TABLE IF NOT EXISTS store_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
            )
            conn.execute(
                "INSERT OR IGNORE INTO store_meta (key, value) VALUES ('store_id', ?)",
                (uuid.uuid4().hex,),
            )
            conn.commit()
            row = conn.execute("SELECT value FROM store_meta WHERE key = 'store_id'").fetchone()
        return str(row[0])

    def probe(self) -> None:
        if self._require_persistent_mount and _on_root_filesystem(self._db_path):
            raise EphemeralStoreError(
                f"{os.path.dirname(os.path.abspath(self._db_path))} is on the root filesystem,"
                " not a persistent mount"
            )
        # A real committed write, not a read: a read-only mount, a root-owned disk or a full
        # volume all still serve SELECTs, and only a write proves keyed requests can be stored.
        # One fixed row, so probing never grows the file.
        with closing(self._connect()) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO readiness_probe (id, probed_at_epoch) VALUES (1, ?)",
                (time.time(),),
            )
            conn.commit()

    def get(self, key: str) -> StoredResponse | None:
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT payload_sha256, response_json, status_code, created_at_epoch"
                " FROM idempotency WHERE key = ?",
                (key,),
            ).fetchone()
        if row is None:
            return None
        stored = StoredResponse(
            payload_sha256=str(row[0]),
            response_json=str(row[1]),
            status_code=int(row[2]),
            created_at_epoch=float(row[3]),
        )
        if self._is_expired(stored):
            # An expired hit is no hit: drop it so a stale response is never replayed. Scope
            # the delete to the exact row we read (by timestamp), so if a fresh put replaced
            # it between this SELECT and the DELETE, the fresh row is preserved.
            self._delete_expired(key, stored.created_at_epoch)
            return None
        return stored

    def put(self, key: str, stored: StoredResponse) -> None:
        # First-writer-wins (INSERT OR IGNORE): once a response is stored for a key it is the
        # canonical one and a later put (e.g. a thread race where two callers both miss
        # get()) is a no-op, not an overwrite. This keeps the stored response stable, which
        # is what replay and the same-key-different-hash 409 (T12) rely on.
        with closing(self._connect()) as conn:
            conn.execute(
                "INSERT OR IGNORE INTO idempotency"
                " (key, payload_sha256, response_json, status_code, created_at_epoch)"
                " VALUES (?, ?, ?, ?, ?)",
                (
                    key,
                    stored.payload_sha256,
                    stored.response_json,
                    stored.status_code,
                    stored.created_at_epoch,
                ),
            )
            conn.commit()
        self._sweep_if_due()

    def _sweep_if_due(self) -> None:
        # One sweeper at a time, and none at all until the interval has passed: a non-blocking
        # acquire means a concurrent put never waits on another thread's sweep.
        if time.monotonic() - self._last_sweep < self._sweep_interval_s:
            return
        if not self._sweep_lock.acquire(blocking=False):
            return
        try:
            if time.monotonic() - self._last_sweep >= self._sweep_interval_s:
                self._last_sweep = time.monotonic()
                self._sweep_logged()
        finally:
            self._sweep_lock.release()

    def _sweep_logged(self) -> None:
        # Cleanup, not the request's work: by now the response is committed (or the store just
        # opened), so a failed sweep is logged loudly and retried at the next interval rather
        # than turning a paid, stored extraction into a 500. A store that cannot write at all
        # still fails its own writes and the readiness probe.
        try:
            self.sweep()
        except sqlite3.Error as exc:
            logger.error("idempotency sweep failed: %s: %s", type(exc).__name__, exc)

    def sweep(self) -> int:
        cutoff = time.time() - self._ttl_seconds()
        with closing(self._connect()) as conn:
            cur = conn.execute("DELETE FROM idempotency WHERE created_at_epoch < ?", (cutoff,))
            conn.commit()
            return cur.rowcount

    def _ttl_seconds(self) -> float:
        return self._ttl_hours * 3600.0

    def _is_expired(self, stored: StoredResponse) -> bool:
        return (time.time() - stored.created_at_epoch) > self._ttl_seconds()

    def _delete_expired(self, key: str, created_at_epoch: float) -> None:
        # Delete only the exact (key, created_at) row we read as expired. The stored epoch
        # is the same double we read back, so the equality match is exact; a fresher row
        # for the same key has a different epoch and is left untouched.
        with closing(self._connect()) as conn:
            conn.execute(
                "DELETE FROM idempotency WHERE key = ? AND created_at_epoch = ?",
                (key, created_at_epoch),
            )
            conn.commit()


class KeyLocks:
    """One lock per in-flight Idempotency-Key, so a concurrent duplicate waits for the first.

    The service runs one process on one store (one replica, and the image pins
    `--workers 1`), so an in-process lock is the whole reservation: the first request for a
    key extracts while a concurrent same-key request waits, then reads the stored result and
    replays it (or gets 409 for a different payload). If the first request fails, nothing was
    stored and the waiter runs its own extraction. Entries are dropped when no request holds
    or waits on the key, so the map stays bounded by the requests in flight.
    """

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._locks: dict[str, tuple[threading.Lock, int]] = {}

    @contextmanager
    def hold(self, key: str) -> Iterator[None]:
        with self._guard:
            lock, users = self._locks.get(key, (threading.Lock(), 0))
            self._locks[key] = (lock, users + 1)
        try:
            with lock:
                yield
        finally:
            with self._guard:
                lock, users = self._locks[key]
                if users == 1:
                    del self._locks[key]
                else:
                    self._locks[key] = (lock, users - 1)

    def __len__(self) -> int:
        with self._guard:
            return len(self._locks)


def _on_root_filesystem(db_path: str) -> bool:
    """True when the store's directory shares a device with `/`, i.e. no disk is mounted there.

    On a container platform the root filesystem is the image's writable layer, discarded on
    every deploy, and each replica gets its own. A disk or volume mounted for the store is a
    different device. Requiring that turns "forgot the disk" into a failed readiness check,
    and because Render and Railway both refuse to add instances while a disk or volume is
    attached, it also keeps the service on exactly one store (ADR 0004).
    """
    directory = os.path.dirname(os.path.abspath(db_path))
    root = os.path.abspath(os.sep)
    return os.stat(directory).st_dev == os.stat(root).st_dev
