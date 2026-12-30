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

"""StateMirror runtime sidecar: continuously mirror emptyDir -> storage backend
(HLD 5.3.2 / 5.3.7).

Change detection is event-driven (watchdog) and drained on a short loop so the
watch callback never blocks on backend I/O. A periodic full scan reconciles
anything events missed, and SQLite DBs are polled by their change-counter. All
backend failures are caught, classified, and surfaced via the health/metrics
state -- a backend outage degrades mirroring but never crashes the sidecar
(which would lose the emptyDir).
"""

from __future__ import annotations

import logging
import os
import signal
import sqlite3
import threading
import time
from collections import OrderedDict
from contextlib import suppress
from dataclasses import replace
from typing import Optional

from state_mirror import identity, inventory
from state_mirror.classifier import (
    SCHEMA_VERSION_SHARING,
    Classifier,
    ClassifierError,
    Entry,
    Handler,
    RetirementError,
)
from state_mirror.events import listener_from_env
from state_mirror.handlers import MirrorResult, make_handler
from state_mirror.handlers.base import path_exists
from state_mirror.handlers.sqlite import SqliteHandler
from state_mirror.health import DEFAULT_PORT, HealthServer, HealthState
from state_mirror.index import (
    ClaimResult,
    Claims,
    active_classifier,
    default_claimant,
    warn_if_default_claimant,
)
from state_mirror.progress import mirror_heartbeat
from state_mirror.publisher import DEFAULT_DELETE_GRACE_S, Publisher
from state_mirror.redis_errors import LOCAL_IO_REASON, classify_redis_error
from state_mirror.reload import (
    DEFAULT_CHECK_INTERVAL_S,
    ClassifierChange,
    ClassifierFile,
    ReloadRejected,
    WatchUnavailable,
)
from state_mirror.subscriber_loop import Subscriber, subscriber_from_env
from state_mirror.watcher import MirrorEventHandler, PathResolver, build_observer

log = logging.getLogger("state_mirror.mirror")

# D2: upper bound on the in-memory delete queue. The dirty queue is a set keyed
# by entry path, so it is already bounded by the number of classifier entries;
# the delete queue fans out per directory child and is the one that can grow
# during a long backend outage, so it gets an explicit cap with a drop policy.
DEFAULT_MAX_QUEUE = 100_000
# A watchdog observer that stopped while running is started again: at once, and
# when that fails, after a pause that doubles from the first value to the second.
WATCH_RESTART_MIN_S = 1.0
WATCH_RESTART_MAX_S = 60.0


def _reason(exc: BaseException) -> str:
    """Best reason for a failed mirror op: the WireError's classified reason if
    present (set at the store boundary, by the active backend's classifier),
    else fall back to a generic transport/OS classification.
    """
    if isinstance(exc, sqlite3.Error):
        return LOCAL_IO_REASON
    return getattr(exc, "reason", None) or classify_redis_error(exc)


class Shutdown:
    """Request a final reconcile without taking locks from a signal handler."""

    def __init__(self):
        self.requested = False

    def install(self, seconds: int) -> None:
        if seconds < 1:
            raise ValueError("STATE_MIRROR_SHUTDOWN_SECONDS must be positive")

        def request(signum, frame):
            if not self.requested:
                self.requested = True
                # Bound even an in-flight backend call. Repeated SIGTERM must
                # never extend the budget or initiate a second final scan.
                signal.alarm(seconds)

        def expired(signum, frame):
            raise SystemExit("StateMirror shutdown deadline exceeded, final backup unconfirmed")

        signal.signal(signal.SIGALRM, expired)
        signal.signal(signal.SIGTERM, request)


