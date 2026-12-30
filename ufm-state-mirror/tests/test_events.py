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

"""Events: a change reaches a view before the poll, and no event is trusted.

The import loop runs with a poll of an hour, so a change that arrives was
brought by an event. A real publisher (UFM) writes the export. ``backend`` is
the fake server of one of the two backends; the tests that take it run on both.
"""

import dataclasses
import json
import logging
import os
import threading
import time

import pytest
from conftest import FakeConfigMapApi
from test_subscriber import MANIFEST_KEY, PREFIX, Owner, _plugin, _snapshot
from test_subscriber_loop import _wait

from state_mirror import events, keys
from state_mirror.events import (
    READY,
    ConfigMapEvents,
    EventListener,
    RedisEvents,
    listener_from_env,
)
from state_mirror.store import ConfigMapStore, RedisStore
from state_mirror.subscriber_loop import Subscriber, Targets

NEVER = 3600.0
TARGETS = Targets("fabric-a", frozenset({("ufm", "conf")}))
THREE = Targets("fabric-a", frozenset({("ufm", "conf"), ("ufm", "tree"), ("plugin:pdr", "conf")}))


class ApiError(Exception):
    """As the kubernetes client reports an HTTP status."""

    def __init__(self, status):
        super().__init__(f"({status})")
        self.status = status


class NoPermissionError(Exception):
    """As redis-py names the error of a command the ACL does not permit."""


def _store(backend):
    if isinstance(backend, FakeConfigMapApi):
        return ConfigMapStore(backend)
    return RedisStore(backend)


def _source(backend):
    if isinstance(backend, FakeConfigMapApi):
        return ConfigMapEvents(backend)
    return RedisEvents(backend, open_session=backend.pubsub)


def _not_permitted(backend):
    if isinstance(backend, FakeConfigMapApi):
        return ApiError(403)
    return NoPermissionError("this user has no permissions to access one of the channels")


class _Wakeup(threading.Event):
    """The wake-up event of the import loop, which also tells when the loop is idle."""

    waiting = False

    def wait(self, timeout=None):
        self.waiting = True
        try:
            return super().wait(timeout)
        finally:
            self.waiting = False

    def idle(self):
        """The loop waits and nothing woke it: what was asked of it is done."""
        return self.waiting and not self.is_set()


class _Running:
    """The import loop and the listener of one plugin, both in their threads."""

    def __init__(self, store, views, backend, *, poll=NEVER):
        self.backend = backend
        self.reported = None
        classifier, _imported = _plugin(views)
        self.sub = Subscriber(classifier, store, poll_interval_s=poll, reconcile_interval_s=NEVER)
        self.sub._wakeup = self.wakeup = _Wakeup()
        self.listener = EventListener(self.sub, _source(backend), on_status=self._status)
        self.view = views / "conf"

    def _status(self, status):
        self.reported = status

    def __enter__(self):
        self.sub.start()
        self.listener.start()
        return self

    def __exit__(self, *_exc):
        self.backend.close()  # ends a connection that is waiting
        self.listener.stop()
        self.sub.stop()

    def connected(self):
        """Wait for the connection and for the full check that follows it.

        The listener reports the connection after it asked for the full check,
        and the import loop is idle again only after it finished that check and
        counted it. A sleep in place of this is a race on a slow machine.
        """
        _wait(lambda: self.reported is not None and self.reported.connected)
        _wait(self.wakeup.idle)
        assert self.status.passes_total >= 1
        return self

    def wait_for_applied_file(self, name, expected):
        # The file becomes visible before checkpointing and pass accounting.
        # Wait for the responsible pass to finish before sampling its counters.
        _wait(lambda: (self.view / name).read_bytes() == expected)
        _wait(self.wakeup.idle)

    @property
    def status(self):
        return self.sub.status()["ufm-conf"]


@pytest.fixture(params=["redis", "configmap"])
def backend(request, fake_redis, cm_api):
    return fake_redis if request.param == "redis" else cm_api


@pytest.fixture
def owner(backend, tmp_path):
    root = tmp_path / "ufm"
    (root / "tree" / "sub").mkdir(parents=True)
    (root / "a.conf").write_bytes(b"one")
    (root / "tree" / "x").write_bytes(b"xx")
    (root / "tree" / "sub" / "y").write_bytes(b"yyy")
    owner = Owner(root, _store(backend))
    owner.publish()
    return owner


