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

"""Per-import notification state and a single fair, interruptible sender.

The subscriber gets the hook for a pass once. It supplies hook.begin as the
before_change callback and calls hook.finish with the result or ImportFailed.
No subscriber or hook lock is held during HTTP.
"""

from __future__ import annotations

import logging
import random
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Callable, Iterable, Mapping

from state_mirror.classifier import Classifier, Import, Notify
from state_mirror.notify_http import FAILURES, Transport
from state_mirror.notify_record import Record, Startup
from state_mirror.subscriber import ImportFailed, ImportResult

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Snapshot:
    state: str
    kinds: frozenset[str]
    pending_since: float
    attempts: int
    failures: Mapping[str, int]
    retries: int
    coalesced: int
    consecutive_failures: int
    last_duration: float
    last_success: float
    notified: tuple[int, int] | None
    kinds_unknown: bool
    record_failures: int


@dataclass
class _Request:
    config: Notify
    generation: int
    sequence: int
    revision: tuple[int, int]
    # Changes that the response to this request cannot acknowledge.
    following: set[str] = field(default_factory=set)
    following_since: float = 0.0
    first_trigger: float | None = None


def _events(result: ImportResult | ImportFailed) -> set[str]:
    changes = result.changes if isinstance(result, ImportFailed) else result
    return {
        kind
        for kind, paths in (
            ("create", changes.created),
            ("update", changes.updated),
            ("delete", changes.removed),
        )
        if paths
    }


