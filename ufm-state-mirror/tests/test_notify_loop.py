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

"""Notification delivery through the subscriber, including reload and shutdown."""

import json
import os
import threading
import time
from dataclasses import replace
from unittest.mock import patch

import pytest
import test_subscriber
from test_notify_http import OK, blocked_request, hang, receiver
from test_subscriber import _plugin
from test_subscriber_loop import _applied, _checkpoint, _DownStore, _ready, _status, _wait

from state_mirror import notify_http, notify_record, subscriber, subscriber_loop
from state_mirror.classifier import Owner
from state_mirror.health import HealthState, render_metrics
from state_mirror.subscriber_loop import Subscriber, subscriber_from_env

views = test_subscriber.views
owner = test_subscriber.owner
NAME = "ufm-conf"
A = "http://127.0.0.1:8080/a"
B = "http://127.0.0.1:8080/b"


def config(views, url=A, **options):
    return _plugin(views, required=True, notify=dict(enabled=True, url=url, **options))[0]


def publish(owner, value=b"changed"):
    (owner.root / "a.conf").write_bytes(value)
    owner.publish()


def record(views):
    return views / ".state-mirror/notify/ufm-conf.json"


class Loop:
    """Drive passes and dispatch separately. Only the HTTP reply is scripted."""

    now = 0
    reply = None

    def __init__(self, owner, views, classifier=None, *, threaded=False):
        self.threaded = threaded
        self.owner = owner
        self.views = views
        self.store = _DownStore(owner.store)
        self.classifier = config(views) if classifier is None else classifier
        self.calls = []
        self.restart()
        self.sub.run_once()
        assert _ready(self.health) == 200
        assert not self.calls

    def restart(self):
        self.health = HealthState(allow_poll_only=True)
        self.sub = Subscriber(
            self.classifier,
            self.store,
            health=self.health,
            monotonic=time.monotonic if self.threaded else lambda: self.now,
            sleep=lambda _: None,
        )
        self.health.mark_initial_reconcile(True)
        self.notifier = self.sub._notifier
        self.hook = self.notifier.hook(NAME)

    def change(self, value=b"changed"):
        publish(self.owner, value)
        self.sub.run_once()

    def post(self, url, timeout):
        self.calls.append(
            (
                url,
                (self.views / "conf/a.conf").read_bytes(),
                (self.views / "conf/tree/x").read_bytes(),
            )
        )
        if callable(self.reply):
            return self.reply()
        return self.reply

    def step(self, seconds=1):
        self.now += seconds
        with patch.object(notify_http.Transport, "post", self.post):
            self.notifier.step(self.now)

    def check(self, state):
        assert self.hook.snapshot().state == state
        if state == "clear":
            assert not record(self.views).exists()
        else:
            assert json.loads(record(self.views).read_text())["state"] == state


@pytest.fixture
def loop(owner, views):
    instance = Loop(owner, views)
    try:
        yield instance
    finally:
        instance.sub.stop()
        if instance.notifier is not instance.sub._notifier:
            instance.notifier.stop()


@pytest.mark.parametrize("fields", [{}, {"notify": {"enabled": False, "url": A}}])
def test_a1_a2_a28k_a29d_a30h_a46e_late_enable(owner, views, fields):
    health = HealthState(allow_poll_only=True)
    classifier, _ = _plugin(views, required=True, **fields)
    sub = subscriber_from_env(classifier, owner.store, health=health)
    health.mark_initial_reconcile(True)
    assert _ready(health) == 503
    assert "state_mirror_ready 0\n" in render_metrics(health)
    sub.run_once()
    assert _ready(health) == 200
    assert "state_mirror_ready 1\n" in render_metrics(health)
    assert health.startup_marked
    publish(owner)
    sub.run_once()
    assert (views / "conf/a.conf").read_bytes() == b"changed"
    assert sub._notifier is None
    assert not (views / ".state-mirror/notify").exists()
    marker = views / ".state-mirror/started"
    assert not marker.exists()
    sub.reconfigure(config(views))
    assert marker.is_file()
    try:
        with patch.object(notify_http.Transport, "post", return_value=None) as post:
            sub.run_once()
            sub._notifier.step(time.monotonic() + 10)
            post.assert_not_called()
            publish(owner, b"next")
            sub.run_once()
            sub._notifier.step(time.monotonic() + 10)
            post.assert_called_once_with(A, 5)
            assert not record(views).exists()
    finally:
        sub.stop()


