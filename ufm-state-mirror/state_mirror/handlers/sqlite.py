#
# Copyright © 2009-2026 NVIDIA CORPORATION & AFFILIATES. ALL RIGHTS RESERVED.
#
# This software product is a proprietary product of Nvidia Corporation and its affiliates
# (the "Company") and all right, title, and interest in and to the software
# product, including all associated intellectual property rights, are and
# shall remain exclusively with the Company.
#
# This software product is governed by the End User License Agreement
# provided with the software product.
#

"""SQLite handler (HLD 5.3.4 / Phase 5): snapshot-only.

Take consistent snapshots with the SQLite online backup API. If a closed
WAL database cannot reopen on a read-only mount, first stage a checked,
standalone copy for SQLite. Mirror the whole DB as one blob,
only when the DB actually changed. This is the right fit for UFM's DBs, which
are small (gv.db is typically < 50 MiB) and comfortably under the backend's
object size limits.

There is no WAL-shipping: every cycle ships a full, consistent snapshot rather
than a base + incremental ``-wal`` segment (HLD 5.5). The handler never changes
a live DB's journal mode. Restore prepares plugin snapshots for read-only mounts.

Change detection: a counter-only poll would miss live writes on a WAL-mode DB,
because in WAL mode a write lands in ``-wal`` and does NOT bump the main DB
header's change counter until a checkpoint. ``signature()`` therefore combines
main DB identity, size, timestamps, header change counter, and the ``-wal``
file's size and mtime, so it detects both replacement and ordinary WAL writes.
"""

from __future__ import annotations

import fcntl
import logging
import os
import shutil
import sqlite3
import tempfile
import time
from contextlib import closing

from state_mirror import wire
from state_mirror.handlers.base import BaseHandler, MirrorResult, path_exists

log = logging.getLogger(__name__)

# SQLite DB header layout: the 4-byte big-endian file change counter lives at
# offset 24 (https://www.sqlite.org/fileformat.html#file_change_counter).
_CHANGE_COUNTER_OFFSET = 24
_CHANGE_COUNTER_SIZE = 4
_HEADER_MIN_SIZE = _CHANGE_COUNTER_OFFSET + _CHANGE_COUNTER_SIZE