@pytest.fixture
def views(tmp_path):
    root = tmp_path / "views"
    root.mkdir()
    return root


@pytest.fixture
def running(owner, backend, views):
    with _Running(owner.store, views, backend) as running:
        yield running.connected()


@pytest.fixture(autouse=True)
def _short_pauses(monkeypatch):
    monkeypatch.setattr(events, "RETRY_MIN_S", 0.01)
    monkeypatch.setattr(events, "RETRY_MAX_S", 0.05)
    monkeypatch.setattr(events, "RETRY_FORBIDDEN_S", 0.05)
    monkeypatch.setattr(events, "IDLE_S", 0.01)


class TestEvents:
    def test_change_is_in_the_view_without_waiting_for_the_poll(self, owner, running):
        (owner.root / "a.conf").write_bytes(b"two")
        (owner.root / "tree" / "new").write_bytes(b"new")
        owner.publish()

        _wait(lambda: _snapshot(running.view) == _snapshot(owner.root))

    def test_deletion_and_restore_without_waiting_for_the_poll(self, owner, running):
        owner.delete("tree/x")
        _wait(lambda: not (running.view / "tree" / "x").exists())

        (owner.root / "tree" / "x").write_bytes(b"back")
        owner.publish()
        _wait(lambda: (running.view / "tree" / "x").read_bytes() == b"back")

    def test_delete_of_a_body_that_is_still_listed_removes_nothing(self, owner, running):
        """Only a manifest is announced, and only a manifest removes a file."""
        passes = running.status.passes_total

        owner.store.delete(PREFIX + "tree/x")
        running.sub.wake_manifest(MANIFEST_KEY)
        _wait(lambda: running.status.unchanged_checks_total >= 1)

        assert running.listener.status().events_total == 0
        assert running.status.passes_total == passes
        assert (running.view / "tree" / "x").read_bytes() == b"xx"

    def test_manifest_of_another_export_owner_or_deployment_wakes_nothing(self, owner, running):
        body, meta = owner.store.get(MANIFEST_KEY)
        passes = running.status.passes_total
        for other in (
            keys.manifest_key("fabric-a", "ufm", "other"),
            keys.manifest_key("fabric-a", "plugin:pdr", "conf"),
            keys.manifest_key("fabric-b", "ufm", "conf"),
        ):
            assert owner.store.put_if_unchanged(
                other, None, body, meta, event=(keys.events_channel("fabric-a", "ufm"), b"{}")
            )

        # An event that does arrive, to know the others were handled before it.
        (owner.root / "a.conf").write_bytes(b"two")
        owner.publish()
        running.wait_for_applied_file("a.conf", b"two")
        assert running.status.passes_total == passes + 1

    def test_change_announced_and_then_checked_again_is_applied_once(self, owner, running):
        (owner.root / "a.conf").write_bytes(b"two")
        owner.publish()
        running.wait_for_applied_file("a.conf", b"two")
        passes = running.status.passes_total
        inode = os.stat(running.view / "a.conf").st_ino

        running.sub.wake()  # the poll
        _wait(lambda: running.status.unchanged_checks_total >= 1)

        assert running.status.passes_total == passes
        assert os.stat(running.view / "a.conf").st_ino == inode

    def test_many_changes_end_at_the_last_manifest(self, owner, running):
        for number in range(30):
            (owner.root / "a.conf").write_bytes(b"change %d" % number)
            owner.publish()

        _wait(lambda: (running.view / "a.conf").read_bytes() == b"change 29")
        assert _snapshot(running.view) == _snapshot(owner.root)

    @pytest.mark.parametrize(
        "error", [None, ApiError(410), ConnectionResetError("reset"), ApiError(500)], ids=repr
    )
    def test_connection_that_ends_or_fails_is_made_again_with_a_full_check(
        self, owner, backend, running, error
    ):
        """The manifest did not change, so only a full check repairs the view."""
        (running.view / "tree" / "x").unlink()

        backend.drop_events(error)

        _wait(lambda: (running.view / "tree" / "x").read_bytes() == b"xx")
        assert running.listener.status().connects_total == 2
        assert running.listener.status().connected

    def test_change_while_the_connection_was_down_is_found_when_it_is_back(
        self, owner, backend, running
    ):
        backend.events_error = ConnectionRefusedError("refused")
        backend.drop_events(ConnectionResetError("reset"))
        _wait(lambda: not running.listener.status().connected)
        (owner.root / "a.conf").write_bytes(b"two")
        owner.publish()
        assert (running.view / "a.conf").read_bytes() == b"one"

        backend.events_error = None

        _wait(lambda: (running.view / "a.conf").read_bytes() == b"two")

    def test_lost_event_is_made_up_for_by_the_poll(self, owner, backend, running):
        backend.events_muted = True
        (owner.root / "a.conf").write_bytes(b"two")
        owner.publish()
        assert running.listener.status().events_total == 0
        assert (running.view / "a.conf").read_bytes() == b"one"

        running.sub.wake()  # the poll, whose time is an hour away in this test

        _wait(lambda: (running.view / "a.conf").read_bytes() == b"two")

    def test_stop_does_not_wait_for_a_connection_that_is_silent(self, running):
        started = time.monotonic()

        running.listener.stop(timeout=0.2)

        assert time.monotonic() - started < 1.0
        assert not running.listener.status().connected

    def test_not_permitted_is_reported_once_and_the_poll_keeps_the_view_up_to_date(
        self, owner, backend, views, caplog
    ):
        backend.events_error = _not_permitted(backend)
        with _Running(owner.store, views, backend, poll=0.02) as running:
            with caplog.at_level(logging.WARNING, logger="state_mirror.events"):
                _wait(lambda: running.listener.status().failures_total >= 3)
                (owner.root / "a.conf").write_bytes(b"two")
                owner.publish()
                _wait(lambda: (running.view / "a.conf").read_bytes() == b"two")
                assert not running.listener.status().connected

                backend.events_error = None  # the permission was granted
                _wait(lambda: running.listener.status().connected)
            warnings = [r for r in caplog.records if r.name == "state_mirror.events"]

        assert len(warnings) == 1
        assert "is not permitted [forbidden]" in warnings[0].getMessage()
        assert "found by the poll" in warnings[0].getMessage()