class Hook:
    """One enabled import. Keep pending work intact while a pass is applying."""

    def __init__(self, imported, generation, wake, clock, wall_clock, startup, record, on_change):
        self.lock = threading.Lock()
        self.name = imported.name
        self.identity = (imported.owner, imported.export, imported.destination)
        self.config = imported.notify
        self.generation = generation
        self._wake = wake
        self._clock = clock
        self._wall = wall_clock
        self._startup = startup
        self._record = record
        self._on_change = on_change
        self.record_failures = 0
        self._write_failed = False
        self.kinds_unknown = False
        self.retired = False
        self.sequence = 0
        self.revision = (0, 0)
        self.applying = False
        self._applying_since = 0.0
        self.state = "clear"
        self.kinds: set[str] = set()
        self.pending_since = 0.0
        self.first_trigger: float | None = None
        self.last_trigger = 0.0
        self.backoff_end = 0.0
        self._inflight: _Request | None = None
        self._ack_during_pass = False
        self.last_dispatch = 0
        self.attempts = self.retries = self.coalesced = self.consecutive_failures = 0
        self.failures = dict.fromkeys(FAILURES, 0)
        self.last_duration = self.last_success = 0.0
        self.notified: tuple[int, int] | None = None
        self._last_reason: str | None = None

    def _initial(self) -> bool:
        return (
            self._record is not None
            and not self._startup.started
            and self._record.root not in self._startup.marked
        )

    def recover(self) -> None:
        """A recovered record can never authorize a request until a complete pass."""
        if self._record is None:
            return
        try:
            data = self._record.load(self._wall())
        except (OSError, ValueError, RecursionError) as exc:
            log.warning("import %s: ignoring unreadable notification record: %s", self.name, exc)
            self._persist()
            return
        if data is None:
            return
        if not self._initial():
            self.kinds_unknown = data["kinds_unknown"] or data["state"] == "applying"
            self.kinds = set(data["kinds"]).intersection(self.config.events)
            if self.kinds_unknown or self.kinds:
                self.state = "held"
                self.pending_since = data["pending_since"]
                self.revision = data["epoch"], data["revision"]
        self._persist()

    def _persist(self) -> None:
        if self._record is None:
            return
        try:
            if self.state == "clear" and not self.applying:
                self._record.remove()
            else:
                self._record.save(
                    "applying" if self.applying else self.state,
                    self.kinds,
                    self.kinds_unknown,
                    self.revision,
                    self.pending_since or self._applying_since,
                )
        except OSError as exc:
            # Count an unwritable directory once per pass, even if both the
            # provisional write and its replacement fail.
            if not self._write_failed:
                self.record_failures += 1
                log.warning("import %s: cannot persist notification: %s", self.name, exc)
            self._write_failed = True
        else:
            self._write_failed = False

    def snapshot(self) -> Snapshot:
        with self.lock:
            return self._snapshot()

    def _snapshot(self) -> Snapshot:
        return Snapshot(
            "applying" if self.applying else self.state,
            frozenset(self.kinds),
            self.pending_since,
            self.attempts,
            MappingProxyType(self.failures.copy()),
            self.retries,
            self.coalesced,
            self.consecutive_failures,
            self.last_duration,
            self.last_success,
            self.notified,
            self.kinds_unknown,
            self.record_failures,
        )

    def publish(self) -> None:
        """Publish under the hook lock so older snapshots cannot arrive late."""
        if self._on_change is not None and not self.retired:
            self._on_change(self.name, self._snapshot())

    @contextmanager
    def _transition(self):
        with self.lock:
            try:
                yield
            finally:
                self.publish()

    def begin(self) -> None:
        with self._transition():
            if not self.retired:
                self.applying = True
                self._applying_since = self._wall()
                self._ack_during_pass = False
                self.sequence += 1
                self._write_failed = False
                self._persist()

    def finish(self, result: ImportResult | ImportFailed) -> None:
        """Only a successful complete pass can release held changes."""
        events = _events(result)
        with self._startup.lock, self._transition():
            if self.retired:
                return
            was_applying = self.applying
            self.applying = False
            complete = isinstance(result, ImportResult) and result.complete
            if events and self._initial() and not self.config.notify_on_initial_sync:
                self._clear()
                self._persist()
                return
            if not events and (was_applying or not complete or self.state != "held"):
                if was_applying:
                    self._persist()
                    self._wake.set()  # The first mutation failed. Resume the old schedule.
                return

            if isinstance(result, ImportResult):
                self.revision = (result.epoch, result.revision)
            matched = events.intersection(self.config.events)
            if matched:
                if self._ack_during_pass:
                    self._clear()
                if not self.kinds and not self.kinds_unknown:
                    self.pending_since = self._wall()
                self.kinds.update(matched)
                if self._inflight is not None:
                    if not self._inflight.following:
                        self._inflight.following_since = self._wall()
                    self._inflight.following.update(matched)
            if not self.kinds and not self.kinds_unknown:
                self._persist()
                return
            if not complete:
                if self.state != "held":
                    log.info("import %s: notification held until a complete pass", self.name)
                self.state = "held"
            elif matched or self.state == "held":
                if self.state == "held":
                    log.info("import %s: held notification released", self.name)
                self._trigger()
            self._persist()
            self._wake.set()

    def _trigger(self) -> None:
        now = self._clock()
        if self.first_trigger is None:
            self.first_trigger = now
        elif self.state == "owed":
            self.coalesced += 1
        self.state = "owed"
        self.sequence += 1
        self.last_trigger = now
        if self._inflight is not None and self._inflight.first_trigger is None:
            self._inflight.first_trigger = now

    def _clear(self) -> None:
        self.state = "clear"
        self.kinds.clear()
        self.kinds_unknown = False
        self.pending_since = 0.0
        self.first_trigger = None
        self._ack_during_pass = False
        self._reset_backoff()

    def _reset_backoff(self) -> None:
        self.backoff_end = 0.0
        self.consecutive_failures = 0
        self._last_reason = None

    def configure(self, config: Notify, generation: int) -> None:
        """Called under the hook lock during reload."""
        if self.config.url != config.url:
            self._reset_backoff()
        self.config = config
        self.generation = generation
        self.kinds.intersection_update(config.events)
        if not self.kinds and not self.kinds_unknown:
            self._clear()
        self._persist()

    def retire(self) -> None:
        self.retired = True
        if self._on_change is not None:
            self._on_change(self.name, None)
        self.applying = False
        self._clear()
        self._persist()

    def due(self) -> float | None:
        """The scheduler reads and claims work under the hook lock."""
        if self.applying or self.state != "owed" or self.first_trigger is None:
            return None
        delay = self.config.debounce_milliseconds / 1000
        debounce = min(self.last_trigger + delay, self.first_trigger + 10 * delay)
        return max(self.backoff_end, debounce)

    def dispatch(self, turn: int) -> _Request:
        self.last_dispatch = turn
        self.attempts += 1
        if self.consecutive_failures:
            self.retries += 1
        self._inflight = _Request(self.config, self.generation, self.sequence, self.revision)
        return self._inflight

    def answer(
        self, request: _Request, reason: str | None, now: float, duration: float, jitter
    ) -> None:
        with self._transition():
            self._inflight = None
            if self.retired or reason == "stopped":
                return
            self.last_duration = duration
            if reason:
                self.failures[reason] += 1
            if request.generation != self.generation:
                return
            if reason:
                self._fail(reason, now, jitter)
                return
            if self.consecutive_failures:
                log.info("import %s: notification recovered", self.name)
            self._reset_backoff()
            self.last_success = self._wall()
            self.notified = request.revision
            log.info(
                "import %s: notification acknowledged epoch %d revision %d",
                self.name,
                *request.revision,
            )
            if self.sequence == request.sequence and self.state == "owed":
                self._clear()
                self._persist()
            elif request.following:
                self.kinds_unknown = False
                self.kinds = request.following
                self.first_trigger = request.first_trigger
                self.pending_since = request.following_since
                self._persist()
            elif self.applying:
                # A later pass started but has yet to report its changes.
                # Its first matching event starts a fresh debounce window.
                self._ack_during_pass = True

    def _fail(self, reason: str, now: float, jitter) -> None:
        if self._last_reason != reason:
            log.warning("import %s: notification failed (%s)", self.name, reason)
            self._last_reason = reason
        base = min(60, 2 ** min(self.consecutive_failures, 6))
        self.consecutive_failures += 1
        self.backoff_end = now + min(60, base * jitter(0.8, 1.2))