def test_a3_a5_checkpoint_failure_after_apply(loop, views):
    before = _checkpoint(views)
    with patch.object(subscriber_loop, "_write_checkpoint", side_effect=PermissionError):
        loop.change()
    assert _status(loop.sub).failure == "local"
    assert _checkpoint(views) == before
    loop.step()
    loop.sub.run_once()
    assert _checkpoint(views) != before
    loop.step()
    assert loop.calls == [(A, b"changed", b"xx")]
    loop.check("clear")


@pytest.mark.parametrize("damage", ["missing", "corrupt", "other", "unchanged", "intact", "empty"])
def test_a28c_a28f_a47a_a47b_a47c_a47d_restart_checkpoint(loop, views, owner, caplog, damage):
    checkpoint = views / ".state-mirror/checkpoint/ufm-conf.json"
    if damage in ("missing", "unchanged"):
        checkpoint.unlink()
    elif damage == "corrupt":
        checkpoint.write_text("{")
    elif damage == "other":
        checkpoint.write_text(json.dumps(dict(_checkpoint(views), export="other")))
    elif damage == "empty":
        owner.delete("a.conf")
        owner.delete("tree/x")
        owner.delete("tree/sub/y")
        loop.sub.run_once()
        with patch.object(notify_http.Transport, "post", return_value=None) as post:
            loop.notifier.step(loop.now + 1)
            post.assert_called_once()
        loop.check("clear")
        assert not list((views / "conf").iterdir())
        (owner.root / "tree/x").write_bytes(b"xx")
    loop.sub.stop()
    if damage != "unchanged":
        publish(owner)
    loop.restart()
    assert _ready(loop.health) == 503
    loop.sub.run_once()
    if damage == "corrupt":
        assert "checkpoint cannot be used" in caplog.text
    loop.step()
    assert len(loop.calls) == int(damage != "unchanged")
    loop.check("clear")


@pytest.mark.parametrize("down", [False, True])
def test_a46_a46h_recovered_record_forces_full_check(loop, views, owner, down):
    loop.reply = "status"
    loop.change()
    loop.step()
    loop.check("owed")
    assert _checkpoint(views)["revision"] == _applied(owner)[1]
    loop.sub.stop()
    if down:
        # A held record at startup with an unavailable backend.
        loop.restart()
        loop.check("held")
        loop.sub.stop()
    loop.restart()
    loop.check("held")
    loop.reply = None
    loop.store.down = down
    for _ in range(30):
        if down:
            loop.sub.run_once()
        loop.step(60)
        loop.check("held")
    assert len(loop.calls) == 1
    loop.store.down = False
    loop.sub.run_once()
    assert _status(loop.sub).passes_total == 1
    loop.step()
    loop.step()
    assert len(loop.calls) == 2
    loop.check("clear")


@pytest.mark.parametrize("failure", ["status", "connect"])
def test_a20_a29b_retry_with_new_url(loop, owner, views, failure):
    loop.change()
    loop.reply = failure
    loop.step()
    assert _checkpoint(views)["revision"] == _applied(owner)[1]
    assert _ready(loop.health) == 200
    loop.sub.reconfigure(config(views, B))
    loop.reply = None
    loop.step(0)
    assert loop.calls == [(A, b"changed", b"xx"), (B, b"changed", b"xx")]
    loop.check("clear")


@pytest.mark.parametrize("remove", [True, False])
def test_a29a_a29c_disable_or_remove_pending(loop, views, remove):
    loop.change()
    loop.reply = "status"
    loop.step()
    loop.check("owed")
    classifier = replace(loop.classifier, imports=()) if remove else _plugin(views)[0]
    loop.sub.reconfigure(classifier)
    assert loop.sub._notifier is None
    assert not record(views).exists()
    loop.step(100)
    assert len(loop.calls) == 1
    assert (views / "conf/a.conf").read_bytes() == b"changed"