class TestConfigMapWatch:
    @pytest.fixture
    def backend(self, cm_api):
        return cm_api

    def test_watch_selects_the_manifests_of_the_deployment(self, cm_api, running):
        assert cm_api.watch_calls == [
            "app.kubernetes.io/managed-by=state-mirror,"
            "state-mirror.nvidia.com/deployment=fabric-a,"
            "state-mirror.nvidia.com/kind=manifest"
        ]

    def test_watch_that_the_server_ends_is_not_a_failure(self, cm_api, running):
        cm_api.drop_events()

        _wait(lambda: running.listener.status().connects_total == 2)
        assert running.listener.status().failures_total == 0
        assert len(cm_api.watch_calls) == 2


class _Unconfirmed:
    """A subscription the server never confirms."""

    def subscribe(self, *channels):
        pass

    def get_message(self, timeout=0.0):
        time.sleep(0.01)

    def close(self):
        pass


def _next_key(listening):
    for item in listening:
        if item is not None:
            return item
    raise AssertionError("the connection ended")


class TestRedisChannel:
    @pytest.fixture
    def backend(self, fake_redis):
        return fake_redis

    @staticmethod
    def _listen(fake_redis, targets=TARGETS, clock=time.monotonic):
        source = RedisEvents(fake_redis, open_session=fake_redis.pubsub, monotonic=clock)
        listening = source.listen(targets)
        assert next(listening) is READY
        return listening

    def test_one_channel_per_owner(self, fake_redis):
        listening = self._listen(fake_redis, THREE)

        (session,) = fake_redis.sessions
        assert session.channels == {
            "ufm:fabric-a:owner:ufm:state-mirror:events",
            "ufm:fabric-a:owner:plugin:pdr:state-mirror:events",
        }
        listening.close()
        assert fake_redis.sessions == []

    def test_subscription_that_is_not_confirmed_fails(self, fake_redis, monkeypatch):
        monkeypatch.setattr(events, "SUBSCRIBE_TIMEOUT_S", 0.05)
        source = RedisEvents(fake_redis, open_session=_Unconfirmed)

        with pytest.raises(events.EventsError, match="not confirmed"):
            next(source.listen(TARGETS))

    def test_announcement_of_the_publisher_is_the_key_of_its_manifest(self, owner, fake_redis):
        listening = self._listen(fake_redis)

        (owner.root / "a.conf").write_bytes(b"two")
        manifest = owner.publish()

        assert _next_key(listening) == MANIFEST_KEY
        channel, payload = fake_redis.published[-1]
        assert channel == keys.events_channel("fabric-a", "ufm")
        assert json.loads(payload) == {
            "export": "conf",
            "epoch": manifest.epoch,
            "revision": manifest.revision,
        }

    def test_announcement_that_cannot_be_read_checks_every_export_of_the_owner(self, fake_redis):
        listening = self._listen(fake_redis, THREE)
        (session,) = fake_redis.sessions

        session.queue.put(
            {
                "type": "message",
                "channel": b"ufm:fabric-a:owner:ufm:state-mirror:events",
                "data": b"?",
            }
        )

        assert [_next_key(listening), _next_key(listening)] == [
            keys.manifest_key("fabric-a", "ufm", "conf"),
            keys.manifest_key("fabric-a", "ufm", "tree"),
        ]

    def test_connection_is_pinged_and_one_that_does_not_answer_is_given_up(self, fake_redis):
        now = [0.0]
        listening = self._listen(fake_redis, clock=lambda: now[0])
        (session,) = fake_redis.sessions

        now[0] = events.PING_INTERVAL_S
        assert next(listening) is None  # nothing to read; the ping is sent
        assert next(listening) is None  # its answer
        assert session.pings == 1

        fake_redis.silent = True
        now[0] = 2 * events.PING_INTERVAL_S
        assert next(listening) is None
        assert session.pings == 2
        now[0] += events.PING_TIMEOUT_S + 0.1
        with pytest.raises(events.EventsError, match="no answer to a ping"):
            next(listening)
        assert fake_redis.sessions == []  # the connection was closed

    def test_connection_the_library_made_again_is_given_up(self, fake_redis):
        """redis-py subscribes again by itself; what was announced meanwhile is lost."""
        listening = self._listen(fake_redis)
        (session,) = fake_redis.sessions

        session.reconnected = True

        with pytest.raises(events.EventsError, match="made again"):
            next(listening)

    def test_change_while_the_server_was_silent_is_found_after_the_ping(
        self, owner, fake_redis, running, monkeypatch
    ):
        monkeypatch.setattr(events, "READ_WAIT_S", 0.01)
        monkeypatch.setattr(events, "PING_INTERVAL_S", 0.03)
        monkeypatch.setattr(events, "PING_TIMEOUT_S", 0.03)
        fake_redis.silent = True
        (owner.root / "a.conf").write_bytes(b"two")
        owner.publish()
        _wait(lambda: running.listener.status().failures_total >= 1)
        assert (running.view / "a.conf").read_bytes() == b"one"

        fake_redis.silent = False

        _wait(lambda: (running.view / "a.conf").read_bytes() == b"two")

    def test_write_does_not_fail_when_its_announcement_is_refused(self, owner, fake_redis):
        """The script announces with pcall, after the two SETs."""
        scripts = []
        run = fake_redis.eval
        fake_redis.eval = lambda script, *args: scripts.append(script) or run(script, *args)

        (owner.root / "a.conf").write_bytes(b"two")
        owner.publish()

        script = scripts[-1]
        assert "redis.pcall('PUBLISH', ARGV[6], ARGV[7])" in script
        assert "redis.call('PUBLISH'" not in script
        assert script.index("redis.call('SET', KEYS[2]") < script.index("PUBLISH")