class Mirror:
    def __init__(
        self,
        classifier: Classifier,
        store,
        ufm_version: str,
        written_by: str,
        state: HealthState | None = None,
        max_queue: int = DEFAULT_MAX_QUEUE,
        publisher: Publisher | None = None,
        classifier_file: ClassifierFile | None = None,
        reload_check_interval_s: float = DEFAULT_CHECK_INTERVAL_S,
        claims: Claims | None = None,
        subscriber: Subscriber | None = None,
        shutdown: Shutdown | None = None,
    ):
        self.shutdown = shutdown or Shutdown()
        self.store = store
        # Set for a version 2 classifier: keeps the views of its imports up to
        # date in its own thread. The mirror only tells it about a reload.
        self._subscriber = subscriber
        self.state = state or HealthState()
        self._ufm_version = ufm_version
        self._written_by = written_by
        # Set for a version 2 classifier with exports. It owns the epoch and the
        # export manifests; without it the mirror behaves exactly as before.
        self._publisher = publisher
        self._swept_unlisted = False
        self._identity_written = False
        # ``_declared`` is the classifier as written; ``_classifier`` is the one
        # in use, which leaves out the exports whose ownership claim was rejected.
        self._declared = classifier
        self._taken_by_another_owner: set[str] = set()
        self._classifier = classifier
        # Set for a version 2 classifier: the claims of this sidecar in the index.
        self._claims = claims
        self._pending_claim_restore: Classifier | None = None
        self._idle_logged = False
        self._conflicts: set[str] = set()
        # Exports of a refused classifier change that another owner holds.
        self._reload_conflicts: set[str] = set()
        # Exports whose handlers were removed without a reload (``_stop_exports``).
        # Until a reload has built the handlers again they are not published,
        # whatever the index says by then.
        self._stopped_exports: set[str] = set()
        # Set by the sidecar to pick up a changed classifier without a restart.
        self._classifier_file = classifier_file
        self._reload_check_interval_s = reload_check_interval_s
        self._last_reload_check: float | None = None
        # Digest of the last file content that was refused, so one bad file is
        # logged and counted once, not on every check.
        self._refused_digest: str | None = None
        self._handlers = [
            make_handler(e, store, ufm_version, written_by, publication=publisher)
            for e in classifier.entries
        ]
        self._by_path = {h.entry.path: h for h in self._handlers}
        # Per-sqlite-DB last-poll time so a DB is fingerprinted no more often than
        # its poll_interval_ms. The change fingerprint itself lives on the handler
        # (SqliteHandler gates its own snapshot), so there is no signature cache here.
        self._sql_last_poll: dict[str, float] = {}
        self._resolver = PathResolver(classifier.entries)
        self._lock = threading.Lock()
        self._dirty: set[str] = set()
        self._local_retry: dict[str, tuple[float, float]] = {}
        self._retry_cap = 60.0
        # Deletes the sidecar actually *observed* (watchdog delete/move-out),
        # awaiting propagation. Keyed by store key so duplicates collapse and the
        # drift scan can exclude them; value is (entry_path, fs_path). Only keys in
        # here are ever removed from the backend -- an unobserved missing file is
        # drift, never a delete (HLD 5.3.7/5.3.9, "the backend wins on ambiguity").
        self._pending_deletes: OrderedDict[str, tuple[str, str]] = OrderedDict()
        self._max_queue = max(1, max_queue)
        # Keys already counted as missing-local drift. Usually the backend still
        # has the object; an observed SQLite deletion is retained here even if
        # its backend snapshot is absent, because only local reappearance ends
        # that operator-error onset (HLD 5.3.7/5.3.9).
        self._known_drift: set[str] = set()
        self._last_ship: dict[str, float] = {}
        self._wakeup = threading.Event()
        self._event_handler = MirrorEventHandler(
            self._resolver, self._mark_dirty, self._mark_delete
        )
        self._observer = None
        # When to try to start a stopped observer again (monotonic); ``None``
        # while it runs, and when it was never started (poll-only mode).
        self._watch_restart_at: float | None = None
        self._watch_restart_pause = WATCH_RESTART_MIN_S

    def _mark_dirty(self, entry: Entry) -> None:
        with self._lock:
            self._dirty.add(entry.path)
            if entry.path in self._local_retry:
                self._local_retry[entry.path] = (0.0, 0.0)
        if entry.handler is Handler.SQLITE and entry.redis_key:
            try:
                reappeared = path_exists(entry.path)
            except OSError as exc:
                log.error("cannot inspect dirty SQLite path %s: %s", entry.path, exc)
                self.state.record_error(_reason(exc), backend_unreachable=False)
            else:
                if reappeared:
                    with self._lock:
                        self._known_drift.discard(entry.redis_key)
        self.state.inc_events()
        self._wakeup.set()

    def _mark_delete(self, entry: Entry, fs_path: str) -> None:
        handler = self._by_path.get(entry.path)
        if handler is None:
            return
        key = handler.key_for_fs_path(fs_path)
        if isinstance(handler, SqliteHandler):
            try:
                reappeared = path_exists(fs_path)
            except OSError as exc:
                log.error("cannot inspect deleted SQLite path %s: %s", fs_path, exc)
                with self._lock:
                    self._dirty.add(entry.path)
                self.state.record_error(_reason(exc), backend_unreachable=False)
                self.state.inc_events()
                self._wakeup.set()
                return
            if reappeared:
                # The delete event raced with DB recreation. Mirror the current
                # file, but do not open an unexpected-delete onset.
                with self._lock:
                    self._dirty.add(entry.path)
                    self._known_drift.discard(key)
                self.state.inc_events()
                self._wakeup.set()
                return
            with self._lock:
                new_onset = key not in self._known_drift
                self._known_drift.add(key)
            log.error(
                "sqlite database deleted locally; retaining backend snapshot for restore: %s",
                entry.path,
            )
            if new_onset:
                self.state.inc_unexpected_deletes()
            self.state.inc_events()
            self._wakeup.set()
            return
        dropped = 0
        with self._lock:
            # Collapse duplicate observations of the same key; keep it newest.
            self._pending_deletes.pop(key, None)
            self._pending_deletes[key] = (entry.path, fs_path)
            # D2 drop policy: bound memory during a long backend outage by dropping
            # the OLDEST pending delete (O(1) on an OrderedDict). A dropped delete
            # is simply not propagated -- the file stays in the backend and is
            # re-materialized on the next restore (the backend wins), so we never
            # leak unbounded memory and never mistakenly delete on ambiguity.
            while len(self._pending_deletes) > self._max_queue:
                self._pending_deletes.popitem(last=False)
                dropped += 1
        if dropped:
            log.warning(
                "delete queue full (max=%d); dropped %d oldest delete(s); "
                "those files stay in the backend until next restore",
                self._max_queue,
                dropped,
            )
            self.state.inc_dropped_events(dropped)
        self.state.inc_events()
        self._wakeup.set()

    def drain_once(self, now: float, rate_limited: bool = True) -> int:
        """Process queued watchdog marks. Returns the number of store ops.

        Honors each entry's ``rate_limit_ms`` so a hot file is coalesced rather
        than shipped on every event; deferred paths are requeued.
        """
        if self._fenced():
            return 0
        with self._lock:
            dirty = list(self._dirty)
            retries = self._local_retry.copy()
            self._dirty = set()
        ops = 0
        aggregate = MirrorResult()
        requeue: set[str] = set()
        for path in dirty:
            self.state.heartbeat()
            handler = self._by_path.get(path)
            if handler is None:
                continue
            entry = handler.entry
            due, delay = retries.get(path, (0.0, 0.0))
            if rate_limited and now < due:
                requeue.add(path)
                continue
            if (
                rate_limited
                and entry.rate_limit_ms
                and path in self._last_ship
                and (now - self._last_ship[path]) * 1000.0 < entry.rate_limit_ms
            ):
                requeue.add(path)
                continue
            result = self._mirror_handler(handler)
            self._record_result(result)
            aggregate = aggregate.plus(result)
            ops += result.writes
            if result.failures:
                if result.backend_failures:
                    log.error("event mirror failed for %s; will retry", path)
                else:
                    if path not in retries:
                        log.error("event mirror failed for %s; will retry", path)
                    self._backoff(path, now, delay)
                requeue.add(path)
            else:
                self._last_ship[path] = now
                self._settled(handler)
        if requeue:
            with self._lock:
                self._dirty |= requeue
        deleted = self.flush_pending_deletes(self._waiting_groups(requeue))
        aggregate = aggregate.plus(deleted)
        ops += deleted.writes
        published = self._publish_manifests()
        aggregate = aggregate.plus(published)
        ops += published.writes
        if aggregate.backend_failures:
            self.state.mark_backend_unreachable()
        if ops:
            self.state.add_mirror_ops(ops)
        return ops

    def _fenced(self) -> bool:
        """A fenced publisher writes nothing: not a body, a manifest or a delete."""
        return self._publisher is not None and self._publisher.fenced

    def _publish_manifests(self, heartbeat: bool = False) -> MirrorResult:
        """Commit this cycle's changes to the export manifests.

        Runs after the bodies were written and the observed deletes were taken
        out of the file lists, so one manifest write carries every add, change,
        delete and rename of the cycle. Then deletes the bodies whose grace
        period is over. ``heartbeat`` also rewrites the publisher record.
        """
        if self._publisher is None:
            return MirrorResult()
        result = self._publisher.commit()
        if heartbeat:
            result = result.plus(self._publisher.heartbeat())
        result = result.plus(self._publisher.collect_garbage())
        self._record_result(result)
        # Counted after the write: an export is migrated once its manifest says so.
        self.state.set_legacy_migration_pending(len(self._publisher.migration_pending()))
        return result

    @staticmethod
    def _delete_group(entry: Entry) -> tuple[str, str]:
        """What a delete of ``entry`` waits for: its export, or the entry alone."""
        export = getattr(entry, "export", None)
        return ("export", export) if export else ("entry", entry.path)

    def _waiting_groups(self, paths: set[str]) -> frozenset:
        """The groups of the entries ``paths`` whose write is still owed."""
        handlers = (self._by_path.get(path) for path in paths)
        return frozenset(self._delete_group(h.entry) for h in handlers if h is not None)

    def flush_pending_deletes(self, waiting: frozenset = frozenset()) -> MirrorResult:
        """Propagate observed deletes to the backend; retry the ones that failed.

        A delete stays queued while a write of its export is still owed
        (``waiting``, see :meth:`_waiting_groups`): the write was deferred by
        the rate limit or it failed. A rename is a write of the new path and a
        delete of the old one, and taking the old path out before the new one
        is stored would leave the file in neither: a pod that restarts then
        restores nothing of it. The delete goes out with the cycle that writes.

        Only keys the sidecar actually observed being deleted are in
        ``_pending_deletes``, so this never removes a backend object for a file
        that merely went missing unobserved (that is drift -- see
        :meth:`_scan_unexpected_deletes`). A delete whose file reappeared before
        we propagated it is dropped (no longer a delete). The result preserves
        successful deletes and failures separately for aggregate health.
        """
        with self._lock:
            items = list(self._pending_deletes.items())
        writes = 0
        failures: list[BaseException] = []
        for key, (entry_path, fs_path) in items:
            self.state.heartbeat()
            owner = self._by_path.get(entry_path)
            if owner is not None and self._delete_group(owner.entry) in waiting:
                continue
            try:
                reappeared = path_exists(fs_path)
            except OSError as exc:
                reason = _reason(exc)
                log.exception("cannot inspect pending delete %s [%s]; retaining it", key, reason)
                self.state.record_error(reason, backend_unreachable=False)
                failures.append(exc)
                continue
            if reappeared and self._replaced_by_directory(key, fs_path):
                reappeared = False
            if reappeared:
                with self._lock:
                    self._pending_deletes.pop(key, None)
                continue
            try:
                wrote = self._apply_delete(entry_path, fs_path)
                with self._lock:
                    self._pending_deletes.pop(key, None)
                if wrote:
                    writes += 1
                    self.state.record_write_ok()
            except Exception as exc:
                reason = _reason(exc)
                log.exception("delete failed for %s [%s]; will retry next cycle", key, reason)
                self.state.record_store_down(reason)
                failures.append(exc)
        return MirrorResult(writes=writes, failures=tuple(failures))

    def _replaced_by_directory(self, key: str, fs_path: str) -> bool:
        """Whether a deleted file that a manifest lists is a directory now.

        Then the file did not come back: a directory took its name. Its delete
        goes on, or the manifest would list the path both as a file and as a
        directory, which no subscriber can apply.
        """
        return (
            self._publisher is not None
            and os.path.isdir(fs_path)
            and key in self._publisher.listed_keys()
        )

    def _apply_delete(self, entry_path: str, fs_path: str) -> bool:
        """Propagate one observed delete; return whether the backend was written."""
        handler = self._by_path.get(entry_path)
        if handler is None:
            return False
        if self._publisher is not None:
            # State sharing: the file leaves the export manifest, which is what
            # subscribers act on. The manifest is written at the end of this
            # cycle; the body is deleted after that, when a grace period is over.
            child = os.path.relpath(fs_path, entry_path) if handler.entry.is_directory else None
            if child is not None:
                handler.invalidate_children()
            self._publisher.removed(handler.entry.export, handler.export_path_of(child))
            return False
        if handler.entry.is_directory:
            handler.on_delete_child(os.path.relpath(fs_path, entry_path))
        else:
            handler.on_delete()
        return True

    def full_scan(self) -> MirrorResult:
        """Mirror every entry and report all work and failures.

        Also retries any observed-but-unpropagated deletes and accounts for
        unobserved drift (HLD 5.3.7). Heartbeats per entry so a slow backend can
        extend the scan without tripping the liveness probe.
        """
        if self._fenced():
            return MirrorResult()
        aggregate = MirrorResult()
        failed: set[str] = set()
        failed_exports: set[str] = set()
        for handler in self._handlers:
            self.state.heartbeat()
            # A full scan also checks that the stored snapshot is still this
            # pod's: the change fingerprint alone does not see another writer.
            handler.verify_stored = self._publisher is not None
            try:
                result = self._mirror_handler(handler)
            finally:
                handler.verify_stored = False
            self._record_result(result)
            aggregate = aggregate.plus(result)
            if result.failures:
                failed.add(handler.entry.path)
            else:
                self._settled(handler)
            if not result.succeeded and handler.entry.export:
                failed_exports.add(handler.entry.export)
        # A member left unpublished until the next pod start (its old key holds
        # state this pod did not restore) is not scanned: its export is not
        # complete, or a reader would take the empty list for "all files gone".
        failed_exports |= {
            entry.export
            for entry in self._classifier.entries
            if entry.export and entry.path not in self._by_path
        }
        flushed = self.flush_pending_deletes(self._waiting_groups(failed))
        aggregate = aggregate.plus(flushed)
        if self._publisher is not None:
            # Decides which manifests are marked complete, and gives an export
            # without files its first manifest revision.
            self._publisher.scan_finished(failed_exports)
        self._complete_migration(aggregate)
        aggregate = aggregate.plus(self._publish_manifests(heartbeat=True))
        aggregate = aggregate.plus(self._scan_unexpected_deletes())
        if aggregate.backend_failures:
            # Successful siblings may have followed a failed operation. Preserve
            # their write/read accounting, but let any backend failure win final
            # reachability for this aggregate reconcile. Local failures still
            # make the reconcile unsuccessful without misreporting the backend.
            self.state.mark_backend_unreachable()
        elif aggregate.reads:
            # Drift enumeration is itself a backend read. This matters when all
            # local entries were no-ops: a successful scan must clear a prior
            # outage even though no handler read or wrote an object body.
            self.state.record_read_ok()
        self.state.inc_full_scans()
        if aggregate.writes:
            self.state.add_mirror_ops(aggregate.writes)
        return aggregate

    def _complete_migration(self, scan: MirrorResult) -> None:
        """After a scan that wrote every body, stop restoring from the old keys.

        An export whose members name a ``legacyKey`` is restored from those keys
        until its manifest says it was published completely under its own. A
        scan with a failure may have left a body unwritten, so it does not count.
        """
        if self._publisher is None:
            return
        if scan.succeeded:
            for name in self._publisher.complete_migration():
                log.info(
                    "export %s is published under its own keys; restore no longer reads "
                    "its old keys (they are kept in the backend)",
                    name,
                )

    def _scan_unexpected_deletes(self) -> MirrorResult:
        """Count keys present in the backend whose local file vanished (HLD 5.3.7).

        Does not delete anything (the backend wins on ambiguity); only bumps
        ``state_mirror_unexpected_delete_total`` for keys newly entering drift, so
        the gap is visible instead of silent. Keys with an observed delete still
        pending propagation are excluded -- those are intended deletes, not drift.
        Reads only, so it never updates the last-write timestamp (which would
        mask mirror lag).
        """
        with self._lock:
            pending = set(self._pending_deletes)
            known_at_start = set(self._known_drift)
        if self._publisher is not None:
            # A body that left its manifest and waits out the grace period is an
            # intended delete, not drift.
            pending |= self._publisher.awaiting_delete()
        current: set[str] = set()
        failures: list[BaseException] = []
        reads = 0
        for handler in self._handlers:
            self.state.heartbeat()
            try:
                # The handler reports actual backend activity; inferring it from
                # path presence is racy when a file appears during the scan.
                handler_drift, backend_reads = handler.drift_scan()
                current.update(handler_drift)
                if (
                    isinstance(handler, SqliteHandler)
                    and handler.entry.redis_key in known_at_start
                    and not path_exists(handler.entry.path)
                ):
                    # Observed SQLite deletion is an operator-error onset even
                    # when no durable snapshot exists. Do not count it again
                    # until the DB actually reappears.
                    current.add(handler.entry.redis_key)
                reads += backend_reads
            except Exception as exc:
                reason = _reason(exc)
                log.exception("drift check failed for %s [%s]", handler.entry.path, reason)
                self.state.record_error(
                    reason, backend_unreachable=MirrorResult.failure_affects_backend(exc)
                )
                failures.append(exc)
                # A failed scope is unknown, not healthy. Retain its previous
                # drift-onset state so a transient outage cannot double-count
                # the same missing SQLite DB on the next successful scan.
                current.update(
                    key for key in known_at_start if self._key_belongs_to_handler(key, handler)
                )
        current -= pending
        final_presence_errors: list[BaseException] = []
        with self._lock:
            # Watchdog callbacks may add a SQLite onset or clear one on local
            # reappearance while this backend scan is running. Merge additions
            # and honor removals so the scan cannot overwrite newer event state.
            current |= self._known_drift - known_at_start
            current -= known_at_start - self._known_drift
            for handler in self._handlers:
                if not isinstance(handler, SqliteHandler) or not handler.entry.redis_key:
                    continue
                try:
                    present = path_exists(handler.entry.path)
                except OSError as exc:
                    final_presence_errors.append(exc)
                    # Presence is unknown: preserve the latest onset state,
                    # including a watchdog update that arrived during the scan.
                    if handler.entry.redis_key in self._known_drift:
                        current.add(handler.entry.redis_key)
                    else:
                        current.discard(handler.entry.redis_key)
                    continue
                if present:
                    current.discard(handler.entry.redis_key)
            new_drift = current - self._known_drift
            self._known_drift = current
        for exc in final_presence_errors:
            reason = _reason(exc)
            log.exception("final SQLite presence check failed [%s]", reason, exc_info=exc)
            self.state.record_error(reason, backend_unreachable=False)
            failures.append(exc)
        if new_drift:
            log.warning(
                "drift: %d object(s) present in backend but missing locally; "
                "keeping backend copy (HLD 5.3.7): %s",
                len(new_drift),
                sorted(new_drift),
            )
            self.state.inc_unexpected_deletes(len(new_drift))
        return MirrorResult(reads=reads, failures=tuple(failures))

    @staticmethod
    def _key_belongs_to_handler(key: str, handler) -> bool:
        if handler.entry.is_directory:
            return key.startswith(handler.entry.redis_key_prefix)
        return key == handler.entry.redis_key

    def _backoff(self, path, now, delay):
        delay = min(self._retry_cap, max(1.0, delay * 2))
        with self._lock:
            # An event arriving during the attempt takes precedence.
            self._local_retry[path] = (0.0, 0.0) if path in self._dirty else (now + delay, delay)

    def poll_sqlite(self, now: float | None = None) -> int:
        if self._fenced():
            return 0
        now = time.monotonic() if now is None else now
        sent = 0
        aggregate = MirrorResult()
        for handler in self._handlers:
            if handler.entry.handler is not Handler.SQLITE or not isinstance(
                handler, SqliteHandler
            ):
                continue
            path = handler.entry.path
            # Per-DB rate limit: bound snapshot frequency (cheap for small DBs,
            # important once a DB is large).
            interval_s = handler.entry.poll_interval_ms / 1000.0
            last = self._sql_last_poll.get(path)
            if last is not None and (now - last) < interval_s:
                continue
            with self._lock:
                due, delay = self._local_retry.get(path, (0.0, 0.0))
            if now < due:
                continue
            self._sql_last_poll[path] = now
            self.state.heartbeat()
            result = self._mirror_handler(handler)
            self._record_result(result)
            aggregate = aggregate.plus(result)
            sent += result.writes
            if not result.failures:
                self._settled(handler)
            elif not result.backend_failures:
                self._backoff(path, now, delay)
            if handler.last_snapshot_seconds is not None:
                self.state.set_snapshot_duration(
                    os.path.basename(path), handler.last_snapshot_seconds
                )
        published = self._publish_manifests()
        aggregate = aggregate.plus(published)
        sent += published.writes
        if sent:
            self.state.add_mirror_ops(sent)
        if aggregate.backend_failures:
            self.state.mark_backend_unreachable()
        return sent

    def _mirror_handler(self, handler) -> MirrorResult:
        try:
            result = handler.mirror()
            if result.succeeded:
                handler._last_local_error = None
            return result
        except Exception as exc:
            reason = _reason(exc)
            signature = (reason, type(exc), str(exc))
            if (
                MirrorResult.failure_affects_backend(exc)
                or getattr(handler, "_last_local_error", None) != signature
            ):
                log.exception("mirror failed for %s [%s]", handler.entry.path, reason)
                handler._last_local_error = signature
            return MirrorResult(failures=(exc,))

    def _settled(self, handler) -> None:
        """Tell the publisher that ``handler`` published everything it has."""
        with self._lock:
            recovered = self._local_retry.pop(handler.entry.path, None)
        if recovered is not None:
            log.info("event mirror recovered for %s", handler.entry.path)
        if self._publisher is not None:
            self._publisher.settled(handler.entry)

    def _record_result(self, result: MirrorResult) -> None:
        """Apply activity first, then record failures by their health domain."""
        if result.writes:
            self.state.record_write_ok()
        elif result.reads:
            self.state.record_read_ok()
        for exc in result.failures:
            self.state.record_error(
                _reason(exc),
                backend_unreachable=MirrorResult.failure_affects_backend(exc),
            )

    def _cleanup_observer(self, observer) -> None:
        with suppress(Exception):
            observer.stop()
        with suppress(RuntimeError, AttributeError):
            observer.join(timeout=5.0)

    @staticmethod
    def _observer_healthy(observer) -> bool:
        """Require the dispatcher and every scheduled emitter to be alive."""
        if observer is None or not observer.is_alive():
            return False
        emitters = getattr(observer, "emitters", None)
        return emitters is None or all(emitter.is_alive() for emitter in emitters)

    def check_watching(self, now: float | None = None) -> bool:
        """Start the observer again when it stopped; ``True`` when it was started.

        An observer stops as a whole when one of its watches ends, and a watch
        ends when its directory is removed (also when it is recreated right
        away: the watch belonged to the removed one). Without a watcher a
        change is found only by the periodic scan, and a deletion is not found
        at all, because a scan never deletes (HLD 5.3.7).

        The caller runs a full scan after ``True``: the new observer is already
        running then, so the scan and the events together miss no change that
        is still on disk. A file that was deleted while no observer ran stays in
        the backend, like any deletion that was not observed.
        """
        now = time.monotonic() if now is None else now
        if self._observer is not None:
            if self._observer_healthy(self._observer):
                self._watch_restart_at = None
                self._watch_restart_pause = WATCH_RESTART_MIN_S
                return False
            log.error(
                "watchdog observer stopped (a watched directory was removed, or a watch "
                "failed); starting it again"
            )
            self._cleanup_observer(self._observer)
            self._observer = None
            self.state.mark_watching(False, all_required_armed=False)
            self._watch_restart_at = now
            self._watch_restart_pause = WATCH_RESTART_MIN_S
        if self._watch_restart_at is None or now < self._watch_restart_at:
            return False
        observer = self._arm(self._resolver, self._event_handler)
        if observer is None:
            log.error(
                "watchdog observer could not be started again; next attempt in %.0fs. Until "
                "then changes are found by the periodic scan and deletions are not found",
                self._watch_restart_pause,
            )
            self._watch_restart_at = now + self._watch_restart_pause
            self._watch_restart_pause = min(self._watch_restart_pause * 2, WATCH_RESTART_MAX_S)
            return False
        self._observer = observer
        self._watch_restart_at = None
        self._watch_restart_pause = WATCH_RESTART_MIN_S
        self.state.mark_watching(True, all_required_armed=True)
        self.state.inc_watchdog_restarts()
        log.warning(
            "watchdog observer started again; a full scan follows. A file that was deleted "
            "while it was stopped was not seen and stays in the backend"
        )
        return True

    def start_watching(self) -> bool:
        """Arm every required watchdog watch; return whether strict setup passed."""
        observer = self._arm(self._resolver, self._event_handler)
        self._observer = observer
        self.state.mark_watching(observer is not None, all_required_armed=observer is not None)
        return observer is not None

    def _arm(self, resolver: PathResolver, event_handler: MirrorEventHandler):
        """Start an observer for ``resolver``; ``None`` if a required watch failed."""
        try:
            setup = build_observer(resolver, event_handler)
            if not setup.complete:
                for exc in setup.failures:
                    log.error("required watchdog setup failed: %s", exc)
                return None
            observer = setup.observer
            observer.start()
            if not self._observer_healthy(observer):
                raise RuntimeError("watchdog observer or required emitter did not become active")
            log.info("watchdog observer started")
            return observer
        except Exception:
            log.exception("watchdog observer failed to start")
            if "observer" in locals():
                self._cleanup_observer(observer)
            return None

    # --- classifier reload ---------------------------------------------------

    def check_classifier(self, now: float | None = None, scan: bool = True) -> bool:
        """Apply a changed classifier file; return whether one was applied.

        ``scan`` publishes what the change added at once. A startup attempt
        passes ``False``: its own scan follows, after the publisher has started.

        A file that cannot be read, is not a valid classifier, or cannot be
        applied to a running sidecar is refused: the previous classifier stays
        in use, the error is logged and shown in ``/metrics``, and readiness is
        not touched. A failure of the backend is retried on the next check.
        """
        if self._classifier_file is None or self._fenced():
            return False
        now = time.monotonic() if now is None else now
        if (
            self._last_reload_check is not None
            and now - self._last_reload_check < self._reload_check_interval_s
        ):
            return False
        self._last_reload_check = now
        try:
            change = self._classifier_file.poll()
        except OSError as exc:
            self._refuse(None, f"cannot read {self._classifier_file.path}: {exc}")
            return False
        if change is None:
            if self._refused_digest is not None or self.state.classifier_reload_failed:
                log.info("classifier file is again the classifier in use")
                self._refused_digest = None
                self._reload_conflicts = set()
                self.state.clear_classifier_reload_failure()
            return False
        if change.digest == self._refused_digest:
            return False
        try:
            classifier = change.parse()
            self._reload_declared(classifier)
        except (ClassifierError, ReloadRejected) as exc:
            self._refuse(change, str(exc))
            return False
        except Exception as exc:
            # Backend or local I/O failure while applying: nothing was switched.
            # Count it once for this file, and try again on the next check.
            reason = _reason(exc)
            self.state.record_error(
                reason, backend_unreachable=MirrorResult.failure_affects_backend(exc)
            )
            if not self.state.classifier_reload_failed:
                self.state.record_classifier_reload_failure()
            log.exception("classifier reload failed [%s]; will retry", reason)
            return False
        self._classifier_file.applied(change)
        self._refused_digest = None
        self._reload_conflicts = set()
        self.state.record_classifier_reload()
        log.info(
            "classifier reloaded (sha256 %s): %d entries, %d export(s)",
            change.digest[:12],
            len(classifier),
            len(classifier.exports),
        )
        if scan:
            # Publish what the change added now, not at the next periodic scan.
            self.full_scan()
        return True

    def _refuse(self, change: ClassifierChange | None, why: str) -> None:
        self._refused_digest = None if change is None else change.digest
        if change is None and self.state.classifier_reload_failed:
            return
        self.state.record_classifier_reload_failure()
        log.error(
            "classifier change refused, keeping the classifier in use%s: %s",
            "" if change is None else f" (refused file sha256 {change.digest[:12]})",
            why,
        )

    # --- ownership claims ----------------------------------------------------

    def apply_claims(self) -> bool | None:
        """Claim the exports of the classifier and publish only the accepted ones.

        Run at startup and once per full scan, so a claim that UFM took over, or
        one that became free, is noticed. Returns whether the sidecar may be
        ready, or ``None`` when the index could not be read or written (nothing
        was changed; the caller tries again).
        """
        if self._claims is None or self._fenced():
            return True
        try:
            self._retry_claim_restore()
            result = self._claims.claim(self._declared)
            if self._publisher is None or self._publisher.started:
                self.state.set_retirement_error("")
        except RetirementError as exc:
            if self.state.set_retirement_error(str(exc)):
                log.error("classifier refused: %s", exc)
            return None
        except Exception as exc:
            self._claim_failed(exc, "ownership claim failed [%s]; will retry")
            return None
        self._set_rejected(result)
        try:
            active = active_classifier(self._declared, result)
            if self._stopped_exports or {e.name for e in active.exports} != {
                e.name for e in self._classifier.exports
            }:
                self.reload(active)
        except Exception as exc:
            # The index has the answer; only the switch to it failed. A rejected
            # export must stop now and be shown, whatever stopped the switch.
            self._claim_failed(exc, "cannot switch to the accepted exports [%s]; will retry")
            self._stop_exports(set(result.rejected))
            # An export that was stopped and is accepted again has no handlers
            # until the switch succeeds: the sidecar is not ready before that.
            self._report_claims(result, blocking=True)
            return None
        return self._report_claims(result)

    def _claim_failed(self, exc: Exception, message: str) -> None:
        reason = _reason(exc)
        log.exception(message, reason)
        self.state.record_error(
            reason, backend_unreachable=MirrorResult.failure_affects_backend(exc)
        )

    def _stop_exports(self, names: set[str]) -> None:
        """Stop publishing the exports ``names`` without a reload.

        Used when the reload that would drop them failed. Their handlers go, so
        no event and no scan writes them again, and the publisher writes no
        manifest of them, not even a change that was already waiting. Their
        watches and stored manifests stay as they are until a later claim check
        completes the reload.
        """
        if self._publisher is not None:
            self._publisher.suspend(names)
        with self._lock:
            handlers = [h for h in self._handlers if h.entry.export not in names]
            stopped = len(self._handlers) - len(handlers)
            if not stopped:
                return
            self._stopped_exports |= {
                h.entry.export for h in self._handlers if h.entry.export in names
            }
            self._handlers = handlers
            self._by_path = {h.entry.path: h for h in handlers}
            self._dirty &= set(self._by_path)
            # Stays an OrderedDict: a full queue drops its oldest delete.
            self._pending_deletes = OrderedDict(
                (key, pending)
                for key, pending in self._pending_deletes.items()
                if pending[0] in self._by_path
            )
        log.error(
            "stopped publishing %d entr%s of rejected export(s) %s",
            stopped,
            "y" if stopped == 1 else "ies",
            ", ".join(sorted(names)),
        )

    def _report_claims(self, result: ClaimResult, blocking: bool = False) -> bool:
        """Record the claims and return whether they permit readiness."""
        synced = self.state.synced_imports_after_startup()
        blocking = blocking or result.blocks_readiness(synced)
        new = set(result.rejected) - self._conflicts
        for name in sorted(new):
            log.error(
                "ownership claim rejected, the export is not published: %s",
                result.rejected[name],
            )
        for name in sorted(self._conflicts - set(result.rejected)):
            log.info("ownership claim of export %s is accepted now", name)
        for name in result.displaced:
            log.warning("this claim took over the shared path of %s; its record is rejected", name)
        sources = {i.name: f"{i.owner.label}/{i.export}" for i in self._declared.imports}
        for name, required in sorted(result.unowned.items()):
            if name not in self.state.imports_unowned or not self.state.imports_unowned[name]:
                log.warning(
                    "import %s: no owner has claimed its export%s (deployment %s, expected %s)",
                    name,
                    " (required: not ready)" if required and name not in synced else "",
                    self._declared.deployment_id,
                    sources.get(name, name),
                )
        self._conflicts = set(result.rejected)
        self.state.set_claims(
            self._conflicts | self._reload_conflicts,
            set(result.unowned),
            blocking,
            new_rejections=len(new),
        )
        return not blocking

    def _reload_declared(self, declared: Classifier) -> None:
        """Apply a changed classifier file, after its exports were claimed.

        A change whose claim is rejected is refused as a whole: the sidecar
        keeps the classifier in use and stays ready.
        """
        if self._claims is None:
            self.reload(declared)
            self._declared = declared
            return
        if declared.identity != self._declared.identity:
            raise ReloadRejected(
                "the deployment and the owner cannot change while running; "
                "restart the pod to apply this classifier"
            )
        self._retry_claim_restore()
        result = self._claims.claim(declared, dry_run=True)
        self._refuse_blocking(result)
        try:
            # The index CAS may have succeeded even if its reply was lost.
            result = self._claims.claim(declared)
            self._refuse_blocking(result)
            self._set_rejected(result)
            self.reload(active_classifier(declared, result))
        except Exception:
            self._set_rejected(None)
            self._restore_claims(declared)
            raise
        self._declared = declared
        self._report_claims(result)

    def _set_rejected(self, result: ClaimResult | None) -> None:
        """Tell the publisher which exports are held back by a rejected claim.

        It keeps their file lists for restore. ``None`` puts back the exports
        that the classifier in use holds back.
        """
        if self._publisher is None:
            return
        if result is not None:
            self._publisher.set_rejected(set(result.rejected))
            # Held by another owner (UFM took the path). Where another install
            # of this owner holds it, the stored manifests are that install's.
            # And where such an install holds any claim, the manifests under
            # this owner's keys may be its own even when the conflict that was
            # reported is with a third owner.
            owner = self._declared.identity.owner
            self._publisher.set_other_install(result.other_install)
            self._taken_by_another_owner = (
                set()
                if result.other_install
                else {
                    name
                    for name, conflict in result.rejected.items()
                    if conflict.holder_owner != owner
                }
            )
            return
        active = {export.name for export in self._classifier.exports}
        self._publisher.set_rejected({export.name for export in self._declared.exports} - active)

    def _withhold_without_a_start(self) -> None:
        """Hide what an earlier pod published of exports another owner holds now.

        The publisher is not started here, so nothing else would mark those
        manifests. Tried again with every startup attempt until it is done.
        """
        try:
            if self._publisher.withhold_unstarted(self._taken_by_another_owner):
                self.state.record_write_ok()
        except Exception as exc:
            reason = _reason(exc)
            log.exception("cannot withhold the manifests of rejected exports [%s]", reason)
            self.state.record_error(
                reason, backend_unreachable=MirrorResult.failure_affects_backend(exc)
            )

    def _restore_claims(self, attempted: Classifier) -> None:
        """Put the claims of the classifier in use back after a reload failed.

        The index already had the new claims, so the exports the change removed
        were released, and another sidecar may have taken one of them since. Say
        so: this sidecar keeps publishing that export until the claim check of
        the next full scan drops it.
        """
        previous_names = {export.name for export in self._declared.exports}
        introduced = {export.name for export in attempted.exports} - previous_names
        self._pending_claim_restore = replace(
            self._declared,
            retired_exports=tuple(set(self._declared.retired_exports) | introduced),
        )
        try:
            self._retry_claim_restore()
        except Exception:
            log.exception(
                "could not put the previous ownership claims back after a failed "
                "classifier reload; the next full scan claims again"
            )

    def _retry_claim_restore(self) -> None:
        """Keep rollback authorization until the backend has restored the claims.

        Reconcile this transaction before another reload or normal claim pass;
        only exports introduced by the failed reload may be retired implicitly.
        """
        if self._publisher is not None:
            self._publisher.reconcile_activation()
            if self._publisher.fenced:
                raise ReloadRejected("a newer publisher owns this epoch; claims are not restored")
        if self._pending_claim_restore is None:
            return
        result = self._claims.claim(self._pending_claim_restore)
        self._pending_claim_restore = None
        if result.rejected:
            log.error(
                "could not put the previous ownership claims back after a failed "
                "classifier reload; another owner took them: %s",
                "; ".join(str(conflict) for conflict in result.rejected.values()),
            )
            self._report_claims(result)

    def _refuse_blocking(self, result: ClaimResult) -> None:
        if not result.blocking:
            return
        new = set(result.rejected) - self._reload_conflicts - self._conflicts
        self._reload_conflicts = set(result.rejected)
        self.state.set_claims(
            self._conflicts | self._reload_conflicts,
            {n for n, v in self.state.imports_unowned.items() if v},
            self.state.claims_blocking,
            new_rejections=len(new),
        )
        problems = [str(conflict) for conflict in result.rejected.values()]
        problems += [
            f"required import {name}: no owner has claimed its export"
            for name, required in sorted(result.unowned.items())
            if required
        ]
        raise ReloadRejected("; ".join(problems))

    def reload(self, classifier: Classifier) -> None:
        """Switch a running mirror to ``classifier``.

        Raises :class:`ReloadRejected` when the change needs a restart,
        :class:`WatchUnavailable` when its paths cannot be watched right now,
        and any backend error from preparing a new export. In every case
        nothing was switched. After it returns, new entries are watched and published and
        removed entries are not. Nothing is deleted from the backend.
        """
        current = self._classifier
        if (classifier.schema_version, classifier.identity) != (
            current.schema_version,
            current.identity,
        ):
            raise ReloadRejected(
                "the schema version, the deployment and the owner cannot change while "
                "running; restart the pod to apply this classifier"
            )
        if classifier.exports and (self._publisher is None or self._publisher.retire_only):
            raise ReloadRejected(
                "this sidecar started without exports; restart the pod to publish exports"
            )
        if classifier.identity is not None:
            self._refuse_moved_members(current, classifier)
        resolver = PathResolver(classifier.entries)
        event_handler = MirrorEventHandler(resolver, self._mark_dirty, self._mark_delete)
        # The new observer runs before the old one stops, so no event is lost.
        observer = self._arm(resolver, event_handler)
        if observer is None and self._observer is not None:
            raise WatchUnavailable("cannot watch every path of the new classifier")
        kept = {handler.entry: handler for handler in self._handlers}
        retired: list[str] = []
        # Whether the old key of each added entry holds state. It is read before
        # the publisher changes: a backend error here must leave the publisher
        # and the handlers on the same classifier.
        old_keys: dict[Entry, bool] = {}
        if self._publisher is not None:
            try:
                for entry in classifier.entries:
                    if entry not in kept and entry.legacy_key is not None:
                        old_keys[entry] = self._publisher.old_key_holds_state(entry)
                retired = self._publisher.reconfigure(classifier, progress=self.state.heartbeat)
            except Exception:
                if observer is not None:
                    self._cleanup_observer(observer)
                raise
        handlers = [
            kept.get(entry)
            or make_handler(
                entry,
                self.store,
                self._ufm_version,
                self._written_by,
                publication=self._publisher,
            )
            for entry in classifier.entries
            if entry in kept or not self._waits_for_restore(entry, old_keys.get(entry, False))
        ]
        previous = self._observer
        with self._lock:
            # A delete that was queued for a handler that this reload replaces or
            # removes is dropped: the new handler of the same path may write to
            # another key, and it must not delete what that key holds. The file
            # stays in the backend, as with a delete the queue had to drop.
            live = {id(handler) for handler in handlers}
            stale = [
                key
                for key, (entry_path, _) in self._pending_deletes.items()
                if id(self._by_path.get(entry_path)) not in live
            ]
            for key in stale:
                del self._pending_deletes[key]
            if stale:
                log.warning(
                    "classifier reload dropped %d queued delete(s) of changed or removed "
                    "entries; those files stay in the backend",
                    len(stale),
                )
            self._handlers = handlers
            self._by_path = {h.entry.path: h for h in handlers}
            self._resolver = resolver
            self._event_handler = event_handler
            self._observer = observer
            self._classifier = classifier
            paths = set(self._by_path)
            self._dirty &= paths
            self._local_retry = {k: v for k, v in self._local_retry.items() if k in paths}
            self._last_ship = {p: t for p, t in self._last_ship.items() if p in paths}
            self._sql_last_poll = {p: t for p, t in self._sql_last_poll.items() if p in paths}
        if previous is not None:
            self._cleanup_observer(previous)
        elif observer is not None:
            self.state.mark_watching(True, all_required_armed=True)
        if self._subscriber is not None:
            self._subscriber.reconfigure(classifier)
        for name in retired:
            self.state.forget_export(name)
        # Every entry of ``classifier`` has a handler again.
        self._stopped_exports = set()

    @staticmethod
    def _refuse_moved_members(current: Classifier, classifier: Classifier) -> None:
        """Refuse a reload that moves a member to another path and keeps its key.

        The body under that key is the saved state of the old path. A scan
        after the reload would write whatever is at the new path over it (an
        image default, for one). After a pod restart, restore puts the saved
        body at the new path first, and the move is safe.
        """

        def key_of(entry: Entry) -> str | None:
            return entry.redis_key_prefix if entry.is_directory else entry.redis_key

        used = {key_of(entry): entry.path for entry in current.entries}
        for entry in classifier.entries:
            before = used.get(key_of(entry))
            if before is not None and before != entry.path:
                raise ReloadRejected(
                    f"{entry.path} takes over the key of {before} ({key_of(entry)}); restart "
                    "the pod, so that restore puts the saved state at the new path"
                )

    def _waits_for_restore(self, entry: Entry, old_key_holds_state: bool) -> bool:
        """Whether a reload must leave ``entry`` unpublished until the next pod start."""
        if self._publisher is None or not self._publisher.holds_unrestored_state(
            entry, old_key_holds_state
        ):
            return False
        log.warning(
            "%s is not published until the next pod start: its old key %s (legacyKey) holds "
            "state that this pod did not restore, and the file here is not that state",
            entry.path,
            entry.legacy_key,
        )
        return True

    def startup_once(self) -> bool:
        """Attempt watcher setup plus one fail-closed startup reconcile.

        Clear the reconcile gate first: a watcher recovered from an earlier
        attempt must not combine with that attempt's successful scan and expose
        readiness before the current scan has completed.
        """
        self.state.mark_initial_reconcile(False)
        watchers_ok = self._observer_healthy(self._observer)
        if not watchers_ok and self._observer is not None:
            self._cleanup_observer(self._observer)
            self._observer = None
            self.state.mark_watching(False, all_required_armed=False)
        if watchers_ok:
            self.state.mark_watching(True, all_required_armed=True)
        if not watchers_ok:
            watchers_ok = self.start_watching()
        # A sidecar held here by a rejected claim never reaches the loop that
        # reads the classifier file, so read it here: the operator can then
        # correct the classifier without restarting the pod.
        self.check_classifier(scan=False)
        claims_ok = self.apply_claims()
        if claims_ok is None:
            return self._startup_waits()
        if self._publisher is not None and not self._publisher.started and self._nothing_accepted():
            # Every export was rejected. Starting the publisher would take the
            # epoch of the owner that holds them and retire what it published.
            if not self._idle_logged:
                log.warning("no export of this sidecar is accepted; not starting the publisher")
                self._idle_logged = True
            self._withhold_without_a_start()
            return self._startup_waits()
        self._idle_logged = False
        if not self._start_publisher():
            return self._startup_waits()
        result = self.full_scan()
        if result.succeeded:
            result = result.plus(self._sweep_unlisted())
        if not result.backend_failures and result.backend_ops == 0:
            try:
                self.store.probe()
                self.state.record_read_ok()
                result = result.plus(MirrorResult(reads=1))
            except Exception as exc:
                log.exception("startup backend probe failed")
                self.state.record_store_down(_reason(exc))
                result = result.plus(MirrorResult(failures=(exc,)))

        # The initial reconcile can be slow. Recheck after it completes so an
        # observer that died during the scan cannot satisfy strict readiness.
        watchers_ok = self._observer_healthy(self._observer)
        if not watchers_ok and self._observer is not None:
            self._cleanup_observer(self._observer)
            self._observer = None
        self.state.mark_watching(watchers_ok, all_required_armed=watchers_ok)
        if not watchers_ok and self.state.allow_poll_only:
            log.warning("UNSUPPORTED poll-only mode enabled; readiness may pass without watchdog")
        watcher_gate = watchers_ok or self.state.allow_poll_only
        self.state.mark_initial_reconcile(result.succeeded and claims_ok)
        if result.succeeded and claims_ok:
            self._write_identity()
        return result.succeeded and watcher_gate and claims_ok

    def _startup_waits(self) -> bool:
        """End a startup attempt that stopped before the scan; always ``False``.

        The attempt is retried, so the loop is alive. An earlier attempt that
        reached the scan has started the liveness timer, and only the scan
        refreshes it: without this, a backend that stays down for longer than
        the liveness timeout would get a sidecar that is still retrying
        restarted.
        """
        self.state.heartbeat()
        return False

    def _nothing_accepted(self) -> bool:
        """The classifier declares exports and the index accepted none of them."""
        return bool(self._declared.exports) and not self._classifier.exports

    def _write_identity(self) -> None:
        """Record the deployment ID after a successful start (see ``identity``).

        Failing to write it is logged and does not affect readiness: the record
        only guards a later start against a changed ID.
        """
        if self._claims is None or self._declared.identity is None or self._identity_written:
            return
        try:
            identity.write(
                self.store,
                self._claims.claimant,
                self._declared.identity,
                ufm_version=self._ufm_version,
                written_by=self._written_by,
            )
            self._identity_written = True
        except Exception:
            log.exception("could not write the identity record; will retry at the next full scan")

    def _start_publisher(self) -> bool:
        """Take the publisher epoch before the first body is written."""
        if self._publisher is None or self._publisher.started:
            return True
        try:
            self._publisher.start()
            self.state.set_retirement_error("")
        except RetirementError as exc:
            if self.state.set_retirement_error(str(exc)):
                log.error("classifier refused: %s", exc)
            return False
        except Exception as exc:
            reason = _reason(exc)
            log.exception("publisher could not take its epoch [%s]", reason)
            self.state.record_error(
                reason, backend_unreachable=MirrorResult.failure_affects_backend(exc)
            )
            return False
        self.state.record_write_ok()
        self.state.set_publisher_epoch(self._publisher.epoch)
        self._hold_unrestored()
        return True

    def _hold_unrestored(self) -> None:
        """Leave unpublished the members whose old key this pod did not restore.

        A reload in an earlier run of this sidecar added them. The manifest
        records the old keys that restore read at the pod start, and theirs is
        not among them: this is the same pod without a restore since (only the
        sidecar started again), and the file on disk is not that state.
        """
        held = []
        for handler in self._handlers:
            entry = handler.entry
            if entry.legacy_key is None or self._publisher.was_restored(entry):
                continue
            try:
                holds = self._publisher.old_key_holds_state(entry)
            except Exception:
                log.exception("cannot read old key %s; not publishing its file", entry.legacy_key)
                holds = True
            if self._waits_for_restore(entry, holds):
                held.append(handler)
        if not held:
            return
        with self._lock:
            self._handlers = [h for h in self._handlers if h not in held]
            self._by_path = {h.entry.path: h for h in self._handlers}
            self._dirty &= set(self._by_path)

    def _sweep_unlisted(self) -> MirrorResult:
        """Once per run: queue the bodies an earlier run left without a manifest entry."""
        if self._publisher is None or self._swept_unlisted or self._fenced():
            return MirrorResult()
        try:
            self._publisher.sweep_unlisted()
        except Exception as exc:
            reason = _reason(exc)
            log.exception("search for unlisted bodies failed [%s]", reason)
            self.state.record_error(
                reason, backend_unreachable=MirrorResult.failure_affects_backend(exc)
            )
            return MirrorResult(failures=(exc,))
        self._swept_unlisted = True
        return MirrorResult(reads=1)

    def run_forever(
        self,
        scan_interval_s: float = 60.0,
        poll_interval_s: float = 0.5,
        startup_retry_s: float = 2.0,
    ) -> bool:
        """Run until shutdown and report whether the final publication succeeded.

        ``scan_interval_s`` (default 60s) is how often the periodic full scan
        reconciles anything the watch events missed. ``poll_interval_s`` (default
        0.5s) is the loop wake interval that drains queued watch events -- it is
        NOT the per-DB SQLite cadence, which is each entry's ``poll_interval_ms``
        enforced inside :meth:`poll_sqlite`.
        """
        token = mirror_heartbeat.set(self.state.heartbeat)
        try:
            return self._run(scan_interval_s, poll_interval_s, startup_retry_s)
        finally:
            mirror_heartbeat.reset(token)

    def _wait(self, seconds: float) -> None:
        # Event.set() can deadlock if SIGTERM interrupts Event.wait() with
        # its lock held. Check the flag during long startup retry sleeps.
        while not self.shutdown.requested:
            interval = min(0.5, seconds)
            if self._wakeup.wait(timeout=interval) or seconds <= interval:
                break
            seconds -= interval
        self._wakeup.clear()

    def _final_scan(self) -> bool:
        try:
            if self._publisher is not None and not self._publisher.can_flush():
                log.warning("shutdown: no active publisher epoch, skipping final writes")
                return False
            if self._pending_claim_restore is not None:
                self._retry_claim_restore()
            self.drain_once(now=time.monotonic(), rate_limited=False)
            result = self.full_scan()
            # A refused conditional write can leave a manifest pending without
            # a scan failure. At shutdown there is no next cycle to retry it.
            pending = self._publisher.pending_manifests() if self._publisher is not None else []
            if pending:
                log.error(
                    "shutdown: final publication incomplete (pending manifests: %s), "
                    "verify the last backup",
                    ", ".join(pending),
                )
                return False
            if result.succeeded and not self._fenced():
                log.info("shutdown: final scan and publication complete")
                return True
            log.error("shutdown: final publication incomplete, verify the last backup")
        except Exception:
            log.exception("shutdown: could not confirm final publication")
        return False

    def _run(self, scan_interval_s: float, poll_interval_s: float, startup_retry_s: float) -> bool:
        self._retry_cap = scan_interval_s
        while not self.shutdown.requested:
            if self.startup_once():
                break
            log.error("startup reconcile incomplete; retrying in %.1fs", startup_retry_s)
            self._wait(startup_retry_s)
        else:
            log.warning("shutdown during startup, skipping final writes")
            return False
        log.info("startup reconcile complete; sidecar ready")
        last_scan = time.monotonic()
        while not self.shutdown.requested:
            try:
                self._wait(poll_interval_s)
                if self.shutdown.requested:
                    break
                now = time.monotonic()
                if self.check_watching(now=now):
                    # Whatever changed while no observer ran, and is still on disk.
                    self.full_scan()
                    self.apply_claims()
                    self._write_identity()
                    last_scan = now
                self.check_classifier(now=now)
                self.drain_once(now=now)
                # poll_sqlite enforces each DB's own poll_interval_ms internally.
                self.poll_sqlite(now=now)
                if now - last_scan >= scan_interval_s:
                    self.full_scan()
                    self.apply_claims()
                    self._write_identity()
                    last_scan = now
                with self._lock:
                    dirty_depth = len(self._dirty)
                    pending = len(self._pending_deletes)
                self.state.tick(dirty_depth=dirty_depth, pending_deletes=pending)
            except Exception:
                log.exception("mirror loop iteration failed; retrying")
        return self._final_scan()


