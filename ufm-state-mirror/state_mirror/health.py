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

"""Readiness / liveness / metrics HTTP server for the sidecar (HLD 8.3 / R3).

Exposes three endpoints on a small threaded HTTP server:

    /ready    200 once restore/initial-scan is done and the watcher is armed;
              503 otherwise. Gates UFM startup via the pod's native sidecar
              readiness ordering.
    /healthz  liveness of the *mirror loop itself*. Deliberately does NOT fail
              when the storage backend is unreachable -- a backend outage must
              not get the pod killed (that would lose the emptyDir). Backend
              health is surfaced through metrics/alerts instead (HLD 8.6).
    /metrics  Prometheus text exposition of the gauges/counters below.

``HealthState`` is the thread-safe shared state updated by the mirror loop; the
HTTP handlers only read snapshots of it.
"""

from __future__ import annotations

import logging
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from state_mirror.k8s_errors import K8S_ERROR_REASONS
from state_mirror.redis_errors import REDIS_ERROR_REASONS

log = logging.getLogger(__name__)

DEFAULT_PORT = 9180
LIVENESS_TIMEOUT_S = 30.0

# The error-reason label set spans both backends so every series is present in
# /metrics regardless of which one is selected at install time (HLD 8.6.2).
BACKEND_ERROR_REASONS: tuple[str, ...] = tuple(
    sorted(set(REDIS_ERROR_REASONS) | set(K8S_ERROR_REASONS))
)


def _ready(fields, *, require_marker=True) -> bool:
    """Probe and gauge must use the same readiness gates."""
    return (
        fields["readiness_latched"]
        and fields["imports_ready"]
        and not fields["publisher_fenced"]
        and not fields["claims_blocking"]
        and (fields["startup_marked"] or not require_marker)
    )