@pytest.mark.parametrize("field", ["owner", "export", "destination"])
def test_a41_replace_identity(loop, views, field):
    loop.change()
    loop.reply = "status"
    loop.step()
    replacement = {
        "owner": Owner("plugin", "another"),
        "export": "other",
        "destination": str(views / "other"),
    }[field]
    item = replace(loop.classifier.imports[0], **{field: replacement})
    loop.sub.reconfigure(replace(loop.classifier, imports=(item,)))
    assert loop.notifier.hook(NAME).snapshot().state == "clear"
    assert not record(views).exists()
    loop.step(100)
    assert len(loop.calls) == 1


def test_a56_reload_filters_stored_kinds(loop, views):
    loop.change()
    loop.sub.reconfigure(config(views, events=["delete"]))
    loop.check("clear")
    loop.sub.reconfigure(loop.classifier)
    loop.step()
    assert not loop.calls


@pytest.mark.parametrize("disable", [False, True])
def test_a39_a40_a55a_disable_or_change_url_in_flight(owner, views, disable):
    release = threading.Event()
    entered = threading.Event()

    def wait_for_reload(conn, done):
        entered.set()
        assert release.wait(5)
        conn.sendall(OK)

    with receiver(wait_for_reload) as (port, old), receiver() as (other, new):
        current = config(views, f"http://127.0.0.1:{port}/a")
        next_config = config(views, f"http://127.0.0.1:{other}/b")
        loop = Loop(owner, views, current, threaded=True)
        loop.change()
        try:
            loop.sub.start()
            assert entered.wait(3)
            generation = loop.hook.generation
            if disable:
                loop.sub.reconfigure(_plugin(views, required=True)[0])
            loop.sub.reconfigure(next_config)
            active = loop.sub._notifier.hook(NAME)
            assert active.generation > generation
            release.set()
            _wait(lambda: loop.hook._inflight is None)
            if disable:
                assert active.snapshot().last_success == 0
                assert active.snapshot().notified is None
                publish(owner, b"third")
                loop.sub.wake()
            _wait(lambda: active.snapshot().notified == _applied(owner))
        finally:
            release.set()
            loop.sub.stop()
        assert len(old) == 1
        assert len(new) == 1
        assert new[0].startswith(b"POST /b ")


def test_a29e_stop_with_debounced_call(owner, views):
    loop = Loop(owner, views, config(views, debounceMilliseconds=60000))
    loop.change()
    loop.sub.start()
    worker = loop.notifier._thread
    loop.sub.stop()
    assert not worker.is_alive()
    loop.check("owed")
    loop.step(1000)
    assert not loop.calls


@pytest.mark.parametrize("phase", ["connect", "send", "receive"])
def test_a45_a45a_stop_interrupts_request(owner, views, monkeypatch, phase):
    with blocked_request(monkeypatch, phase) as (url, waiting, sockets):
        classifier = config(views, url, timeoutSeconds=60, debounceMilliseconds=1)
        sub = Subscriber(classifier, owner.store)
        sub.run_once()
        publish(owner)
        sub.run_once()
        before = record(views).read_bytes()
        sub.start()
        worker = sub._notifier._thread
        try:
            assert waiting.wait(3)
        finally:
            start = time.monotonic()
            sub.stop()
        assert time.monotonic() - start < 2
        assert not worker.is_alive()
        assert sockets[-1].fileno() == -1
        snapshot = sub._notifier.hook(NAME).snapshot()
        assert snapshot.state == "owed"
        assert sum(snapshot.failures.values()) == 0
        assert record(views).read_bytes() == before


def test_a19_a20_timeout_does_not_block_loop(owner, views):
    runs = []
    with receiver(hang) as (port, requests):
        classifier = config(
            views, f"http://127.0.0.1:{port}/", timeoutSeconds=1, debounceMilliseconds=1
        )
        health = HealthState(allow_poll_only=True)
        sub = Subscriber(
            classifier,
            owner.store,
            health=health,
            poll_interval_s=0.2,
            on_run=lambda: runs.append(time.monotonic()),
        )
        health.mark_initial_reconcile(True)
        sub.run_once()
        publish(owner)
        sub.start()
        hook = sub._notifier.hook(NAME)
        try:
            _wait(lambda: requests)
            before = len(runs)
            _wait(lambda: hook.snapshot().failures["timeout"] == 1)
            assert 1 <= hook.snapshot().last_duration <= 1.3
            assert len(runs) >= before + 3
            assert _ready(health) == 200
            assert _checkpoint(views)["revision"] == _applied(owner)[1]
            assert (views / "conf/a.conf").read_bytes() == b"changed"
        finally:
            sub.stop()


