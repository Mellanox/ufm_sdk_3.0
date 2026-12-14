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
brought by an event. A real publisher (UFM) writes the export.
"""

import logging
import os
import time

import pytest
from test_subscriber import MANIFEST_KEY, PREFIX, Owner, _plugin, _snapshot
from test_subscriber_loop import _wait

from state_mirror import events, keys
from state_mirror.events import READY, ConfigMapEvents, EventListener, listener_from_env
from state_mirror.subscriber_loop import Subscriber, Targets

NEVER = 3600.0
TARGETS = Targets("fabric-a", frozenset({("ufm", "conf")}))


def _owner(tmp_path, store):
    root = tmp_path / "ufm"
    (root / "tree" / "sub").mkdir(parents=True)
    (root / "a.conf").write_bytes(b"one")
    (root / "tree" / "x").write_bytes(b"xx")
    (root / "tree" / "sub" / "y").write_bytes(b"yyy")
    owner = Owner(root, store)
    owner.publish()
    return owner


class ApiError(Exception):
    def __init__(self, status):
        super().__init__(f"({status})")
        self.status = status


class _Running:
    """The import loop and the listener of one plugin, both in their threads."""

    def __init__(self, store, views, source, backend, *, poll=NEVER):
        self.backend = backend
        classifier, _imported = _plugin(views)
        self.sub = Subscriber(classifier, store, poll_interval_s=poll, reconcile_interval_s=NEVER)
        self.listener = EventListener(self.sub, source)
        self.view = views / "conf"

    def __enter__(self):
        self.sub.start()
        self.listener.start()
        _wait(lambda: self.listener.status().connected and self.status.passes_total >= 1)
        return self

    def __exit__(self, *_exc):
        self.backend.close()  # ends a connection that is waiting
        self.listener.stop()
        self.sub.stop()

    @property
    def status(self):
        return self.sub.status()["ufm-conf"]


@pytest.fixture
def views(tmp_path):
    root = tmp_path / "views"
    root.mkdir()
    return root


@pytest.fixture(autouse=True)
def _short_pauses(monkeypatch):
    monkeypatch.setattr(events, "RETRY_MIN_S", 0.01)
    monkeypatch.setattr(events, "RETRY_MAX_S", 0.05)
    monkeypatch.setattr(events, "IDLE_S", 0.01)


class TestConfigMapWatch:
    @pytest.fixture
    def owner(self, cm_store, tmp_path):
        return _owner(tmp_path, cm_store)

    @pytest.fixture
    def running(self, owner, cm_api, views):
        with _Running(owner.store, views, ConfigMapEvents(cm_api), cm_api) as running:
            yield running

    def test_watch_selects_the_manifests_of_the_deployment(self, cm_api, running):
        assert cm_api.watch_calls == [
            "app.kubernetes.io/managed-by=state-mirror,"
            "state-mirror.nvidia.com/deployment=fabric-a,"
            "state-mirror.nvidia.com/kind=manifest"
        ]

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

    def test_event_of_a_body_changes_nothing(self, owner, cm_api, running):
        """Only a manifest is watched: deleting a body that is still listed is not seen."""
        passes = running.status.passes_total

        owner.store.delete(PREFIX + "tree/x")

        assert running.listener.status().events_total == 0
        assert running.status.passes_total == passes
        assert (running.view / "tree" / "x").read_bytes() == b"xx"

    def test_manifest_of_another_export_or_owner_wakes_nothing(self, owner, running):
        body, meta = owner.store.get(MANIFEST_KEY)
        before = (running.status.passes_total, running.status.unchanged_checks_total)

        owner.store.put(keys.manifest_key("fabric-a", "ufm", "other"), body, meta)
        owner.store.put(keys.manifest_key("fabric-a", "plugin:pdr", "conf"), body, meta)
        owner.store.put(keys.manifest_key("fabric-b", "ufm", "conf"), body, meta)

        # An event that does arrive, to know the others were handled before it.
        (owner.root / "a.conf").write_bytes(b"two")
        owner.publish()
        _wait(lambda: (running.view / "a.conf").read_bytes() == b"two")
        assert running.listener.status().events_total == 1
        assert running.status.passes_total == before[0] + 1

    def test_change_announced_and_then_checked_again_is_applied_once(self, owner, running):
        (owner.root / "a.conf").write_bytes(b"two")
        owner.publish()
        _wait(lambda: (running.view / "a.conf").read_bytes() == b"two")
        passes = running.status.passes_total
        inode = os.stat(running.view / "a.conf").st_ino

        running.sub.wake_manifest(MANIFEST_KEY)
        _wait(lambda: running.status.unchanged_checks_total >= 1)

        assert running.status.passes_total == passes
        assert os.stat(running.view / "a.conf").st_ino == inode

    def test_many_changes_end_at_the_last_manifest(self, owner, running):
        for number in range(30):
            (owner.root / "a.conf").write_bytes(b"change %d" % number)
            owner.publish()

        _wait(lambda: (running.view / "a.conf").read_bytes() == b"change 29")
        assert _snapshot(running.view) == _snapshot(owner.root)

    def test_watch_that_ends_is_started_again_with_a_full_check(self, owner, cm_api, running):
        """The manifest did not change, so only a full check repairs the view."""
        (running.view / "tree" / "x").unlink()

        cm_api.end_watches()

        _wait(lambda: (running.view / "tree" / "x").read_bytes() == b"xx")
        assert len(cm_api.watch_calls) == 2
        assert running.listener.status().connects_total == 2

    @pytest.mark.parametrize(
        "error", [ApiError(410), ConnectionResetError("reset"), ApiError(500)], ids=repr
    )
    def test_watch_that_fails_is_started_again_with_a_full_check(
        self, owner, cm_api, running, error
    ):
        (running.view / "tree" / "x").unlink()

        cm_api.end_watches(error)

        _wait(lambda: (running.view / "tree" / "x").read_bytes() == b"xx")
        assert running.listener.status().failures_total == 1
        assert running.listener.status().connected

    def test_change_while_the_watch_was_down_is_found_when_it_is_back(self, owner, cm_api, running):
        cm_api.watch_error = ConnectionRefusedError("refused")
        cm_api.end_watches(ConnectionResetError("reset"))
        _wait(lambda: not running.listener.status().connected)
        (owner.root / "a.conf").write_bytes(b"two")
        owner.publish()
        assert (running.view / "a.conf").read_bytes() == b"one"

        cm_api.watch_error = None

        _wait(lambda: (running.view / "a.conf").read_bytes() == b"two")

    def test_lost_event_is_made_up_for_by_the_poll(self, owner, cm_api, running):
        cm_api.watch_muted = True
        (owner.root / "a.conf").write_bytes(b"two")
        owner.publish()
        assert running.listener.status().events_total == 0
        assert (running.view / "a.conf").read_bytes() == b"one"

        running.sub.wake()  # the poll, whose time is an hour away in this test

        _wait(lambda: (running.view / "a.conf").read_bytes() == b"two")

    def test_stop_does_not_wait_for_a_watch_that_is_silent(self, running):
        started = time.monotonic()

        running.listener.stop(timeout=0.2)

        assert time.monotonic() - started < 1.0
        assert not running.listener.status().connected


class TestWatchNotPermitted:
    def test_poll_keeps_the_view_up_to_date_and_the_watch_is_tried_again(
        self, cm_api, cm_store, tmp_path, views, monkeypatch, caplog
    ):
        monkeypatch.setattr(events, "RETRY_FORBIDDEN_S", 0.05)
        owner = _owner(tmp_path, cm_store)
        cm_api.watch_error = ApiError(403)
        classifier, _imported = _plugin(views)
        sub = Subscriber(classifier, cm_store, poll_interval_s=0.02, reconcile_interval_s=NEVER)
        listener = EventListener(sub, ConfigMapEvents(cm_api))
        sub.start()
        with caplog.at_level(logging.WARNING, logger="state_mirror.events"):
            listener.start()
            try:
                _wait(lambda: listener.status().failures_total >= 3)
                (owner.root / "a.conf").write_bytes(b"two")
                owner.publish()
                _wait(lambda: (views / "conf" / "a.conf").read_bytes() == b"two")
                assert not listener.status().connected

                cm_api.watch_error = None
                _wait(lambda: listener.status().connected)
            finally:
                cm_api.close()
                listener.stop()
                sub.stop()

        warnings = [r for r in caplog.records if r.name == "state_mirror.events"]
        assert len(warnings) == 1
        assert "is not permitted [forbidden]" in warnings[0].getMessage()
        assert "found by the poll" in warnings[0].getMessage()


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
            if isinstance(item, BaseException):
                raise item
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

    def test_connection_is_renewed_when_the_imports_change(self):
        calls = []
        recorder = _Recorder(calls)
        listener = EventListener(recorder, _Scripted(calls, [READY, None, None, None]))
        recorder._targets = Targets("fabric-a", frozenset({("plugin:pdr", "conf")}))

        listener._session(TARGETS)

        assert calls.count(("yield", None)) == 1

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
    def test_default_is_a_watch_on_configmaps(self, cm_store, views, monkeypatch):
        monkeypatch.delenv(events.EVENTS_ENV, raising=False)
        classifier, _imported = _plugin(views)

        listener = listener_from_env(Subscriber(classifier, cm_store), cm_store)

        assert isinstance(listener._source, ConfigMapEvents)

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