class HealthState:
    """Mutable, thread-safe view of sidecar health and counters.

    Startup readiness latches only after a successful initial reconcile and
    either all required watchers are armed or the explicit poll-only escape
    hatch is enabled. Once latched, later runtime degradation is reported by
    the backend/watchdog gauges without withdrawing pod readiness.

    The one exception is a fenced publisher: a newer publisher of the same
    owner has taken over, so this pod's files are no longer the ones being
    published. It reports not ready for as long as it runs, which takes it out
    of the Service, and stays alive so nothing restarts it into a fight for
    the epoch.

    Imports are part of the startup gate: the sidecar is not ready until every
    ``required`` import is in sync, which means that since this process started
    a pass compared the whole view with a complete manifest. That latches as
    well. An import that fails or lags afterwards, or a required import that a
    classifier reload adds, does not withdraw readiness; both show in the
    import metrics.
    """

    def __init__(self, *, allow_poll_only: bool = False):
        self._lock = threading.Lock()
        self.initial_reconcile_ok = False
        self.required_watchers_armed = False
        self.allow_poll_only = allow_poll_only
        self.readiness_latched = False
        self.startup_marked = False
        self._startup_callback = None
        self._startup_lock = threading.Lock()
        self.watchdog_active = False
        self.loop_started = False
        self.last_loop_tick = 0.0
        self.backend_reachable = False
        self.last_store_write = 0.0
        self.backend_errors = {reason: 0 for reason in BACKEND_ERROR_REASONS}
        self.mirror_ops_total = 0
        self.full_scans_total = 0
        self.watchdog_restarts_total = 0
        self.events_total = 0
        self.dropped_events_total = 0
        self.unexpected_deletes_total = 0
        self.dirty_queue_depth = 0
        self.pending_deletes = 0
        # Last snapshot wall-clock per SQLite DB (basename label), HLD 5.3.4.
        self.snapshot_durations: dict[str, float] = {}
        # State sharing (version 2 classifier): the publisher's epoch, whether a
        # newer publisher fenced it, and the last manifest revision per export.
        self.publisher_epoch = 0
        self.publisher_fenced = False
        self.export_revisions: dict[str, int] = {}
        # Classifier reload while running: how many changes were applied, how
        # many were refused, and whether the file on disk is not the one in use.
        # Ownership claims (the deployment index): exports of this sidecar that
        # another owner holds, imports that nobody owns, and whether that keeps
        # the sidecar from being ready.
        self.claim_conflicts: dict[str, int] = {}
        self.claim_rejections_total = 0
        self.imports_unowned: dict[str, int] = {}
        self.claims_blocking = False
        # Exports that restore still reads from the keys of the ``entries``
        # classifier, because they were not yet published completely (1.3).
        self.legacy_migration_pending = 0
        # Old keys that no export takes over (inventory of the migration, UFM only).
        self.legacy_uncovered_keys = 0
        self.classifier_reloads_total = 0
        self.classifier_reload_failures_total = 0
        self.classifier_reload_failed = False
        # Imports (subscriber side): the status of each, and the startup gate.
        # True from the start for a sidecar without imports.
        self.imports: dict[str, dict] = {}
        self._notifications = {}
        self.imports_synced_latched = False
        self.imports_ready = True
        self._imports_waiting = False
        self._imports_reported = False
        # When the import loop last went through its imports (0 if never), and
        # the listener that hears of a new manifest before the poll.
        self.import_loop_last_run = 0.0
        self.import_events: dict = {
            "enabled": False,
            "connected": False,
            "connects_total": 0,
            "events_total": 0,
            "failures_total": 0,
        }

    def import_loop_ran(self) -> None:
        with self._lock:
            self.import_loop_last_run = time.time()

    def set_import_events(self, status) -> None:
        """Status of the event listener (:class:`state_mirror.events.EventsStatus`)."""
        with self._lock:
            self.import_events = dict(vars(status))

    def set_notification(self, name: str, snapshot) -> None:
        """Receive immutable snapshots, including retries between import checks."""
        with self._lock:
            if snapshot is None:
                self._notifications.pop(name, None)
            else:
                self._notifications[name] = snapshot

    def set_imports(self, statuses) -> None:
        """Status of every import, from the import loop, after each check.

        ``statuses`` are :class:`state_mirror.subscriber_loop.ImportStatus`.
        """
        with self._readiness_change():
            self.imports = {status.name: dict(vars(status)) for status in statuses}
            self._imports_waiting = any(s.required and not s.synced for s in statuses)
            self._imports_reported = True
            self._update_imports_gate()

    def _update_imports_gate(self) -> None:
        """Latch the import part of readiness, once the sidecar itself has been ready.

        Until then the gate follows the imports as they are, so a required
        import that a reload adds during the startup retries still holds
        ``/ready``; it is latched only when nothing waits and the rest of the
        startup gate has latched too.
        """
        if (
            self._imports_reported
            and self.readiness_latched
            and not self._imports_waiting
            and not self.claims_blocking
        ):
            self.imports_synced_latched = True
        self.imports_ready = self.imports_synced_latched or not self._imports_waiting

    def synced_imports_after_startup(self) -> set[str]:
        """Imports whose last good view can survive release of their owner."""
        with self._lock:
            if not self.imports_synced_latched:
                return set()
            return {name for name, status in self.imports.items() if status["synced"]}

    def set_publisher_epoch(self, epoch: int) -> None:
        with self._lock:
            self.publisher_epoch = epoch

    def mark_publisher_fenced(self) -> None:
        with self._lock:
            self.publisher_fenced = True

    def set_legacy_migration_pending(self, exports: int) -> None:
        with self._lock:
            self.legacy_migration_pending = exports

    def set_legacy_uncovered_keys(self, objects: int) -> None:
        with self._lock:
            self.legacy_uncovered_keys = objects

    def set_export_revision(self, export: str, revision: int) -> None:
        with self._lock:
            self.export_revisions[export] = revision

    def set_claims(
        self, conflicts: set[str], unowned: set[str], blocking: bool, new_rejections: int = 0
    ) -> None:
        """Result of the last claim: 1 for each export or import with a problem.

        A name that had a problem before and has none now stays in the output
        with 0, so an alert on the series resolves.
        """
        with self._readiness_change():
            for name in self.claim_conflicts:
                self.claim_conflicts[name] = 0
            for name in conflicts:
                self.claim_conflicts[name] = 1
            for name in self.imports_unowned:
                self.imports_unowned[name] = 0
            for name in unowned:
                self.imports_unowned[name] = 1
            self.claim_rejections_total += new_rejections
            self.claims_blocking = blocking
            self._update_imports_gate()

    def forget_export(self, export: str) -> None:
        with self._lock:
            self.export_revisions.pop(export, None)

    def record_classifier_reload(self) -> None:
        """A changed classifier was applied; the file on disk is the one in use."""
        with self._lock:
            self.classifier_reloads_total += 1
            self.classifier_reload_failed = False

    def record_classifier_reload_failure(self) -> None:
        """A changed classifier was refused; the previous one stays in use.

        Does not touch readiness: a bad change must not take a running pod out
        of service.
        """
        with self._lock:
            self.classifier_reload_failures_total += 1
            self.classifier_reload_failed = True

    def clear_classifier_reload_failure(self) -> None:
        """The file on disk is again the classifier in use."""
        with self._lock:
            self.classifier_reload_failed = False

    def mark_watching(
        self, watchdog_active: bool, *, all_required_armed: bool | None = None
    ) -> None:
        """Record observer state and re-evaluate the startup readiness gate."""
        with self._readiness_change():
            self.watchdog_active = watchdog_active
            self.required_watchers_armed = (
                watchdog_active if all_required_armed is None else all_required_armed
            )
            self._maybe_latch_ready()

    def mark_initial_reconcile(self, succeeded: bool) -> None:
        """Record the latest startup reconcile result and evaluate readiness."""
        with self._readiness_change():
            self.initial_reconcile_ok = succeeded
            self._maybe_latch_ready()

    def _maybe_latch_ready(self) -> None:
        watcher_gate = self.required_watchers_armed or self.allow_poll_only
        if self.initial_reconcile_ok and watcher_gate:
            self.readiness_latched = True
            self._update_imports_gate()

    def tick(self, dirty_depth: int, pending_deletes: int) -> None:
        with self._lock:
            self.loop_started = True
            self.last_loop_tick = time.monotonic()
            self.dirty_queue_depth = dirty_depth
            self.pending_deletes = pending_deletes

    def heartbeat(self) -> None:
        """Mark forward progress without touching the queue depths.

        Called from inside the long scan/drain loops so a slow backend (e.g. a
        high-latency apiserver on the ConfigMap path, or a large SQLite snapshot)
        keeps the liveness probe satisfied between ``tick`` calls. Without this a
        single scan that runs longer than ``LIVENESS_TIMEOUT_S`` would get the pod
        killed -- which would lose the emptyDir, the one thing we must never do.
        """
        with self._lock:
            self.loop_started = True
            self.last_loop_tick = time.monotonic()

    def record_read_ok(self) -> None:
        with self._lock:
            self.backend_reachable = True

    def record_write_ok(self) -> None:
        with self._lock:
            self.backend_reachable = True
            self.last_store_write = time.time()

    def record_store_down(self, reason: str = "other") -> None:
        self.record_error(reason, backend_unreachable=True)

    def record_error(self, reason: str = "other", *, backend_unreachable: bool) -> None:
        """Count a mirror failure and optionally mark the backend unavailable.

        Local I/O errors remain visible in the existing classified counter but
        must not fire the backend-unreachable signal. They still fail the
        startup reconcile through ``MirrorResult.succeeded``.
        """
        with self._lock:
            if backend_unreachable:
                self.backend_reachable = False
            if reason not in self.backend_errors:
                reason = "other"
            self.backend_errors[reason] += 1

    def mark_backend_unreachable(self) -> None:
        """Make a previously counted failure win final aggregate reachability."""
        with self._lock:
            self.backend_reachable = False

    def add_mirror_ops(self, n: int) -> None:
        with self._lock:
            self.mirror_ops_total += n

    def inc_watchdog_restarts(self) -> None:
        with self._lock:
            self.watchdog_restarts_total += 1

    def inc_full_scans(self) -> None:
        with self._lock:
            self.full_scans_total += 1

    def inc_events(self) -> None:
        with self._lock:
            self.events_total += 1

    def inc_dropped_events(self, n: int = 1) -> None:
        with self._lock:
            self.dropped_events_total += n

    def inc_unexpected_deletes(self, n: int = 1) -> None:
        """Count files gone from emptyDir but still present in the backend.

        Surfaces unobserved drift (HLD 5.3.7/5.3.9). The backend object is kept;
        this is observability only, so an "alive but silently drifting" pod is
        visible instead of failing closed.
        """
        with self._lock:
            self.unexpected_deletes_total += n

    def set_snapshot_duration(self, db: str, seconds: float) -> None:
        """Record the last online-backup wall-clock for a SQLite DB (HLD 5.3.4)."""
        with self._lock:
            self.snapshot_durations[db] = seconds

    def set_startup_callback(self, callback) -> None:
        """Attach the notifier before starting, or mark a hook enabled after startup."""
        with self._startup_lock:
            with self._lock:
                self._startup_callback = callback
                started = self.startup_marked
            if started and callback is not None:
                callback()

    @contextmanager
    def _readiness_change(self):
        with self._lock:
            yield
            if self.startup_marked or not _ready(vars(self), require_marker=False):
                return
            if self._startup_callback is None:
                self.startup_marked = True
                return

        # Serialize the first marker write with reconfiguration. A probe can
        # still take the health lock while the filesystem operation is pending.
        with self._startup_lock:
            with self._lock:
                if self.startup_marked:
                    return
                callback = self._startup_callback
            if callback is not None:
                callback()
            with self._lock:
                self.startup_marked = True

    def is_ready(self) -> bool:
        with self._lock:
            return _ready(vars(self))

    def is_alive(self, now: float | None = None, timeout: float = LIVENESS_TIMEOUT_S) -> bool:
        if now is None:
            now = time.monotonic()
        with self._lock:
            if not self.loop_started:
                return True
            return (now - self.last_loop_tick) <= timeout

    def snapshot(self) -> dict:
        with self._lock:
            # Skip private attrs (e.g. the lock) so the result is a clean,
            # serializable data-only snapshot.
            snap = {k: v for k, v in self.__dict__.items() if not k.startswith("_")}
            snap["backend_errors"] = dict(self.backend_errors)
            snap["snapshot_durations"] = dict(self.snapshot_durations)
            snap["export_revisions"] = dict(self.export_revisions)
            snap["claim_conflicts"] = dict(self.claim_conflicts)
            snap["imports_unowned"] = dict(self.imports_unowned)
            snap["imports"] = {name: dict(status) for name, status in self.imports.items()}
            snap["import_events"] = dict(self.import_events)
            snap["notifications"] = {
                name: {
                    "pending": int(status.state != "clear"),
                    "held": int(status.state == "held"),
                    "pending_since_timestamp_seconds": status.pending_since,
                    "attempts_total": status.attempts,
                    "failures_total": dict(status.failures),
                    "consecutive_failures": status.consecutive_failures,
                    "record_failures_total": status.record_failures,
                }
                for name, status in self._notifications.items()
            }
        return snap