INVENTORY_RETRY_S = 30.0


def _inventory_until_done(
    state: HealthState,
    classifier: Classifier,
    store,
    *,
    sleep=time.sleep,
    stop: Optional[threading.Event] = None,
) -> None:
    """Make the inventory of old keys, log it, write its report, set the gauge.

    The same as restore does, so a sidecar restart refreshes a report that
    restore could not write. A failure (the backend is down) is retried every
    ``INVENTORY_RETRY_S``, so the gauge does not stay at 0 as if nothing were
    uncovered. It never fails the sidecar and never holds its readiness.
    """
    if not inventory.applies(classifier):
        return
    report, configmaps = inventory.report_configmaps_from_env(classifier)
    while stop is None or not stop.is_set():
        try:
            made = inventory.run(classifier, store, report_configmap=report, configmaps=configmaps)
        except Exception:
            log.exception(
                "could not make the inventory of old keys; retrying in %.0f s", INVENTORY_RETRY_S
            )
            if stop is None:
                sleep(INVENTORY_RETRY_S)
            else:
                stop.wait(INVENTORY_RETRY_S)
            continue
        if made is not None:
            state.set_legacy_uncovered_keys(made.uncovered)
        return


def _start_inventory(
    state: HealthState, classifier: Classifier, store, stop: threading.Event
) -> None:
    if not inventory.applies(classifier):
        return
    threading.Thread(
        target=_inventory_until_done,
        args=(state, classifier, store),
        kwargs={"stop": stop},
        name="state-mirror-inventory",
        daemon=True,
    ).start()