@pytest.mark.parametrize("crash", ["stale_ack", "old_record", "applying", "partial"])
def test_a6_a36_a37_a46a_a46g_a49b_a51_partial_view(loop, owner, views, crash):
    class Crash(BaseException):
        pass

    original = subscriber._place

    def place(*args):
        if args[3] == "tree/x":
            if crash == "partial":
                raise PermissionError("injected")
            raise Crash
        original(*args)

    def interrupt():
        (owner.root / "tree/x").write_bytes(b"both")
        publish(owner, b"new")
        with patch.object(subscriber, "_place", place):
            if crash == "partial":
                loop.sub.run_once()
            else:
                with pytest.raises(Crash):
                    loop.sub.run_once()
        assert (views / "conf/a.conf").read_bytes() == b"new"
        assert (views / "conf/tree/x").read_bytes() == b"xx"

    if crash == "stale_ack":
        loop.change()
        before = _applied(owner)
        loop.reply = interrupt
        loop.step()
        assert loop.hook.snapshot().notified == before
        loop.check("applying")
        loop.reply = None
        loop.calls.clear()
    elif crash == "old_record":
        loop.change()
        with patch.object(notify_record.Record, "save", side_effect=PermissionError):
            interrupt()
        assert json.loads(record(views).read_text())["state"] == "owed"
    elif crash == "applying":
        loop.classifier = config(views, events=["delete"])
        loop.sub.reconfigure(loop.classifier)
        interrupt()
        loop.check("applying")
    else:
        interrupt()
        loop.check("held")
        assert loop.hook.snapshot().kinds == {"update"}
    loop.step(610)
    assert not loop.calls
    loop.restart()
    loop.check("held")
    loop.step(610)
    assert not loop.calls
    loop.sub.run_once()
    loop.step()
    loop.step()
    assert loop.calls == [(A, b"new", b"both")]
    loop.check("clear")


@pytest.mark.parametrize("op", ["unlink", "replace", "mkdir"])
def test_a50_a52_a53_only_deletions_survive_failed_pass(loop, owner, views, op):
    classifier = config(views, events=["delete"])
    if op == "unlink":
        classifier = replace(
            classifier, imports=(replace(classifier.imports[0], include=("a.conf",)),)
        )
    elif op == "replace":
        test_subscriber._directory_becomes_a_file(owner)
        owner.publish()
        (views / "conf/tree/sub/extra").write_bytes(b"old")
    else:
        test_subscriber._file_becomes_a_directory(owner)
        owner.publish()
    loop.sub.reconfigure(classifier)
    original = getattr(os, op)

    def fail(*args, **kwargs):
        if (op == "replace" and args[1] == "sub") or (op != "replace" and args[0] == "x"):
            raise PermissionError("injected")
        return original(*args, **kwargs)

    with patch.object(os, op, fail):
        loop.sub.run_once()
    loop.check("held")
    assert loop.hook.snapshot().kinds == {"delete"}
    loop.step(610)
    assert not loop.calls
    loop.sub.run_once()
    with patch.object(notify_http.Transport, "post", return_value=None) as post:
        loop.notifier.step(loop.now + 1)
        post.assert_called_once()
    loop.check("clear")


@pytest.mark.parametrize("pending", [True, False])
def test_a11d_a11e_a11f_a46f_incomplete_views_do_not_release(loop, owner, views, pending):
    if pending:
        loop.change()
        loop.reply = "status"
        loop.step()
        loop.reply = None
        loop.calls.clear()
    (owner.root / "tree/new").write_bytes(b"new")
    owner.publish()

    def set_complete(manifest, complete=False):
        manifest.revision += 1
        manifest.complete = complete

    test_subscriber._rewrite_manifest(owner.store, set_complete)
    loop.sub.run_once()
    assert (views / "conf/tree/new").read_bytes() == b"new"
    loop.check("held")
    if not pending:
        loop.restart()
    for _ in range(10):
        test_subscriber._rewrite_manifest(owner.store, set_complete)
        loop.sub.check(NAME, full=True)
        loop.step(60)
        loop.check("held")
    assert not loop.calls
    test_subscriber._rewrite_manifest(owner.store, lambda m: set_complete(m, True))
    loop.sub.run_once()
    loop.step()
    assert len(loop.calls) == 1
    loop.check("clear")