# Reasons an import check can fail with, as in state_mirror.subscriber_loop
# (not imported: this module stays free of the classifier and the backends).
# Every reason is in the output from the start, so an alert on one resolves.
IMPORT_FAILURE_REASONS: tuple[str, ...] = (
    "config",
    "not_published",
    "manifest",
    "path",
    "body_missing",
    "body_mismatch",
    "publish_in_flight",
    "incomplete",
    "backend",
    "local",
    "stale_manifest",
    "internal",
)


def _render_imports(snap: dict, now: float, lines: list[str]) -> None:
    """Metrics of the subscriber side: one series per import."""
    imports = sorted(snap["imports"].items())

    def series(name: str, kind: str, help_text: str, value) -> None:
        lines.append(f"# HELP {name} {help_text}")
        lines.append(f"# TYPE {name} {kind}")
        for import_name, status in imports:
            lines.append(f'{name}{{import="{import_name}"}} {value(status)}')

    def applied(index: int):
        return lambda status: status["applied"][index] if status["applied"] else 0

    def lag(status) -> float:
        since = status["last_success_at"] or status["started_at"]
        return round(max(0.0, now - since), 3)

    series(
        "state_mirror_import_required",
        "gauge",
        "1 if the classifier marks the import as required",
        lambda status: int(status["required"]),
    )
    series(
        "state_mirror_import_synced",
        "gauge",
        "1 once, since the sidecar started, the whole view was compared with a complete "
        "manifest and equals it",
        lambda status: int(status["synced"]),
    )
    series(
        "state_mirror_import_complete",
        "gauge",
        "1 if the manifest that was applied last is complete (0 also before the first pass)",
        lambda status: int(bool(status["complete"])),
    )
    series(
        "state_mirror_import_incomplete",
        "gauge",
        "1 if the owner published an incomplete manifest; required initial sync waits",
        lambda status: int(status["complete"] is False),
    )
    series(
        "state_mirror_import_failing",
        "gauge",
        "1 if the last check of the import failed; the view keeps its last good copy",
        lambda status: int(status["failure"] is not None),
    )
    series(
        "state_mirror_import_applied_epoch",
        "gauge",
        "Epoch of the manifest that was applied last (0 if none)",
        applied(0),
    )
    series(
        "state_mirror_import_applied_revision",
        "gauge",
        "Revision of the manifest that was applied last (0 if none)",
        applied(1),
    )
    series(
        "state_mirror_import_lag_seconds",
        "gauge",
        "Seconds since the last check that succeeded, or since the import started if none "
        "did: how far the view may be behind its owner",
        lag,
    )
    series(
        "state_mirror_import_last_check_timestamp_seconds",
        "gauge",
        "Unix time of the last check that succeeded (0 if never)",
        lambda status: status["last_success_at"] or 0,
    )
    series(
        "state_mirror_import_last_applied_timestamp_seconds",
        "gauge",
        "Unix time a newer manifest was last applied (0 if never); old for an export "
        "that does not change",
        lambda status: status["last_applied_at"] or 0,
    )
    series(
        "state_mirror_import_last_verified_timestamp_seconds",
        "gauge",
        "Unix time every file of the view was last compared with the manifest (0 if never)",
        lambda status: status["last_verified_at"] or 0,
    )
    series(
        "state_mirror_import_passes_total",
        "counter",
        "Checks that compared the view with the manifest",
        lambda status: status["passes_total"],
    )
    series(
        "state_mirror_import_unchanged_checks_total",
        "counter",
        "Checks that found the manifest that was applied last and read nothing else",
        lambda status: status["unchanged_checks_total"],
    )
    series(
        "state_mirror_import_full_check_failures_total",
        "counter",
        "Full checks that failed; each is repeated at the next poll",
        lambda status: status["full_check_failures_total"],
    )

    lines.append("# HELP state_mirror_import_failures_total Failed checks of an import by reason")
    lines.append("# TYPE state_mirror_import_failures_total counter")
    for import_name, status in imports:
        counts = status["failures_total"]
        for reason in sorted(set(IMPORT_FAILURE_REASONS) | set(counts)):
            lines.append(
                f'state_mirror_import_failures_total{{import="{import_name}",reason="{reason}"}} '
                f"{counts.get(reason, 0)}"
            )

    lines.append(
        "# HELP state_mirror_import_files_total Files of the passes of an import: written, "
        "removed, or unchanged (already had the content the manifest lists; not written again)"
    )
    lines.append("# TYPE state_mirror_import_files_total counter")
    for import_name, status in imports:
        for result in ("removed", "unchanged", "written"):
            lines.append(
                f'state_mirror_import_files_total{{import="{import_name}",result="{result}"}} '
                f'{status[f"files_{result}_total"]}'
            )


