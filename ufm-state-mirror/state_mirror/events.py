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

"""Hear of a new export manifest sooner than the next poll.

An :class:`EventListener` keeps one connection to the backend open, in its own
thread, and tells the import loop (:mod:`state_mirror.subscriber_loop`) which
manifest changed. An event carries no state: it only brings the next check of
an import forward, and that check reads the manifest as every other check does.
A lost, repeated or unrelated event therefore cannot make a view wrong.

Events can be missed while there is no connection, so:

* the listener connects first and asks for a **full check** of every import
  after it, in that order. A change made before the connection is found by the
  full check; a change made after it is announced;
* every time the connection is made again, the same happens;
* the poll of the import loop keeps running. With events switched off, not
  permitted or failing, a change is still found within the poll interval.

On ConfigMaps the listener watches the manifest objects of the deployment. A
watch is ended by the API server after ``WATCH_TIMEOUT_S`` and started again,
which also ends a connection that died without a word.

On Redis/Valkey the owner announces a manifest on a channel, by the script that
writes it (:meth:`state_mirror.store.RedisStore.put_if_unchanged`). The listener
subscribes to the channel of every owner it imports from, on a connection of
its own. redis-py 5.0.8 makes a lost subscription connection again and
subscribes again without telling the caller (``PubSub.on_connect``), and what
was announced in between is gone. So the listener does not leave it to the
library: a connection that fails, or that the library made again, ends the
session, and the next one starts with a full check as every connection does. A
connection that died without a word is found by a ping that gets no answer.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Callable, Hashable, Iterator, Optional, Union

from state_mirror import keys
from state_mirror.k8s_errors import classify_k8s_error
from state_mirror.redis_errors import classify_redis_error
from state_mirror.store import (
    DEPLOYMENT_LABEL,
    KEY_ANNOTATION,
    KIND_LABEL,
    MANAGED_BY_LABEL,
    MANAGED_BY_VALUE,
    ConfigMapApi,
    ConfigMapStore,
    RedisStore,
    Store,
)
from state_mirror.subscriber_loop import Subscriber, Targets

log = logging.getLogger(__name__)

EVENTS_ENV = "STATE_MIRROR_IMPORT_EVENTS"
EVENTS_AUTO = "auto"
EVENTS_OFF = "off"

# A ConfigMap watch is ended by the API server after this long and started again.
WATCH_TIMEOUT_S = 300.0

# Pause before connecting again after a failure: doubled up to the maximum.
RETRY_MIN_S = 1.0
RETRY_MAX_S = 30.0
# Pause when the backend does not permit listening (RBAC, ACL): a chart upgrade
# can grant it while the sidecar runs, so it is tried again, but rarely.
RETRY_FORBIDDEN_S = 300.0
# How often an idle listener looks whether the imports changed or it must stop.
IDLE_S = 1.0

# Redis/Valkey: how long one read waits, how often the connection is pinged
# and how long the answer may take.
READ_WAIT_S = 1.0
PING_INTERVAL_S = 10.0
PING_TIMEOUT_S = 10.0
# How long the server may take to confirm a subscription.
SUBSCRIBE_TIMEOUT_S = 10.0

REASON_FORBIDDEN = "forbidden"


class EventsError(Exception):
    """The connection of a listener is of no use any more."""


class _Ready:
    def __repr__(self) -> str:
        return "READY"


# Yielded by a source once per connection: changes from now on are announced.
READY = _Ready()


class EventSource(ABC):
    """One backend's way to announce a new manifest."""

    name = "events"

    @abstractmethod
    def listen(self, targets: Targets) -> Iterator[Union[str, None, _Ready]]:
        """Run one connection until it ends.

        Yields :data:`READY` once, when every change from then on will be
        announced; after it the key of each manifest that changed, and ``None``
        when nothing happened for a while (so the caller can stop). Returns when
        the backend ends the connection and raises when it fails.
        """

    @abstractmethod
    def scope(self, targets: Targets) -> Hashable:
        """What a connection is bound to; a connection is renewed when it changes."""

    def reason(self, exc: BaseException) -> str:
        """Short reason of a failure; :data:`REASON_FORBIDDEN` when not permitted."""
        return "other"


class ConfigMapEvents(EventSource):
    """Watch the manifest ConfigMaps of the deployment."""

    name = "ConfigMap watch"

    def __init__(self, api: ConfigMapApi, *, timeout_s: float = WATCH_TIMEOUT_S):
        self._api = api
        self._timeout_s = timeout_s

    def scope(self, targets: Targets) -> Hashable:
        return targets.deployment_id

    def selector(self, targets: Targets) -> str:
        return (
            f"{MANAGED_BY_LABEL}={MANAGED_BY_VALUE},"
            f"{DEPLOYMENT_LABEL}={targets.deployment_id},"
            f"{KIND_LABEL}={keys.KIND_MANIFEST}"
        )

    def listen(self, targets: Targets) -> Iterator[Union[str, None, _Ready]]:
        for change in self._api.watch_cms(self.selector(targets), timeout_s=self._timeout_s):
            if change is None:
                yield READY
                continue
            # Created, changed or deleted: the check finds out which.
            key = (change.get("annotations") or {}).get(KEY_ANNOTATION)
            if key is not None:
                yield key

    def reason(self, exc: BaseException) -> str:
        return classify_k8s_error(exc)