class _Recorder:
    """Stands in for the import loop and records what the listener asks of it."""

    poll_interval_s = 2.0

    def __init__(self, calls, targets=TARGETS):
        self.calls = calls
        self._targets = targets

    def targets(self):
        return self._targets

    def wake(self, name=None, *, full=False):
        self.calls.append(("wake", name, full))

    def wake_manifest(self, key):
        self.calls.append(("wake_manifest", key))
        return key == MANIFEST_KEY


class _Scripted(events.EventSource):
    name = "scripted"

    def __init__(self, calls, items):
        self.calls = calls
        self.items = items

    def scope(self, targets):
        return targets.owners

    def listen(self, targets):
        self.calls.append("connect")
        for item in self.items:
            self.calls.append(("yield", item))
            yield item


class TestListener:
    def test_full_check_is_asked_for_after_the_connection_not_before(self):
        calls = []
        listener = EventListener(_Recorder(calls), _Scripted(calls, [READY, MANIFEST_KEY, None]))

        listener._session(TARGETS)

        assert calls == [
            "connect",
            ("yield", READY),
            ("wake", None, True),
            ("yield", MANIFEST_KEY),
            ("wake_manifest", MANIFEST_KEY),
            ("yield", None),
        ]
        assert listener.status().connects_total == 1
        assert listener.status().events_total == 1

    def test_event_that_matches_no_import_is_not_counted(self):
        calls = []
        listener = EventListener(_Recorder(calls), _Scripted(calls, [READY, "another key"]))

        listener._session(TARGETS)

        assert listener.status().events_total == 0

    def test_connection_is_renewed_when_the_imports_change(self):
        calls = []
        recorder = _Recorder(calls)
        listener = EventListener(recorder, _Scripted(calls, [READY, None, None, None]))
        recorder._targets = Targets("fabric-a", frozenset({("plugin:pdr", "conf")}))

        listener._session(TARGETS)

        assert calls.count(("yield", None)) == 1

    def test_connection_that_failed_is_not_reported_as_connected_while_waiting(self, monkeypatch):
        monkeypatch.setattr(events, "RETRY_MIN_S", 1.0)
        monkeypatch.setattr(events, "RETRY_MAX_S", 1.0)

        class Failing(events.EventSource):
            name = "failing"

            def scope(self, targets):
                return targets.owners

            def listen(self, targets):
                yield READY
                raise ConnectionResetError("reset")

        listener = EventListener(_Recorder([]), Failing())
        listener.start()
        try:
            # The next attempt is a second away: the status in between counts.
            _wait(lambda: listener.status().failures_total == 1)
            assert not listener.status().connected
        finally:
            listener.stop()

    def test_no_connection_while_there_is_nothing_to_import(self, views, cm_api, cm_store):
        classifier, _imported = _plugin(views)
        classifier = dataclasses.replace(classifier, imports=())
        listener = EventListener(Subscriber(classifier, cm_store), ConfigMapEvents(cm_api))
        listener.start()
        try:
            time.sleep(0.1)
            assert cm_api.watch_calls == []
        finally:
            listener.stop()

    def test_status_is_reported(self):
        seen = []
        calls = []
        listener = EventListener(
            _Recorder(calls), _Scripted(calls, [READY, MANIFEST_KEY]), on_status=seen.append
        )

        listener._session(TARGETS)

        assert seen[0].enabled
        assert not seen[0].connected
        assert seen[-1].connected
        assert seen[-1].events_total == 1