def test_a29f_reload_during_two_hundred_changes(owner, views, monkeypatch):
    base = config(views, debounceMilliseconds=1)
    names = ("first", "second", "third")

    def multiple(delay):
        item = base.imports[0]
        return replace(
            base,
            imports=tuple(
                replace(
                    item,
                    name=name,
                    destination=str(views / name),
                    notify=replace(item.notify, url=A + "/" + name, debounce_milliseconds=delay),
                )
                for name in names
            ),
        )

    delivered = {}
    finished = threading.Event()
    failures = []
    changes = 0

    def post(transport, url, timeout):
        name = url.split("/")[-1]
        delivered[name] = (views / name / "a.conf").read_bytes()

    def next_change():
        nonlocal changes
        try:
            if changes == 200:
                finished.set()
                return
            changes += 1
            publish(owner, str(changes).encode())
            sub.wake()
        except Exception as exc:
            failures.append(exc)
            finished.set()

    monkeypatch.setattr(notify_http.Transport, "post", post)
    sub = Subscriber(multiple(1), owner.store, on_run=next_change, poll_interval_s=0.1)
    sub.run_once()
    sub.start()
    reloads = 0
    deadline = time.monotonic() + 30
    try:
        while not finished.wait(0.05):
            reloads += 1
            sub.reconfigure(multiple(1 + reloads % 2))
            assert time.monotonic() < deadline
        assert not failures
        assert changes == 200
        assert reloads > 0
        _wait(lambda: delivered == dict.fromkeys(names, b"200"))
        _wait(lambda: all(sub._notifier.hook(n).snapshot().state == "clear" for n in names))
        for name in names:
            snapshot = sub._notifier.hook(name).snapshot()
            assert not sum(snapshot.failures.values())
            assert sub.status()[name].failure is None
    finally:
        sub.stop()


def test_a29d_late_enable_does_not_recover_an_earlier_process_record(loop, owner, views):
    loop.change()
    loop.check("owed")
    loop.sub.stop()
    sub = Subscriber(_plugin(views, required=True)[0], owner.store)
    sub.run_once()
    sub.reconfigure(loop.classifier)
    sub.run_once()
    assert sub._notifier.hook(NAME).snapshot().state == "clear"
    assert not record(views).exists()


def test_a28d_optional_missing_export_cannot_suppress_standalone_changes(owner, views):
    classifier = config(views)
    item = classifier.imports[0]
    missing = replace(
        item, name="later", required=False, export="missing", destination=str(views / "later")
    )
    sub = Subscriber(replace(classifier, imports=(item, missing)), owner.store)
    sub.run_once()
    assert (views / ".state-mirror/started").exists()
    assert sub._notifier.hook(NAME).snapshot().state == "clear"
    publish(owner)
    sub.run_once()
    assert sub._notifier.hook(NAME).snapshot().state == "owed"


def test_a29e_restart_after_zero_timeout(owner, views):
    sub = Subscriber(config(views), owner.store)
    sub.start()
    _wait(lambda: _status(sub).synced)
    thread = sub._thread
    worker = sub._notifier._thread
    sub.stop(timeout=0)
    thread.join(3)
    worker.join(3)
    assert not thread.is_alive()
    assert not worker.is_alive()
    sub.start()
    try:
        assert sub._thread.is_alive()
        assert sub._notifier._thread.is_alive()
    finally:
        sub.stop()


@pytest.mark.parametrize("error", [OSError, RuntimeError])
def test_a6_a37_cleanup_failure_carries_committed_changes(loop, error):
    original = subscriber._Pass._apply

    def fail_after_placement(*args):
        original(*args)
        raise error("cleanup")

    with patch.object(subscriber._Pass, "_apply", fail_after_placement):
        loop.change()
    loop.check("held")
    assert loop.hook.snapshot().kinds == {"update"}
    loop.step(600)
    assert not loop.calls
    loop.sub.run_once()
    loop.step()
    assert loop.calls == [(A, b"changed", b"xx")]