class RedisEvents(EventSource):
    """Subscribe to the channel of every owner the imports read from."""

    name = "Redis/Valkey channel"

    def __init__(
        self,
        client,
        *,
        open_session: Optional[Callable[[], object]] = None,
        monotonic: Callable[[], float] = time.monotonic,
    ):
        self._open = open_session or (lambda: _redis_session(client))
        self._monotonic = monotonic

    def scope(self, targets: Targets) -> Hashable:
        return (targets.deployment_id, targets.owners)

    def listen(self, targets: Targets) -> Iterator[Union[str, None, _Ready]]:
        deployment_id = targets.deployment_id
        owners = {keys.events_channel(deployment_id, owner): owner for owner in targets.owners}
        session = self._open()
        try:
            session.subscribe(*sorted(owners))
            self._confirm(session, set(owners))
            pinged = self._monotonic()
            yield READY
            waiting_since: Optional[float] = None
            while True:
                message = session.get_message(timeout=READ_WAIT_S)
                if getattr(session, "reconnected", False):
                    raise EventsError(
                        "the connection was lost and made again; events may have been missed"
                    )
                kind = message["type"] if message else None
                if kind == "pong":
                    waiting_since = None
                if kind != "message":
                    yield None
                else:
                    owner = owners.get(_text(message["channel"]))
                    if owner is not None:
                        yield from self._announced(targets, owner, message["data"])
                now = self._monotonic()
                if waiting_since is not None and now - waiting_since > PING_TIMEOUT_S:
                    raise EventsError(f"no answer to a ping for {PING_TIMEOUT_S:.0f}s")
                if waiting_since is None and now - pinged >= PING_INTERVAL_S:
                    session.ping()
                    pinged = waiting_since = now
        finally:
            try:
                session.close()
            except Exception as exc:
                log.debug("import events: closing the subscription failed: %s", exc)

    def _confirm(self, session, channels: set[str]) -> None:
        """Wait until the server confirmed every subscription."""
        deadline = self._monotonic() + SUBSCRIBE_TIMEOUT_S
        while channels:
            message = session.get_message(timeout=READ_WAIT_S)
            if message and message["type"] == "subscribe":
                channels.discard(_text(message["channel"]))
            elif self._monotonic() > deadline:
                raise EventsError(
                    f"the subscription was not confirmed in {SUBSCRIBE_TIMEOUT_S:.0f}s"
                )

    @staticmethod
    def _announced(targets: Targets, owner: str, payload) -> Iterator[str]:
        """Manifest keys an announcement of ``owner`` is about."""
        try:
            export = json.loads(payload)["export"]
            if not isinstance(export, str):
                raise ValueError("export is not a string")
        except (ValueError, TypeError, KeyError) as exc:
            # Not what a publisher of this version sends. Something changed at
            # this owner: check every export that is imported from it.
            log.debug("import events: announcement of %s cannot be read: %s", owner, exc)
            for other, export in sorted(targets.exports):
                if other == owner:
                    yield keys.manifest_key(targets.deployment_id, owner, export)
            return
        yield keys.manifest_key(targets.deployment_id, owner, export)

    def reason(self, exc: BaseException) -> str:
        reason = classify_redis_error(exc)
        return REASON_FORBIDDEN if reason in ("noperm", "noauth") else reason


def _text(value) -> str:
    return value.decode("utf-8", "replace") if isinstance(value, bytes) else str(value)


def _redis_session(client):
    """A subscription connection of ``client`` that tells when it was made again."""
    from redis.client import PubSub

    class Session(PubSub):
        reconnected = False

        def on_connect(self, connection) -> None:
            # Called by redis-py when it made a lost connection again, before
            # it subscribes again. Not called for the first connection.
            self.reconnected = True
            super().on_connect(connection)

    return Session(client.connection_pool)


@dataclass
class EventsStatus:
    """Where the listener stands. Read by metrics."""

    enabled: bool = False
    connected: bool = False
    # Connections made; each is followed by a full check of every import.
    connects_total: int = 0
    # Announcements that matched an import.
    events_total: int = 0
    failures_total: int = 0