class TestSetting:
    @pytest.mark.parametrize(
        ("kind", "source"), [("configmap", ConfigMapEvents), ("redis", RedisEvents)]
    )
    def test_default_is_the_events_of_the_backend(
        self, kind, source, cm_store, fake_redis, views, monkeypatch
    ):
        monkeypatch.delenv(events.EVENTS_ENV, raising=False)
        store = cm_store if kind == "configmap" else RedisStore(fake_redis)
        classifier, _imported = _plugin(views)

        listener = listener_from_env(Subscriber(classifier, store), store)

        assert isinstance(listener._source, source)

    def test_off(self, cm_store, views, monkeypatch, caplog):
        monkeypatch.setenv(events.EVENTS_ENV, "off")
        classifier, _imported = _plugin(views)
        seen = []

        with caplog.at_level(logging.INFO, logger="state_mirror.events"):
            listener = listener_from_env(
                Subscriber(classifier, cm_store), cm_store, on_status=seen.append
            )

        assert listener is None
        assert seen[0].enabled is False
        assert "switched off" in caplog.text

    def test_unknown_value_is_refused(self, cm_store, views, monkeypatch):
        monkeypatch.setenv(events.EVENTS_ENV, "maybe")
        classifier, _imported = _plugin(views)

        with pytest.raises(ValueError, match="STATE_MIRROR_IMPORT_EVENTS"):
            listener_from_env(Subscriber(classifier, cm_store), cm_store)