def _render_notifications(snap: dict, lines: list[str]) -> None:
    imports = sorted(snap["imports"])
    if not imports:
        return
    hooks = snap["notifications"]
    prefix = "state_mirror_import_notify_"
    lines.append(f"# HELP {prefix}enabled 1 if this import has a notification hook")
    lines.append(f"# TYPE {prefix}enabled gauge")
    for name in imports:
        lines.append(f'{prefix}enabled{{import="{name}"}} {int(name in hooks)}')

    enabled = [name for name in imports if name in hooks]
    if not enabled:
        return
    for field, kind, description in (
        ("pending", "gauge", "1 during a change or while a notification is pending"),
        ("held", "gauge", "1 while waiting for a successful pass on a complete manifest"),
        (
            "pending_since_timestamp_seconds",
            "gauge",
            "Unix time of the oldest pending change, or 0",
        ),
        ("attempts_total", "counter", "Notification delivery attempts"),
        ("failures_total", "counter", "Failed notification attempts by reason"),
        ("consecutive_failures", "gauge", "Consecutive failed notification attempts"),
        ("record_failures_total", "counter", "Failures writing a notification record or marker"),
    ):
        metric = prefix + field
        lines.append(f"# HELP {metric} {description}")
        lines.append(f"# TYPE {metric} {kind}")
        for name in enabled:
            value = hooks[name][field]
            if field == "failures_total":
                for reason, count in value.items():
                    lines.append(f'{metric}{{import="{name}",reason="{reason}"}} {count}')
            else:
                lines.append(f'{metric}{{import="{name}"}} {value}')