class SqliteHandler(BaseHandler):
    # Wall-clock (seconds) of the most recent online-backup snapshot, surfaced as
    # state_mirror_snapshot_duration_seconds{db=...} for the Phase 5 / R2 gate
    # ("snapshot-duration headroom under load"). None when the last mirror() did
    # not take a snapshot (so a stale value is never re-published).
    last_snapshot_seconds: float | None = None
    # Signature of the DB the last time we shipped (or confirmed in-sync) it, so
    # mirror() can skip the expensive online-backup snapshot when nothing changed
    # -- the periodic full scan calls mirror() on every entry, and a counter-only
    # idle DB must not be re-snapshotted every cycle.
    _last_shipped_sig: tuple | None = None
    _last_shipped_hash: str | None = None

    # ---- change detection --------------------------------------------------
    @staticmethod
    def _wal_path(db_path: str) -> str:
        return db_path + "-wal"

    @staticmethod
    def read_change_counter(path: str) -> int:
        """Return the DB header change counter, using 0 only for absence/short data."""
        try:
            with open(path, "rb") as f:
                header = f.read(_HEADER_MIN_SIZE)
        except FileNotFoundError:
            return 0
        if len(header) < _HEADER_MIN_SIZE:
            return 0
        return int.from_bytes(header[_CHANGE_COUNTER_OFFSET:_HEADER_MIN_SIZE], "big")

    def signature(self) -> tuple[int, int, int, int, int, int, int, int]:
        """Fingerprint main DB and WAL metadata plus the header counter.

        Main-file identity, size and timestamps detect same-counter replacement;
        WAL size/mtime detects writes that have not advanced the main header.
        """
        cc = self.read_change_counter(self.entry.path)
        main = os.stat(self.entry.path)
        try:
            wal = os.stat(self._wal_path(self.entry.path))
        except FileNotFoundError:
            wal_size = -1
            wal_mtime_ns = -1
        else:
            wal_size = wal.st_size
            wal_mtime_ns = wal.st_mtime_ns
        return (
            cc,
            main.st_dev,
            main.st_ino,
            main.st_size,
            main.st_mtime_ns,
            main.st_ctime_ns,
            wal_size,
            wal_mtime_ns,
        )

    @staticmethod
    def integrity_check(path: str) -> None:
        """Run PRAGMA integrity_check; raise sqlite3.DatabaseError if not 'ok'."""
        with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=30.0)) as conn:
            SqliteHandler._check_integrity(conn, path)

    @staticmethod
    def _check_integrity(conn: sqlite3.Connection, path: str) -> None:
        row = conn.execute("PRAGMA integrity_check;").fetchone()
        result = row[0] if row else None
        if result != "ok":
            raise sqlite3.DatabaseError(f"integrity_check failed for {path}: {result!r}")

    # ---- snapshot (online backup) -----------------------------------------
    def _stage_closed_wal(self, target: str) -> bool:
        """Stage only a checkpointed WAL database with no journal files.

        A shared POSIX lock prevents another process obtaining SQLite's
        exclusive DB lock to delete a WAL or change journal mode. It does
        not stop WAL writes. Reject the copy if a writer opens a journal
        or a checkpoint or replacement changes the DB during the copy.
        """
        path = self.entry.path

        def has_journal() -> bool:
            return any(path_exists(path + suffix) for suffix in ("-wal", "-shm", "-journal"))

        with open(path, "rb") as source:
            # Keep this descriptor open throughout. Closing another descriptor
            # for the same inode here would release our process's POSIX locks.
            fcntl.lockf(source, fcntl.LOCK_SH | fcntl.LOCK_NB)
            before = os.fstat(source.fileno())
            header = source.read(20)
            # SQLite file format: write/read versions at offsets 18 and 19.
            if not header.startswith(b"SQLite format 3\0") or header[18:20] != b"\x02\x02":
                return False
            if has_journal():
                return False
            with open(target, "wb") as staged:
                staged.write(header)
                shutil.copyfileobj(source, staged)
            after = os.stat(path)
            return (
                os.path.samestat(before, after)
                and before.st_size == after.st_size
                and before.st_mtime_ns == after.st_mtime_ns
                and before.st_ctime_ns == after.st_ctime_ns
                and not has_journal()
            )

    def _backup(self, dst: sqlite3.Connection) -> None:
        uri = f"file:{self.entry.path}?mode=ro"
        try:
            with closing(sqlite3.connect(uri, uri=True, timeout=30.0)) as src:
                src.backup(dst)
        except sqlite3.OperationalError as exc:
            # The last writer can remove -wal and -shm. A read-only sidecar
            # cannot recreate them. Never use immutable=1 on a live database.
            # Python before 3.11 exposes only the SQLite error message.
            if getattr(exc, "sqlite_errorname", str(exc)) not in (
                "SQLITE_READONLY_DIRECTORY",
                "SQLITE_READONLY",
                "SQLITE_CANTOPEN",
                "attempt to write a readonly database",
                "unable to open database file",
            ):
                raise
            with tempfile.TemporaryDirectory(prefix="statemirror-wal-") as directory:
                path = os.path.join(directory, "source.db")
                if not self._stage_closed_wal(path):
                    raise
                with closing(sqlite3.connect(path, timeout=30.0)) as staged:
                    self._check_integrity(staged, path)
                    staged.backup(dst)

    def snapshot_bytes(self) -> bytes:
        """Consistent copy of the live DB via the SQLite online backup API.

        Records the wall-clock of the backup in :attr:`last_snapshot_seconds` so
        the loop can publish ``state_mirror_snapshot_duration_seconds`` (HLD 5.3.4).
        """
        fd, tmp = tempfile.mkstemp(prefix="statemirror-sqlite-", suffix=".db")
        os.close(fd)
        try:
            started = time.perf_counter()
            with closing(sqlite3.connect(tmp, timeout=30.0)) as dst:
                self._backup(dst)
            self.last_snapshot_seconds = time.perf_counter() - started
            with open(tmp, "rb") as f:
                return f.read()
        except sqlite3.Error as exc:
            log.error("sqlite snapshot of %s failed: %s", self.entry.path, exc)
            raise
        finally:
            for suffix in ("", "-wal", "-shm"):
                self._safe_unlink(tmp + suffix)

    @staticmethod
    def _safe_unlink(path: str) -> None:
        try:
            if os.path.exists(path):
                os.remove(path)
        except OSError:
            log.warning("could not remove temp file %s", path)

    # ---- mirror ------------------------------------------------------------
    def mirror(self) -> MirrorResult:
        # Each mirror() reports the snapshot cost only if it actually snapshots.
        self.last_snapshot_seconds = None
        self.check_inside_export_root()
        if not path_exists(self.entry.path):
            log.debug("mirror: sqlite db %s does not exist yet, skipping", self.entry.path)
            return MirrorResult()
        try:
            size = os.path.getsize(self.entry.path)
        except OSError as exc:
            log.warning("mirror: cannot stat %s: %s", self.entry.path, exc)
            raise
        if size == 0:
            log.debug("mirror: sqlite db %s is empty, skipping", self.entry.path)
            return MirrorResult()
        # Cheap change fingerprint first: skip the O(DB-size) online backup when
        # the DB is unchanged since the last successful ship (HLD 5.3.4).
        sig = self.signature()
        if sig == self._last_shipped_sig:
            if not self.verify_stored:
                return MirrorResult()
            # The database did not change, but the stored snapshot may have: a
            # pod that was being replaced can write its older one over it
            # before it is fenced. Nothing else would ever repair that.
            meta = self.store.get_meta(self.entry.redis_key)
            if meta is not None and meta.content_hash == self._last_shipped_hash:
                return MirrorResult(reads=1)
            log.warning(
                "stored snapshot of %s is not the one this pod shipped; shipping it again",
                self.entry.path,
            )
        body = self.snapshot_bytes()
        sent = self._ship(self.entry.redis_key, body, self.entry.path)
        self._last_shipped_hash = wire.content_hash(body)
        # The snapshot at this signature is now persisted (or byte-identical to
        # what the backend already holds), so don't snapshot again until it moves.
        self._last_shipped_sig = sig
        if sent:
            log.info(
                "mirror: shipped sqlite snapshot %s (%d bytes) -> %s",
                self.entry.path,
                len(body),
                self.entry.redis_key,
            )
        return MirrorResult(writes=1) if sent else MirrorResult(reads=1)

    # ---- restore -----------------------------------------------------------
    def restore(self) -> bool:
        """Restore the snapshot and verify integrity.

        The stored object is integrity-checked on a throwaway temp copy *before*
        the live DB is touched, so a corrupt backend snapshot can never destroy
        the installer-seeded DB: the check raises and the on-disk file is left
        intact. Only once it verifies do we write it into place via
        :meth:`_write_file`, which preserves the DB's original uid/gid/mode.
        Fails closed (raises) on an integrity-check failure so the init
        container never lets UFM start on a corrupt DB.
        """
        self.check_inside_export_root()
        if not self.is_listed():
            log.info("restore: %s is not in its export manifest, skipping", self.entry.path)
            return False
        result = self.store.get(self.entry.redis_key)
        if result is None:
            self.require_unlisted(self.entry.redis_key)
            log.debug("restore: no stored object for %s", self.entry.path)
            return False
        body, meta = result
        self._verify_owner(meta, self.entry.redis_key)
        self.compare_with_manifest(self.entry.redis_key, body)
        body = self._prepare_snapshot(body)
        self._write_file(self.entry.path, body, meta)
        log.info(
            "restore: wrote %s (%d bytes) from %s",
            self.entry.path,
            len(body),
            self.entry.redis_key,
        )
        return True

    def _prepare_snapshot(self, body: bytes) -> bytes:
        """Integrity-check ``body`` as a SQLite DB without touching the live file.

        Writes to a throwaway temp (cleaned up in all cases) and runs
        ``integrity_check`` there; raises on failure so the caller never replaces
        the live DB with a bad snapshot.
        """
        fd, tmp = tempfile.mkstemp(prefix="statemirror-restore-", suffix=".db")
        os.close(fd)
        try:
            with open(tmp, "wb") as f:
                f.write(body)
                f.flush()
                os.fsync(f.fileno())
            # The plugin sidecar takes its first backup on a read-only
            # mount, before a writer can create -wal and -shm. Convert
            # only this private, standalone backup, never the live DB.
            if self.identity and self.identity.owner.startswith("plugin:"):
                with closing(sqlite3.connect(tmp)) as conn:
                    wal = conn.execute("PRAGMA journal_mode").fetchone() == ("wal",)
                    if wal and conn.execute("PRAGMA journal_mode=DELETE").fetchone() != ("delete",):
                        raise sqlite3.DatabaseError("cannot switch plugin snapshot out of WAL")
                if wal:
                    with open(tmp, "rb") as f:
                        body = f.read()
            self.integrity_check(tmp)
            return body
        finally:
            for suffix in ("", "-wal", "-shm", "-journal"):
                self._safe_unlink(tmp + suffix)