class EventListener:
    """Keeps a connection of ``source`` open and wakes ``subscriber``."""

    def __init__(
        self,
        subscriber: Subscriber,
        source: EventSource,
        *,
        on_status: Optional[Callable[[EventsStatus], None]] = None,
        monotonic: Callable[[], float] = time.monotonic,
    ):
        self._subscriber = subscriber
        self._source = source
        self._on_status = on_status
        self._monotonic = monotonic
        self._lock = threading.Lock()
        self._status = EventsStatus(enabled=True)
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._failing: Optional[str] = None
        self._report()

    def start(self) -> None:
        if self._thread is not None:
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run, name="state-mirror-import-events", daemon=True
        )
        self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        """Stop listening. A watch that is waiting for the API server ends with it."""
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout)
            self._thread = None
        self._set(connected=False)

    def status(self) -> EventsStatus:
        with self._lock:
            return EventsStatus(**vars(self._status))

    # --- the thread --------------------------------------------------------

    def _run(self) -> None:
        log.info("import events: listening by %s", self._source.name)
        delay = RETRY_MIN_S
        while not self._stop.is_set():
            targets = self._subscriber.targets()
            if not targets.exports:
                self._stop.wait(IDLE_S)
                continue
            started = self._monotonic()
            try:
                self._session(targets)
            except Exception as exc:
                # Before the wait for the next attempt, not after it.
                self._set(connected=False)
                delay = self._failed(exc, delay)
                continue
            finally:
                self._set(connected=False)
            if self._stop.is_set():
                break
            # The backend ended the connection, as it does from time to time.
            # Connect again at once, unless it did so right away.
            delay = RETRY_MIN_S
            if self._monotonic() - started < RETRY_MIN_S:
                self._stop.wait(RETRY_MIN_S)

    def _session(self, targets: Targets) -> None:
        scope = self._source.scope(targets)
        for item in self._source.listen(targets):
            if self._stop.is_set():
                return
            if item is READY:
                self._connected()
            elif item is not None and self._subscriber.wake_manifest(item):
                self._count("events_total")
            if item is not READY:
                current = self._subscriber.targets()
                if not current.exports or self._source.scope(current) != scope:
                    return  # the imports changed: listen to the new ones

    def _connected(self) -> None:
        with self._lock:
            self._status.connected = True
            self._status.connects_total += 1
            first = self._status.connects_total == 1
        if self._failing is not None or first:
            log.info(
                "import events: connected (%s); every import gets a full check",
                self._source.name,
            )
        self._failing = None
        # Only now: a change made before this point is found by the full check,
        # a change made after it is announced.
        self._subscriber.wake(full=True)
        self._report()

    def _failed(self, exc: BaseException, delay: float) -> float:
        reason = self._source.reason(exc)
        self._count("failures_total")
        forbidden = reason == REASON_FORBIDDEN
        if self._failing != reason:
            self._failing = reason
            log.warning(
                "import events: %s %s [%s]: %s; changes are found by the poll, every %.1fs",
                self._source.name,
                "is not permitted" if forbidden else "failed",
                reason,
                exc,
                self._subscriber.poll_interval_s,
            )
        self._stop.wait(RETRY_FORBIDDEN_S if forbidden else delay)
        return min(delay * 2, RETRY_MAX_S)

    def _set(self, *, connected: bool) -> None:
        with self._lock:
            changed = self._status.connected != connected
            self._status.connected = connected
        if changed:
            self._report()

    def _count(self, counter: str) -> None:
        with self._lock:
            setattr(self._status, counter, getattr(self._status, counter) + 1)
        self._report()

    def _report(self) -> None:
        if self._on_status is not None:
            self._on_status(self.status())


def source_for(store: Store) -> Optional[EventSource]:
    """The event source of the backend behind ``store``; ``None`` if it has none."""
    if isinstance(store, ConfigMapStore):
        return ConfigMapEvents(store.api)
    if isinstance(store, RedisStore):
        return RedisEvents(store.client)
    return None


def listener_from_env(
    subscriber: Subscriber,
    store: Store,
    *,
    on_status: Optional[Callable[[EventsStatus], None]] = None,
) -> Optional[EventListener]:
    """A listener for ``store``, or ``None`` when events are switched off."""
    mode = os.environ.get(EVENTS_ENV, EVENTS_AUTO).strip().lower()
    if mode not in (EVENTS_AUTO, EVENTS_OFF):
        raise ValueError(f"invalid {EVENTS_ENV} '{mode}' (allowed: {EVENTS_AUTO}, {EVENTS_OFF})")
    source = source_for(store) if mode == EVENTS_AUTO else None
    if source is None:
        log.info(
            "import events: %s; changes are found by the poll, every %.1fs",
            "switched off" if mode == EVENTS_OFF else "not available for this backend",
            subscriber.poll_interval_s,
        )
        if on_status is not None:
            on_status(EventsStatus(enabled=False))
        return None
    return EventListener(subscriber, source, on_status=on_status)