def render_metrics(state: HealthState, now: float | None = None) -> str:
    """Render the Prometheus text exposition for the current state."""
    snap = state.snapshot()
    now = time.time() if now is None else now
    lines: list[str] = []

    def gauge(name: str, help_text: str, value) -> None:
        lines.append(f"# HELP {name} {help_text}")
        lines.append(f"# TYPE {name} gauge")
        lines.append(f"{name} {value}")

    def counter(name: str, help_text: str, value) -> None:
        lines.append(f"# HELP {name} {help_text}")
        lines.append(f"# TYPE {name} counter")
        lines.append(f"{name} {value}")

    # Derive readiness from the same snapshot (not a second is_ready() lock) so
    # the gauge is consistent with the rest of this scrape.
    ready = _ready(snap)
    gauge("state_mirror_ready", "1 if the sidecar is ready", int(ready))
    gauge(
        "state_mirror_poll_only_enabled",
        "1 if the unsupported poll-only readiness escape hatch is enabled",
        int(snap["allow_poll_only"]),
    )
    gauge(
        "state_mirror_backend_reachable",
        "1 if the latest backend activity completed without a backend failure",
        int(snap["backend_reachable"]),
    )
    gauge(
        "state_mirror_watchdog_active",
        "1 if the watchdog observer is running",
        int(snap["watchdog_active"]),
    )
    counter(
        "state_mirror_watchdog_restarts_total",
        "Times the watchdog observer stopped while running and was started again",
        snap["watchdog_restarts_total"],
    )
    gauge(
        "state_mirror_last_write_timestamp_seconds",
        "Unix time of the last successful store write (0 if never)",
        snap["last_store_write"],
    )
    gauge("state_mirror_dirty_queue_depth", "Entries pending mirror", snap["dirty_queue_depth"])
    gauge("state_mirror_pending_deletes", "Deletes pending propagation", snap["pending_deletes"])
    counter(
        "state_mirror_mirror_ops_total", "Total store write/delete ops", snap["mirror_ops_total"]
    )
    counter("state_mirror_full_scans_total", "Total full reconcile scans", snap["full_scans_total"])
    counter("state_mirror_events_total", "Total watchdog change/delete marks", snap["events_total"])
    counter(
        "state_mirror_dropped_events_total",
        "Delete marks dropped from a full bounded queue; backend copies remain "
        "and deleted files are recreated on restore unless removed manually",
        snap["dropped_events_total"],
    )
    counter(
        "state_mirror_unexpected_delete_total",
        "Files gone from emptyDir but still present in the backend (unobserved "
        "drift, HLD 5.3.7/5.3.9); the backend object is kept (it wins on ambiguity)",
        snap["unexpected_deletes_total"],
    )

    lines.append("# HELP state_mirror_backend_errors_total Backend op errors by classified reason")
    lines.append("# TYPE state_mirror_backend_errors_total counter")
    for reason, count in sorted(snap["backend_errors"].items()):
        lines.append(f'state_mirror_backend_errors_total{{reason="{reason}"}} {count}')

    lines.append(
        "# HELP state_mirror_snapshot_duration_seconds "
        "Wall-clock of the last SQLite online-backup snapshot per DB"
    )
    lines.append("# TYPE state_mirror_snapshot_duration_seconds gauge")
    for db, seconds in sorted(snap["snapshot_durations"].items()):
        lines.append(f'state_mirror_snapshot_duration_seconds{{db="{db}"}} {seconds}')

    gauge(
        "state_mirror_publisher_epoch",
        "Epoch this publisher took at start (0 when the classifier has no exports to share)",
        snap["publisher_epoch"],
    )
    gauge(
        "state_mirror_publisher_fenced",
        "1 if a newer publisher of the same owner took over and this one stopped writing",
        int(snap["publisher_fenced"]),
    )
    lines.append("# HELP state_mirror_export_revision Revision of the last export manifest written")
    lines.append("# TYPE state_mirror_export_revision gauge")
    for export, revision in sorted(snap["export_revisions"].items()):
        lines.append(f'state_mirror_export_revision{{export="{export}"}} {revision}')

    lines.append(
        "# HELP state_mirror_claim_conflict "
        "1 if another owner holds a shared path of this export, so it is not published"
    )
    lines.append("# TYPE state_mirror_claim_conflict gauge")
    for export, value in sorted(snap["claim_conflicts"].items()):
        lines.append(f'state_mirror_claim_conflict{{export="{export}"}} {value}')
    counter(
        "state_mirror_claim_rejections_total",
        "Ownership claims of this sidecar that were rejected",
        snap["claim_rejections_total"],
    )
    lines.append(
        "# HELP state_mirror_import_unowned 1 if no owner has claimed the export of this import"
    )
    lines.append("# TYPE state_mirror_import_unowned gauge")
    for name, value in sorted(snap["imports_unowned"].items()):
        lines.append(f'state_mirror_import_unowned{{import="{name}"}} {value}')
    gauge(
        "state_mirror_legacy_migration_pending",
        "Exports whose restore still reads the keys of the entries classifier",
        snap["legacy_migration_pending"],
    )
    gauge(
        "state_mirror_legacy_uncovered_keys",
        "Stored objects of the entries classifier that no export takes over (kept, not read)",
        snap["legacy_uncovered_keys"],
    )
    counter(
        "state_mirror_classifier_reloads_total",
        "Classifier changes applied while running, without a restart",
        snap["classifier_reloads_total"],
    )
    counter(
        "state_mirror_classifier_reload_failures_total",
        "Classifier changes refused while running; the previous classifier stayed in use",
        snap["classifier_reload_failures_total"],
    )
    gauge(
        "state_mirror_classifier_reload_failed",
        "1 if the classifier file on disk was refused and is not the classifier in use",
        int(snap["classifier_reload_failed"]),
    )

    gauge(
        "state_mirror_imports_ready",
        "1 once every required import was in sync (the import part of readiness); "
        "1 without imports",
        int(snap["imports_ready"]),
    )
    gauge(
        "state_mirror_import_loop_last_run_timestamp_seconds",
        "Unix time the import loop last went through its imports (0 if it does not run)",
        snap["import_loop_last_run"],
    )
    events = snap["import_events"]
    gauge(
        "state_mirror_import_events_enabled",
        "1 if the sidecar listens for manifest changes; 0 if it only polls",
        int(events["enabled"]),
    )
    gauge(
        "state_mirror_import_events_connected",
        "1 while the connection that announces manifest changes is up",
        int(events["connected"]),
    )
    counter(
        "state_mirror_import_events_connects_total",
        "Connections of the event listener; each is followed by a full check of every import",
        events["connects_total"],
    )
    counter(
        "state_mirror_import_events_received_total",
        "Announced manifest changes that matched an import",
        events["events_total"],
    )
    counter(
        "state_mirror_import_events_failures_total",
        "Connections of the event listener that failed",
        events["failures_total"],
    )
    _render_imports(snap, now, lines)
    _render_notifications(snap, lines)

    return "\n".join(lines) + "\n"