class Notifier:
    """The registry lock precedes a hook lock. Only the worker calls step()."""

    def __init__(
        self,
        imports: Iterable[Import] | Classifier,
        *,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
        jitter: Callable[[float, float], float] = random.uniform,
        transport: Transport | None = None,
        generations: dict[str, int] | None = None,
        recover: bool = True,
        on_change: Callable[[str, Snapshot | None], None] | None = None,
    ):
        self._clock = clock
        self._wall = wall_clock
        self._jitter = jitter
        self._on_change = on_change
        self._transport = transport
        self._lock = threading.Lock()
        self._hooks: dict[str, Hook] = {}
        self._generations = generations if generations is not None else {}
        self._turn = 0
        self._wake = threading.Event()
        self._stopped = threading.Event()
        self._thread: threading.Thread | None = None
        # A classifier supplies the validated view layout. Bare imports are
        # for driving the state machine without a volume.
        self._classifier = imports if isinstance(imports, Classifier) else None
        self._startup = Startup(self._classifier.view_roots if self._classifier is not None else ())
        self.reconfigure(
            self._classifier.imports if self._classifier is not None else imports, recover=recover
        )

    def mark_started(self) -> None:
        with self._lock, self._startup.lock:
            failed = self._startup.mark()
            for hook in self._hooks.values():
                with hook.lock:
                    if hook._record is not None and hook._record.root in failed:
                        hook.record_failures += 1
                        hook.publish()

    def hook(self, name: str) -> Hook | None:
        with self._lock:
            return self._hooks.get(name)

    def reconfigure(self, imports: Iterable[Import], *, recover: bool = False) -> None:
        enabled = {item.name: item for item in imports if item.notify.enabled}
        with self._lock:
            for name, hook in list(self._hooks.items()):
                item = enabled.get(name)
                with hook.lock:
                    if item and hook.identity == (item.owner, item.export, item.destination):
                        if item.notify != hook.config:
                            self._generations[name] += 1
                            hook.configure(item.notify, self._generations[name])
                            hook.publish()
                        del enabled[name]
                    else:
                        hook.retire()
                        del self._hooks[name]
                        self._generations[name] += 1
            for name, item in enabled.items():
                generation = self._generations.get(name, 0) + 1
                self._generations[name] = generation
                record = Record(self._classifier, item) if self._classifier is not None else None
                hook = Hook(
                    item,
                    generation,
                    self._wake,
                    self._clock,
                    self._wall,
                    self._startup,
                    record,
                    self._on_change,
                )
                if recover:
                    hook.recover()
                else:
                    # Enabling an import at runtime starts clear, even when
                    # a previous process left a record while it was disabled.
                    hook._persist()
                hook.publish()
                self._hooks[name] = hook
        self._wake.set()

    def _pick(self, now: float) -> tuple[Hook | None, float | None]:
        """Oldest dispatch first, including ties in the monotonic clock."""
        selected = None
        deadline = None
        for hook in self._hooks.values():
            with hook.lock:
                due = hook.due()
                if due is None:
                    continue
                if due <= now:
                    if selected is None or hook.last_dispatch < selected.last_dispatch:
                        selected = hook
                elif deadline is None or due < deadline:
                    deadline = due
        return selected, deadline

    def step(self, now: float) -> float | None:
        """Run at most one request. Return the next time to check, or None to wait."""
        with self._lock:
            if self._stopped.is_set():
                return None
            hook, deadline = self._pick(now)
            if hook is None:
                return deadline
            with hook.lock:
                # A pass may have started since the scan.
                due = hook.due()
                if due is None or due > now:
                    return now
                self._turn += 1
                request = hook.dispatch(self._turn)
                hook.publish()
            # Create the wake-up pair under the registry lock so stop() cannot
            # miss it. Descriptor exhaustion must not terminate the worker.
            if self._transport is None:
                try:
                    self._transport = Transport()
                except OSError:
                    hook.answer(request, "internal", now, 0.0, self._jitter)
                    return now

        started = self._clock()
        try:
            reason = self._transport.post(request.config.url, request.config.timeout_seconds)
        except Exception:
            reason = "internal"
        duration = self._clock() - started
        hook.answer(request, reason, now + duration, duration, self._jitter)
        return now  # Check for other eligible imports before sleeping.

    def start(self) -> None:
        with self._lock:
            previous = self._thread if self._stopped.is_set() else None
        # stop(0) has already interrupted the transport. Let the previous
        # worker close it before clearing the stop event for a new worker.
        if previous is not None:
            previous.join()
        with self._lock:
            if self._thread is previous and self._stopped.is_set():
                self._thread = None
                self._transport = None
                self._stopped.clear()
            if self._thread is not None or not self._hooks:
                return
            self._thread = threading.Thread(target=self._run, name="import-notifier", daemon=True)
            self._thread.start()

    def _run(self) -> None:
        try:
            while True:
                self._wake.clear()
                with self._lock:
                    if self._stopped.is_set():
                        return
                    if not self._hooks:
                        # The last hook was disabled. An outstanding POST has
                        # finished. A concurrent enable can start a fresh worker.
                        self._close_transport()
                        self._thread = None
                        return
                due = self.step(self._clock())
                self._wake.wait(None if due is None else max(0, due - self._clock()))
        finally:
            with self._lock:
                if self._thread is threading.current_thread():
                    self._close_transport()

    def _close_transport(self) -> None:
        if self._transport is not None:
            self._transport.close()
            self._transport = None

    def stop(self, timeout: float = 5.0) -> None:
        with self._lock:
            self._stopped.set()
            self._wake.set()
            if self._transport is not None:
                self._transport.stop()
            worker = self._thread
        if worker is not None:
            worker.join(timeout)
        elif self._transport is not None:
            self._transport.close()