@pytest.mark.parametrize(
    "reason", ["body_missing", "body_mismatch", "backend", "publish_in_flight", "manifest"]
)
def test_a4_failed_pass_before_mutation(loop, owner, reason):
    publish(owner)
    with patch.object(
        subscriber_loop,
        "import_once",
        side_effect=subscriber.ImportFailed(NAME, reason, "injected"),
    ):
        loop.sub.run_once()
    assert _status(loop.sub).failure == reason
    loop.check("clear")
    loop.step(600)
    assert not loop.calls


def test_a7_a8_a9_a10_a11_a59_noop_full_checks_and_repairs(loop, owner, views):
    item = replace(loop.classifier.imports[0], include=("a.conf",))
    loop.sub.reconfigure(replace(loop.classifier, imports=(item,)))
    loop.sub.run_once()
    with patch.object(notify_http.Transport, "post", return_value=None):
        loop.notifier.step(1)
    loop.change()
    view = views / "conf/a.conf"
    sequence = loop.hook.sequence

    def during_request(transport, url, timeout):
        with patch.object(notify_record.Record, "save", side_effect=AssertionError):
            for _ in range(10):
                loop.sub.run_once()
            loop.sub.wake(full=True)
            loop.sub.run_once()
            old = _checkpoint(views)
            (owner.root / "tree/x").write_bytes(b"outside")
            owner.publish()
            loop.sub.run_once()
            assert _checkpoint(views) != old
            view.chmod(0o600)
            loop.sub.check(NAME, full=True)
            assert view.stat().st_mode & 0o777 == 0o640
            assert loop.hook.sequence == sequence

    with patch.object(notify_http.Transport, "post", during_request):
        loop.notifier.step(2)
    loop.check("clear")
    assert _status(loop.sub).failure is None
    assert loop.hook.snapshot().failures["internal"] == 0
    view.write_bytes(b"broken")
    loop.sub.wake(full=True)
    loop.sub.run_once()
    loop.check("owed")
    with patch.object(notify_http.Transport, "post", return_value=None) as post:
        loop.notifier.step(3)
        post.assert_called_once()
    assert view.read_bytes() == b"changed"
    loop.check("clear")


@pytest.mark.parametrize("pending", [True, False])
def test_a49_a59a_first_rename_fails(loop, pending):
    if pending:
        loop.change()
    before = loop.hook.snapshot()
    original = os.replace

    def fail(src, dst, **kwargs):
        if dst == "a.conf":
            loop.step(5)
            raise PermissionError("first rename")
        original(src, dst, **kwargs)

    with patch.object(os, "replace", fail):
        loop.change(b"next")
    assert not loop.calls
    loop.check(before.state)
    assert loop.hook.snapshot().pending_since == before.pending_since
    loop.sub.run_once()
    loop.step()
    assert loop.calls == [(A, b"next", b"xx")]


@pytest.mark.parametrize("crash", [True, False])
def test_a60_a60a_startup_after_first_real_rename(owner, views, crash):
    class Crash(BaseException):
        pass

    classifier = _plugin(views, notify=dict(enabled=True, url=A))[0]
    health = HealthState(allow_poll_only=True)
    sub = Subscriber(classifier, owner.store, health=health)
    original = subscriber._place

    def place(*args):
        original(*args)
        if not health.startup_marked:
            assert json.loads(record(views).read_text())["state"] == "applying"
            health.mark_initial_reconcile(True)
            assert _ready(health) == 200
            assert (views / ".state-mirror/started").exists()
            if crash:
                raise Crash

    with patch.object(subscriber, "_place", place):
        if crash:
            with pytest.raises(Crash):
                sub.run_once()
        else:
            sub.run_once()
    if crash:
        sub = Subscriber(classifier, owner.store)
        assert sub._notifier.hook(NAME).snapshot().state == "held"
        assert sub._notifier.step(time.monotonic() + 10) is None
        sub.run_once()
    try:
        assert test_subscriber._snapshot(views / "conf") == test_subscriber._snapshot(owner.root)
        with patch.object(notify_http.Transport, "post", return_value=None) as post:
            sub._notifier.step(time.monotonic() + 10)
            post.assert_called_once()
        assert not record(views).exists()
    finally:
        sub.stop()