def main() -> int:
    from state_mirror.backends import backend_from_env, build_store
    from state_mirror.logconfig import setup_logging

    global log
    log = setup_logging("state_mirror.mirror")
    classifier_path = os.environ.get("CLASSIFIER_PATH", "/etc/state_mirror/state_mirror.yaml")
    ufm_version = os.environ.get("UFM_VERSION", "unknown")
    written_by = "state-mirror:" + os.environ.get("STATE_MIRROR_GIT_SHA", "dev")
    port = int(os.environ.get("STATE_MIRROR_METRICS_PORT", DEFAULT_PORT))
    max_queue = int(os.environ.get("STATE_MIRROR_MAX_QUEUE", DEFAULT_MAX_QUEUE))
    log.info("state-mirror sidecar starting (ufm_version=%s, max_queue=%d)", ufm_version, max_queue)

    allow_poll_only = os.environ.get("STATE_MIRROR_ALLOW_POLL_ONLY", "false").lower() in (
        "1",
        "true",
        "yes",
        "on",
    )
    state = HealthState(allow_poll_only=allow_poll_only)
    shutdown = Shutdown()
    shutdown.install(int(os.environ.get("STATE_MIRROR_SHUTDOWN_SECONDS", "28")))
    inventory_stop = threading.Event()
    health_server = HealthServer(state, port=port)
    health_server.start()
    try:
        classifier_file, classifier = ClassifierFile.load(classifier_path)
        store = build_store(backend_from_env())
        publisher = None
        _start_inventory(state, classifier, store, inventory_stop)
        claimant = default_claimant(classifier)
        warn_if_default_claimant(classifier)
        claims = Claims.for_classifier(
            classifier, store, ufm_version=ufm_version, written_by=written_by, claimant=claimant
        )
        # Without exports the publisher still starts once: an earlier pod of this
        # owner may have left manifests that list files, and they are emptied.
        if classifier.exports or classifier.identity is not None:
            publisher = Publisher(
                classifier,
                store,
                ufm_version=ufm_version,
                written_by=written_by,
                claimant=claimant,
                pod_uid=os.environ.get("POD_UID") or os.environ.get("HOSTNAME", "unknown"),
                delete_grace_s=float(
                    os.environ.get("STATE_MIRROR_DELETE_GRACE_SECONDS", DEFAULT_DELETE_GRACE_S)
                ),
                on_fenced=lambda _epoch, _pod_uid: state.mark_publisher_fenced(),
                on_revision=state.set_export_revision,
            )
        subscriber = None
        listener = None
        if classifier.schema_version == SCHEMA_VERSION_SHARING:
            # Also without imports: a reload can add one.
            subscriber = subscriber_from_env(
                classifier, store, on_status=state.set_imports, on_run=state.import_loop_ran
            )
            listener = listener_from_env(subscriber, store, on_status=state.set_import_events)
        mirror = Mirror(
            classifier,
            store,
            ufm_version,
            written_by,
            state=state,
            max_queue=max_queue,
            publisher=publisher,
            claims=claims,
            subscriber=subscriber,
            shutdown=shutdown,
            classifier_file=classifier_file,
            reload_check_interval_s=float(
                os.environ.get("STATE_MIRROR_RELOAD_CHECK_SECONDS", DEFAULT_CHECK_INTERVAL_S)
            ),
        )
    except Exception:
        log.exception("state-mirror sidecar failed to initialize")
        return 1
    if subscriber is not None:
        subscriber.start()
        if listener is not None:
            listener.start()
    succeeded = mirror.run_forever()
    inventory_stop.set()
    if listener is not None:
        listener.stop(timeout=0)
    if subscriber is not None:
        subscriber.stop(timeout=0)
    if mirror._observer is not None:
        mirror._cleanup_observer(mirror._observer)
    health_server.stop()
    signal.alarm(0)
    return 0 if succeeded else 1


if __name__ == "__main__":
    raise SystemExit(main())
