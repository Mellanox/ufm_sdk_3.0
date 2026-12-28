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

"""Keep the views of a classifier's imports up to date.

:class:`Subscriber` repeats the single pass of :mod:`state_mirror.subscriber`
for every import, in its own thread:

* **poll** (default every 2 seconds): read the owner's manifest. When it is the
  manifest that was applied last, nothing else is read. When it is newer, the
  pass runs. When it is older, it is refused;
* **full check** (default every 60 seconds): run the pass whatever the manifest
  says. The pass compares every local file with the manifest by content, so a
  view file that was changed or removed by hand is repaired. The first check
  of an import is a full one, and so is every check after a full one that
  failed: a poll that finds the manifest unchanged never stands in for it.

Something that hears of a change sooner than the poll calls :meth:`Subscriber.wake`
or :meth:`Subscriber.wake_manifest`. It only brings the next check forward; what
the view becomes is decided by the manifest alone. A caller that may have missed
changes (it was just connected, or connected again) asks for a full check.

Backend failures before placement leave the view intact. A local failure can
leave a partially updated view. The next pass reconciles it, and any pending
notification waits for a successful pass on a complete manifest.

**Checkpoint.** The (epoch, revision) of the manifest that was applied last is
kept per import in ``<view root>/.state-mirror/checkpoint/<import>.json``. It is
on the volume of the view it describes: a restarted sidecar container finds
both, and a new pod starts with neither. A manifest with a lower (epoch,
revision) than the checkpoint is not applied at once: it may come from an old
copy of the owner that has not stopped yet. The view keeps the last good copy
and the import reports ``stale_manifest``. When the manifest is still older
after ``stale_reset_after_s`` (default 5 minutes), the owner's state in the
backend was lost and it started again (the backend was flushed, or the owner
was installed again): the import starts over from that manifest, as on its
first check, and the checkpoint moves back to it.

**Publication in flight.** The owner writes bodies first and the manifest after
them, so a check can find a body that is newer than the manifest it read. The
check is repeated at once a few times. When it keeps failing over several
polls the publisher has probably stopped between the two writes, and the
failure is reported as a warning.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
import weakref
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field, replace
from typing import Callable, Optional

from state_mirror import keys
from state_mirror.classifier import Classifier, Import
from state_mirror.health import HealthState
from state_mirror.notifier import Hook, Notifier
from state_mirror.store import Store
from state_mirror.subscriber import (
    PRIVATE_DIR,
    REASON_BACKEND,
    REASON_BODY_MISMATCH,
    REASON_BODY_MISSING,
    REASON_CONFIG,
    REASON_INCOMPLETE,
    REASON_INTERNAL,
    REASON_LOCAL,
    REASON_MANIFEST,
    REASON_NOT_PUBLISHED,
    REASON_PATH,
    REASON_PUBLISH_IN_FLIGHT,
    ImportFailed,
    ImportResult,
    ImportRetired,
    import_layout,
    import_once,
    open_private_dir,
    read_import_manifest,
)

log = logging.getLogger(__name__)

DEFAULT_POLL_INTERVAL_S = 2.0
DEFAULT_RECONCILE_INTERVAL_S = 60.0
# How long a manifest older than the one applied is refused before the owner is
# taken to have started again with an empty backend.
DEFAULT_STALE_RESET_AFTER_S = 300.0

CHECKPOINT_DIR = "checkpoint"
CHECKPOINT_SCHEMA_VERSION = 1

# The manifest is older than the one that was applied last.
REASON_STALE_MANIFEST = "stale_manifest"

# A check that finds a publication in flight is repeated at once this many
# times, with this pause, before it counts as failed.
IN_FLIGHT_RETRIES = 3
IN_FLIGHT_RETRY_PAUSE_S = 0.2
# Every reason a check can fail with: the label values of the failure counter.
FAILURE_REASONS: tuple[str, ...] = (
    REASON_CONFIG,
    REASON_NOT_PUBLISHED,
    REASON_MANIFEST,
    REASON_PATH,
    REASON_BODY_MISSING,
    REASON_BODY_MISMATCH,
    REASON_PUBLISH_IN_FLIGHT,
    REASON_INCOMPLETE,
    REASON_BACKEND,
    REASON_LOCAL,
    REASON_STALE_MANIFEST,
    REASON_INTERNAL,
)

# After this many failed checks in a row a publication in flight is reported as
# a warning: the publisher has probably stopped between its two writes.
IN_FLIGHT_WARN_AFTER = 5


@dataclass(frozen=True)
class Targets:
    """What the imports of a classifier read: its deployment and (owner, export) pairs."""

    deployment_id: str
    exports: frozenset[tuple[str, str]]

    @property
    def owners(self) -> frozenset[str]:
        return frozenset(owner for owner, _export in self.exports)


@dataclass
class ImportStatus:
    """Where one import stands. Read by readiness and metrics."""

    name: str
    # Whether the classifier marks the import as required.
    required: bool = False
    # (epoch, revision) of the manifest that was applied last; None before the first.
    applied: Optional[tuple[int, int]] = None
    # Whether that manifest was complete; None until a pass ran in this process.
    complete: Optional[bool] = None
    # Since this process started, a pass compared every file of the view with a
    # complete manifest and left the view equal to it. A checkpoint of an
    # earlier run does not count: it says what was applied, not what is there.
    synced: bool = False
    # Wall-clock times. ``started_at``: since when this import is checked.
    # ``last_success_at``: the last check that succeeded. It found the manifest
    # that was applied last, or ran the pass. A full check that failed is
    # repeated at every poll until it succeeds, so no check succeeds while the
    # view is known to differ from the manifest: the time since the last
    # success is how far the view may be behind.
    # ``last_applied_at``: the last time a newer manifest was applied.
    # ``last_verified_at``: the last pass, which compares every file of the
    # view with the manifest.
    started_at: float = 0.0
    last_success_at: Optional[float] = None
    last_applied_at: Optional[float] = None
    last_verified_at: Optional[float] = None
    # Reason of the last check if it failed, else None.
    failure: Optional[str] = None
    # Failed checks since the last successful one.
    consecutive_failures: int = 0
    failures_total: dict[str, int] = field(default_factory=dict)
    full_check_failures_total: int = 0
    # Checks that ran the pass, and checks that did not need to: the manifest
    # was the one applied last.
    passes_total: int = 0
    unchanged_checks_total: int = 0
    # What the passes did, file by file. ``unchanged``: the file already had the
    # content the manifest lists, so it was not written again (its mode is set
    # right without writing it). ``written``: created or replaced.
    files_unchanged_total: int = 0
    files_written_total: int = 0
    files_removed_total: int = 0


@dataclass
class _State:
    imported: Import
    status: ImportStatus
    hook: Optional[Hook] = None
    checkpoint_loaded: bool = False
    # The revision in ``status.applied`` is in the view but its checkpoint is
    # not written yet (the write failed): written again before anything else.
    checkpoint_owed: bool = False
    next_full: float = 0.0  # monotonic; 0 makes the first check a full one
    # A full check was asked for (see wake); cleared when one starts.
    force_full: bool = False
    warned_in_flight: bool = False
    # Monotonic time of the first of the checks in a row that found a manifest
    # older than the one applied; None when the last check did not.
    stale_since: Optional[float] = None
    # The import was removed or changed by a reload: its pass must not change
    # the view any more. ``changing`` is held while a pass changes the view.
    retired: bool = False
    changing: threading.Lock = field(default_factory=threading.Lock)


class Subscriber:
    """Runs the imports of one classifier. Thread-safe."""

    def __init__(
        self,
        classifier: Classifier,
        store: Store,
        *,
        poll_interval_s: float = DEFAULT_POLL_INTERVAL_S,
        reconcile_interval_s: float = DEFAULT_RECONCILE_INTERVAL_S,
        stale_reset_after_s: float = DEFAULT_STALE_RESET_AFTER_S,
        monotonic: Callable[[], float] = time.monotonic,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
        on_status: Optional[Callable[[list[ImportStatus]], None]] = None,
        on_run: Optional[Callable[[], None]] = None,
        health: Optional[HealthState] = None,
    ):
        if poll_interval_s <= 0 or reconcile_interval_s <= 0:
            raise ValueError("the poll and the reconcile interval must be positive")
        if stale_reset_after_s < 0:
            raise ValueError("the stale reset time cannot be negative")
        self._store = store
        self.poll_interval_s = poll_interval_s
        self.reconcile_interval_s = reconcile_interval_s
        self.stale_reset_after_s = stale_reset_after_s
        self._monotonic = monotonic
        self._clock = clock
        self._sleep = sleep
        self._health = health
        self._notifier: Optional[Notifier] = None
        self._draining = None
        self._generations: dict[str, int] = {}
        self._standalone_started = False
        self._on_status = on_status
        self._on_run = on_run
        self._lock = threading.Lock()
        self._report_lock = threading.Lock()
        self._classifier = None  # Only initial configuration recovers notification records.
        self._states: dict[str, _State] = {}
        self._wakeup = threading.Event()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.reconfigure(classifier)

    # --- configuration ---------------------------------------------------

    def reconfigure(self, classifier: Classifier) -> None:
        """Switch to the imports of ``classifier`` (a reload).

        An import that did not change keeps its state. A new or changed import
        starts with a full check. The files of an import that was removed stay
        in its view: the application may still be reading them.
        """
        with self._lock:
            states: dict[str, _State] = {}
            for imported in classifier.imports:
                current = self._states.get(imported.name)
                if current is not None and (
                    current.imported == imported
                    or (
                        current.imported.notify.enabled == imported.notify.enabled
                        and replace(current.imported, notify=imported.notify) == imported
                    )
                ):
                    # URL and filter changes do not invalidate a sync or its checkpoint.
                    current.imported = imported
                    states[imported.name] = current
                else:
                    states[imported.name] = _State(
                        imported,
                        ImportStatus(
                            imported.name, required=imported.required, started_at=self._clock()
                        ),
                    )
            removed = sorted(set(self._states) - set(states))
            replaced = [old for name, old in self._states.items() if states.get(name) is not old]
            for old in replaced:
                old.retired = True
            self._configure_notifications(classifier, states)
            self._classifier = classifier
            self._states = states
        for name in removed:
            log.info("import %s was removed from the classifier; its view is left as it is", name)
        self._report()
        # A pass that waits for the backend stops before it changes the view. A
        # pass that is changing it is waited for, so that when this returns
        # nothing writes to the view of an import that is gone. The wait is for
        # local file operations only: the backend is not read under this lock.
        for old in replaced:
            with old.changing:
                pass
        self._wakeup.set()

    def _configure_notifications(self, classifier: Classifier, states: dict[str, _State]) -> None:
        """Called under the subscriber lock. Never wait for a request on reload."""
        enabled = any(item.notify.enabled for item in classifier.imports)
        notifier = self._notifier
        if not enabled:
            if notifier is not None:
                notifier.reconfigure(())
                if self._health is not None:
                    self._health.set_startup_callback(None)
                # The last POST may still be in flight. Reuse its worker if
                # re-enabled before it exits, and let stop() interrupt it.
                self._draining = weakref.ref(notifier)
                self._notifier = None
            return

        if notifier is None and self._draining is not None:
            notifier = self._draining()
            self._draining = None
        if notifier is None:
            notifier = Notifier(
                classifier,
                clock=self._monotonic,
                wall_clock=self._clock,
                generations=self._generations,
                recover=self._classifier is None,
                on_change=self._health.set_notification if self._health is not None else None,
            )
        else:
            notifier.reconfigure(classifier.imports)
        if self._notifier is None:
            self._notifier = notifier
            if self._health is not None:
                self._health.set_startup_callback(notifier.mark_started)
            elif self._standalone_started:
                notifier.mark_started()
        for name, state in states.items():
            hook = notifier.hook(name)
            if hook is not None and hook is not state.hook and hook.snapshot().state == "held":
                # Same as wake(name, full=True) under the lock. Reconfigure
                # wakes the loop once all new states have been installed.
                state.force_full = True
            state.hook = hook
        if self._thread is not None and not self._stop.is_set():
            notifier.start()

    @contextmanager
    def _changes(self, state: _State):
        """Held by a pass while it changes the view of ``state``."""
        with state.changing:
            if state.retired:
                raise ImportRetired(state.imported.name)
            yield

    # --- the loop --------------------------------------------------------

    def start(self) -> None:
        """Start the thread that checks the imports until :meth:`stop`."""
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            if self._notifier is not None:
                self._notifier.start()
            self._thread = threading.Thread(
                target=self._run, name="state-mirror-imports", daemon=True
            )
            self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        deadline = time.monotonic() + timeout
        self._stop.set()
        self._wakeup.set()
        with self._lock:
            thread = self._thread
            notifier = self._notifier
            if notifier is None and self._draining is not None:
                notifier = self._draining()
        if notifier is not None:
            notifier.stop(max(0, deadline - time.monotonic()))
        if thread is not None:
            thread.join(max(0, deadline - time.monotonic()))
            with self._lock:
                if not thread.is_alive() and self._thread is thread:
                    self._thread = None

    def wake(self, name: Optional[str] = None, *, full: bool = False) -> None:
        """Check ``name``, or every import, now instead of at the next poll.

        With ``full`` the check is a full one: the view is compared with the
        manifest also when the manifest is the one that was applied last.
        """
        if full:
            with self._lock:
                for state in self._states.values():
                    if name is None or state.imported.name == name:
                        state.force_full = True
        self._wakeup.set()

    def manifest_keys(self) -> frozenset[str]:
        """Backend keys of the manifests the imports read."""
        with self._lock:
            return frozenset(self._manifest_key(state.imported) for state in self._states.values())

    def targets(self) -> "Targets":
        """Deployment and (owner, export) pairs the imports read, for the event listener."""
        with self._lock:
            return Targets(
                self._classifier.deployment_id or "",
                frozenset(
                    (state.imported.owner.label, state.imported.export)
                    for state in self._states.values()
                ),
            )

    def wake_manifest(self, key: str) -> bool:
        """Check now the imports that read the manifest ``key``; False if none does."""
        with self._lock:
            known = any(
                self._manifest_key(state.imported) == key for state in self._states.values()
            )
        if known:
            self._wakeup.set()
        return known

    def _manifest_key(self, imported: Import) -> str:
        return keys.manifest_key(
            self._classifier.deployment_id, imported.owner.label, imported.export
        )

    def _run(self) -> None:
        log.info(
            "import loop started: %d import(s), poll every %.1fs, full check every %.1fs",
            len(self._states),
            self.poll_interval_s,
            self.reconcile_interval_s,
        )
        while not self._stop.is_set():
            # Cleared before the checks, so a wake during them is not lost.
            self._wakeup.clear()
            if self._stop.is_set():
                return
            try:
                self.run_once()
            except Exception:
                log.exception("import loop iteration failed; retrying")
            if self._on_run is not None:
                self._on_run()
            self._wakeup.wait(timeout=self.poll_interval_s)

    def run_once(self, now: Optional[float] = None) -> None:
        """Check every import once; a full check for those whose time has come."""
        now = self._monotonic() if now is None else now
        with self._lock:
            names = list(self._states)
        for name in names:
            with self._lock:
                state = self._states.get(name)
                if state is None:
                    continue
                full = state.force_full or now >= state.next_full
                state.force_full = False
            succeeded = self._checked(name, full)
            if not full:
                continue
            with self._lock:
                if succeeded:
                    state.next_full = now + self.reconcile_interval_s
                else:
                    # A full check that failed is owed, whether it was a
                    # scheduled one or one that was asked for: the next check
                    # is full again.
                    state.force_full = True

    # --- one check of one import -----------------------------------------

    def check(self, name: str, *, full: bool = False) -> Optional[ImportResult]:
        """Bring the view of ``name`` up to date; never raises.

        Returns what the pass did, or ``None`` when no pass ran: the manifest
        is the one applied last (and ``full`` is not set), or the check failed.
        """
        return self._run_check(name, full)[1]

    def _checked(self, name: str, full: bool) -> bool:
        return self._run_check(name, full)[0]

    def _run_check(self, name: str, full: bool) -> tuple[bool, Optional[ImportResult]]:
        with self._lock:
            state = self._states.get(name)
            classifier = self._classifier
        if state is None:
            return False, None
        try:
            result = self._check(state, classifier, full)
        except ImportRetired:
            log.info("import %s was removed or changed during a check; nothing was applied", name)
            return False, None
        except ImportFailed as failure:
            self._failed(state, failure.reason, str(failure), full)
            self._report(checked=True)
            return False, None
        except Exception as exc:
            log.exception("import %s: check failed unexpectedly", name)
            self._failed(state, REASON_INTERNAL, str(exc), full)
            self._report(checked=True)
            return False, None
        self._succeeded(state, result)
        self._report(checked=True)
        return True, result

    def _check(self, state: _State, classifier: Classifier, full: bool) -> Optional[ImportResult]:
        imported = state.imported
        for attempt in range(IN_FLIGHT_RETRIES + 1):
            manifest = read_import_manifest(self._store, classifier, imported, quiet=True)
            if not state.checkpoint_loaded:
                state.status.applied = _read_checkpoint(classifier, imported)
                state.checkpoint_loaded = True
            found = (manifest.epoch, manifest.revision)
            applied = state.status.applied
            if applied is not None and found < applied:
                now = self._monotonic()
                if state.stale_since is None:
                    state.stale_since = now
                if now - state.stale_since < self.stale_reset_after_s:
                    raise ImportFailed(
                        imported.name,
                        REASON_STALE_MANIFEST,
                        f"the manifest has revision {manifest.revision} "
                        f"(epoch {manifest.epoch}), older than revision {applied[1]} "
                        f"(epoch {applied[0]}) that was applied; it is not applied",
                    )
                log.warning(
                    "import %s: the manifest has stayed older than the one applied for "
                    "%.0f seconds (revision %d epoch %d, applied revision %d epoch %d); "
                    "the owner started again with an empty backend, the import starts over",
                    imported.name,
                    now - state.stale_since,
                    manifest.revision,
                    manifest.epoch,
                    applied[1],
                    applied[0],
                )
                applied = None
            else:
                state.stale_since = None
            if found == applied and not full:
                if state.checkpoint_owed:
                    self._persist_checkpoint(state, classifier, imported)
                return None
            try:
                result = import_once(
                    self._store,
                    classifier,
                    imported,
                    manifest=manifest,
                    quiet=True,
                    guard=lambda: self._changes(state),
                    before_change=state.hook.begin if state.hook is not None else None,
                )
            except ImportFailed as failure:
                if state.hook is not None:
                    state.hook.finish(failure)
                if failure.reason != REASON_PUBLISH_IN_FLIGHT or attempt == IN_FLIGHT_RETRIES:
                    raise
                # The owner is between its two writes; its manifest follows.
                self._sleep(IN_FLIGHT_RETRY_PAUSE_S)
                continue
            if state.hook is not None:
                # Report the view even if persisting its checkpoint fails.
                state.hook.finish(result)
            if found != applied:
                # The view holds this revision now: remember it before the
                # checkpoint is written, so a failed write cannot let an older
                # manifest overwrite the view (the write is retried).
                with self._lock:
                    state.status.applied = found
                    state.status.last_applied_at = self._clock()
                    state.checkpoint_owed = True
            if state.checkpoint_owed:
                self._persist_checkpoint(state, classifier, imported)
            return result
        raise AssertionError("unreachable")  # pragma: no cover

    def _persist_checkpoint(self, state: _State, classifier: Classifier, imported: Import) -> None:
        """Write the checkpoint of what was applied; a failure is reported and retried."""
        applied = state.status.applied
        if applied is None:  # pragma: no cover - checkpoint_owed implies an applied revision
            return
        try:
            with self._changes(state):
                _write_checkpoint(classifier, imported, applied)
        except OSError as exc:
            raise ImportFailed(
                imported.name, REASON_LOCAL, f"cannot write the checkpoint: {exc}"
            ) from exc
        state.checkpoint_owed = False

    def _succeeded(self, state: _State, result: Optional[ImportResult]) -> None:
        status = state.status
        synced = False
        with self._lock:
            recovered = status.failure
            was_complete = status.complete
            status.failure = None
            status.consecutive_failures = 0
            status.last_success_at = self._clock()
            if result is None:
                status.unchanged_checks_total += 1
            else:
                # The pass compared every file of the view with the manifest.
                status.passes_total += 1
                status.last_verified_at = status.last_success_at
                status.complete = result.complete
                if result.complete and not status.synced:
                    status.synced = True
                    synced = True
                status.files_unchanged_total += result.unchanged
                status.files_written_total += len(result.created) + len(result.updated)
                status.files_removed_total += len(result.removed)
            state.warned_in_flight = False
        if result is not None and not result.complete and was_complete is not False:
            log.warning(
                "import %s: incomplete at the owner; available files were applied, "
                "nothing was removed; required startup waits for a complete export",
                status.name,
            )
        if synced:
            log.info(
                "import %s is in sync: the view equals the complete manifest of revision %s, "
                "epoch %s",
                status.name,
                status.applied[1] if status.applied else "none",
                status.applied[0] if status.applied else "none",
            )
        if recovered is not None:
            log.info(
                "import %s recovered (was failing: %s); revision %s, epoch %s",
                status.name,
                recovered,
                status.applied[1] if status.applied else "none",
                status.applied[0] if status.applied else "none",
            )

    def _failed(self, state: _State, reason: str, message: str, full: bool = False) -> None:
        status = state.status
        with self._lock:
            changed = status.failure != reason
            status.failure = reason
            status.consecutive_failures += 1
            if full:
                status.full_check_failures_total += 1
            status.failures_total[reason] = status.failures_total.get(reason, 0) + 1
            failures = status.consecutive_failures
        # One line when the import starts failing or fails in another way, not
        # one per poll.
        if reason == REASON_PUBLISH_IN_FLIGHT:
            if changed:
                log.info("%s; the view is unchanged, waiting for the owner's manifest", message)
            if failures >= IN_FLIGHT_WARN_AFTER and not state.warned_in_flight:
                state.warned_in_flight = True
                log.warning(
                    "%s; this has not ended after %d checks: the publisher may have stopped "
                    "between writing the file and its manifest",
                    message,
                    failures,
                )
        elif changed:
            log.warning("%s", message)

    # --- for readiness and metrics ---------------------------------------

    def _report(self, *, checked: bool = False) -> None:
        # The copy and its delivery are one step, so reports reach ``on_status``
        # in the order they were taken: a copy taken before a reload cannot
        # arrive after the reload's own report and hide an import it added.
        with self._report_lock:
            statuses = list(self.status().values())
            if self._health is not None:
                self._health.set_imports(statuses)
            elif (
                not self._standalone_started
                and checked
                and all(s.synced or not s.required for s in statuses)
            ):
                # A standalone subscriber has no mirror startup setter.
                with self._lock:
                    self._standalone_started = True
                    if self._notifier is not None:
                        self._notifier.mark_started()
            if self._on_status is not None:
                self._on_status(statuses)

    def status(self) -> dict[str, ImportStatus]:
        """A copy of the status of every import, by name."""
        with self._lock:
            return {
                name: ImportStatus(
                    name=state.status.name,
                    required=state.status.required,
                    applied=state.status.applied,
                    complete=state.status.complete,
                    synced=state.status.synced,
                    started_at=state.status.started_at,
                    last_applied_at=state.status.last_applied_at,
                    last_verified_at=state.status.last_verified_at,
                    full_check_failures_total=state.status.full_check_failures_total,
                    last_success_at=state.status.last_success_at,
                    failure=state.status.failure,
                    consecutive_failures=state.status.consecutive_failures,
                    failures_total=dict(state.status.failures_total),
                    passes_total=state.status.passes_total,
                    unchanged_checks_total=state.status.unchanged_checks_total,
                    files_unchanged_total=state.status.files_unchanged_total,
                    files_written_total=state.status.files_written_total,
                    files_removed_total=state.status.files_removed_total,
                )
                for name, state in self._states.items()
            }


# --- checkpoint ---------------------------------------------------------------


def checkpoint_path(view_root: str, name: str) -> str:
    """File that holds the checkpoint of the import ``name``."""
    return os.path.join(view_root, PRIVATE_DIR, CHECKPOINT_DIR, name + ".json")


def _identity(classifier: Classifier, imported: Import) -> dict:
    """What a checkpoint belongs to. A checkpoint of anything else is not used."""
    return {
        "deployment_id": classifier.deployment_id,
        "owner": imported.owner.label,
        "export": imported.export,
        "destination": os.path.normpath(imported.destination),
    }


def _read_checkpoint(classifier: Classifier, imported: Import) -> Optional[tuple[int, int]]:
    """The applied (epoch, revision) of ``imported``; ``None`` when there is none.

    A file that cannot be read, or that belongs to another owner, export or
    destination, counts as no checkpoint: the next pass then compares every
    file of the view with the manifest, which is always safe.
    """
    view_root, _parts = import_layout(classifier, imported)
    try:
        dir_fd = open_private_dir(view_root, CHECKPOINT_DIR)
    except OSError as exc:
        log.warning("import %s: cannot open the checkpoint directory: %s", imported.name, exc)
        return None
    try:
        try:
            fd = os.open(
                imported.name + ".json", os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0), dir_fd=dir_fd
            )
        except FileNotFoundError:
            return None
        with os.fdopen(fd, "rb") as handle:
            data = json.loads(handle.read())
        if not isinstance(data, dict) or data.get("schema_version") != CHECKPOINT_SCHEMA_VERSION:
            raise ValueError("unknown checkpoint format")
        if {key: data.get(key) for key in _identity(classifier, imported)} != _identity(
            classifier, imported
        ):
            log.info(
                "import %s: the checkpoint is of another owner, export or destination; "
                "starting without one",
                imported.name,
            )
            return None
        epoch, revision = data["epoch"], data["revision"]
        if type(epoch) is not int or type(revision) is not int:
            raise ValueError("epoch and revision must be integers")
        return epoch, revision
    except (OSError, ValueError, KeyError) as exc:
        log.warning(
            "import %s: the checkpoint cannot be used (%s); starting without one",
            imported.name,
            exc,
        )
        return None
    finally:
        os.close(dir_fd)


def _write_checkpoint(classifier: Classifier, imported: Import, applied: tuple[int, int]) -> None:
    """Record ``applied`` for ``imported``: temporary file, sync, rename."""
    view_root, _parts = import_layout(classifier, imported)
    body = json.dumps(
        {
            "schema_version": CHECKPOINT_SCHEMA_VERSION,
            **_identity(classifier, imported),
            "epoch": applied[0],
            "revision": applied[1],
        },
        sort_keys=True,
    ).encode()
    name = imported.name + ".json"
    temporary = "." + name + ".tmp"
    dir_fd = open_private_dir(view_root, CHECKPOINT_DIR)
    try:
        with suppress(FileNotFoundError):
            os.unlink(temporary, dir_fd=dir_fd)
        fd = os.open(
            temporary,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
            0o600,
            dir_fd=dir_fd,
        )
        with os.fdopen(fd, "wb") as handle:
            handle.write(body)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
    finally:
        os.close(dir_fd)


def subscriber_from_env(
    classifier: Classifier,
    store: Store,
    *,
    on_status: Optional[Callable[[list[ImportStatus]], None]] = None,
    on_run: Optional[Callable[[], None]] = None,
    health: Optional[HealthState] = None,
) -> Subscriber:
    """A subscriber with the intervals of the environment."""
    return Subscriber(
        classifier,
        store,
        on_status=on_status,
        on_run=on_run,
        health=health,
        poll_interval_s=float(
            os.environ.get("STATE_MIRROR_IMPORT_POLL_SECONDS", DEFAULT_POLL_INTERVAL_S)
        ),
        reconcile_interval_s=float(
            os.environ.get("STATE_MIRROR_IMPORT_RECONCILE_SECONDS", DEFAULT_RECONCILE_INTERVAL_S)
        ),
        stale_reset_after_s=float(
            os.environ.get("STATE_MIRROR_IMPORT_STALE_RESET_SECONDS", DEFAULT_STALE_RESET_AFTER_S)
        ),
    )