def test_a38_partial_updates_do_not_match_delete(loop, views, owner):
    loop.sub.reconfigure(config(views, events=["delete"]))
    (owner.root / "tree/x").write_bytes(b"second")
    original = subscriber._place

    def place(*args):
        if args[3] == "tree/x":
            raise PermissionError("second")
        original(*args)

    with patch.object(subscriber, "_place", place):
        loop.change()
    assert _status(loop.sub).failure == "local"
    loop.check("clear")
    loop.sub.run_once()
    assert _status(loop.sub).failure is None
    loop.step(10)
    assert not loop.calls


def test_a46_restart_after_real_server_error(owner, views):
    with receiver(b"HTTP/1.1 500 Error\r\n\r\n") as (port, requests):
        classifier = config(views, f"http://127.0.0.1:{port}/reload")
        loop = Loop(owner, views, classifier)
        loop.change()
        loop.notifier.step(1)
        assert len(requests) == 1
        assert loop.hook.snapshot().failures["status"] == 1
        loop.check("owed")
        loop.sub.stop()
    with receiver(port=port) as (_, requests):
        loop.restart()
        try:
            loop.check("held")
            loop.notifier.step(60)
            assert not requests
            loop.sub.run_once()
            loop.notifier.step(61)
            loop.notifier.step(62)
            assert len(requests) == 1
            loop.check("clear")
        finally:
            loop.sub.stop()


def test_a56_a59b_crash_before_rename_preserves_unknown_kinds(loop, views):
    class Crash(BaseException):
        pass

    original = os.replace

    def crash(src, dst, **kwargs):
        if dst == "a.conf":
            raise Crash
        original(src, dst, **kwargs)

    view = views / "conf/a.conf"
    view.write_bytes(b"drift")
    with patch.object(os, "replace", crash), pytest.raises(Crash):
        loop.sub.check(NAME, full=True)
    loop.check("applying")
    view.write_bytes(b"one")
    loop.restart()
    loop.check("held")
    assert loop.hook.snapshot().kinds_unknown
    loop.sub.reconfigure(config(views, events=["delete"]))
    loop.sub.run_once()
    loop.check("owed")
    loop.sub.reconfigure(loop.classifier)
    loop.check("owed")
    loop.step()
    assert len(loop.calls) == 1
    loop.check("clear")


def test_a28d_standalone_optional_first_publication_after_startup(owner, views):
    classifier = _plugin(views, notify=dict(enabled=True, url=A))[0]
    store = _DownStore(owner.store)
    store.down = True
    sub = Subscriber(classifier, store)
    sub.run_once()
    assert (views / ".state-mirror/started").exists()
    store.down = False
    sub.run_once()
    assert sub._notifier.hook(NAME).snapshot().state == "owed"


def test_a29e_restart_waits_for_interrupted_worker(owner, views, monkeypatch):
    entered = threading.Event()
    release = threading.Event()
    attempts = []

    def post(transport, url, timeout):
        attempts.append(url)
        if len(attempts) == 1:
            entered.set()
            assert release.wait(5)
            return "stopped"
        return None

    monkeypatch.setattr(notify_http.Transport, "post", post)
    sub = Subscriber(config(views, debounceMilliseconds=1), owner.store)
    sub.run_once()
    publish(owner)
    sub.start()
    try:
        assert entered.wait(3)
        thread = sub._thread
        worker = sub._notifier._thread
        sub.stop(timeout=0)
        thread.join(3)
        assert not thread.is_alive()
        assert worker.is_alive()
        joining = threading.Event()
        join = worker.join

        def observed_join(*args):
            joining.set()
            join(*args)

        monkeypatch.setattr(worker, "join", observed_join)
        restart = threading.Thread(target=sub.start)
        restart.start()
        assert joining.wait(2)
        release.set()
        restart.join(3)
        assert not restart.is_alive()
        _wait(lambda: sub._notifier.hook(NAME).snapshot().state == "clear")
        assert attempts == [A, A]
    finally:
        release.set()
        sub.stop()