def handle_request(path: str, state: HealthState) -> tuple[int, str, bytes]:
    """Pure router: map a request path to ``(status, content_type, body)``."""
    if path == "/ready":
        if state.is_ready():
            return 200, "text/plain", b"ready\n"
        snap = state.snapshot()
        reasons = []
        for name, status in sorted(snap["imports"].items()):
            if not status["required"] or status["synced"]:
                continue
            if status["failure"] is not None:
                reason = status["failure"]
            elif snap["imports_unowned"].get(name):
                reason = "no owner has claimed the export"
            elif status["complete"] is False:
                reason = "incomplete at the owner"
            else:
                reason = "waiting for the first complete export"
            reasons.append(f"required import {name}: {reason}\n")
        return 503, "text/plain", ("not ready\n" + "".join(reasons)).encode()
    if path == "/healthz":
        if state.is_alive():
            return 200, "text/plain", b"ok\n"
        return 503, "text/plain", b"unhealthy\n"
    if path == "/metrics":
        return 200, "text/plain; version=0.0.4", render_metrics(state).encode("utf-8")
    return 404, "text/plain", b"not found\n"


def _make_handler(state: HealthState):
    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 - required by BaseHTTPRequestHandler
            path = self.path.split("?", 1)[0]
            status, content_type, body = handle_request(path, state)
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):  # silence default stderr access logging
            pass

    return _Handler


class HealthServer:
    """Runs :func:`handle_request` over HTTP in a daemon thread. Fail-soft."""

    def __init__(self, state: HealthState, port: int = DEFAULT_PORT, host: str = "0.0.0.0"):
        self.state = state
        self.port = port
        self.host = host
        self._httpd = None
        self._thread = None

    def start(self) -> bool:
        try:
            self._httpd = ThreadingHTTPServer((self.host, self.port), _make_handler(self.state))
        except OSError as exc:
            log.error("health server failed to bind %s:%d: %s", self.host, self.port, exc)
            return False
        self._thread = threading.Thread(
            target=self._httpd.serve_forever,
            name="state-mirror-health",
            daemon=True,
        )
        self._thread.start()
        log.info("health/metrics server listening on %s:%d", self.host, self.port)
        return True

    def stop(self) -> None:
        if self._httpd:
            self._httpd.shutdown()
            self._httpd.server_close()
