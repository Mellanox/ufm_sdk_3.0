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

"""Notifier transitions with a controllable clock and loopback transport checks."""

import logging
import random
import socket
import threading
import time
from dataclasses import replace

import pytest
import test_subscriber
from test_notify_http import OK, hang, listener, receiver

from state_mirror import notifier as module
from state_mirror import subscriber
from state_mirror.classifier import Import, Notify, Owner
from state_mirror.notifier import Notifier
from state_mirror.subscriber import ImportFailed, ImportResult, import_once

owner = test_subscriber.owner
views = test_subscriber.views


def item(name="a", **config):
    config.setdefault("enabled", True)
    config.setdefault("url", f"http://localhost:8080/{name}")
    return Import(name, Owner("ufm"), "conf", f"/views/{name}", notify=Notify(**config))


class Fake:
    now = 0.0
    reply = None

    def __init__(self, *imports, **options):
        self.sent = []
        options.setdefault("jitter", lambda low, high: 1.0)
        self.notifier = Notifier(
            imports or [item()],
            clock=lambda: self.now,
            wall_clock=lambda: 1000 + self.now,
            transport=self,
            **options,
        )

    def post(self, url, timeout):
        self.sent.append((url, self.now))
        return self.reply() if callable(self.reply) else self.reply

    def trigger(self, when, name="a", revision=1, **changes):
        self.now = when
        hook = self.notifier.hook(name)
        hook.begin()
        hook.finish(ImportResult(name, 1, revision, **(changes or {"updated": ("x",)})))

    def step(self, when):
        self.now = when
        return self.notifier.step(when)

    @property
    def hook(self):
        return self.notifier.hook("a")

    @property
    def status(self):
        return self.hook.snapshot()

    @property
    def times(self):
        return [when for _, when in self.sent]


def test_a1_a2_disabled_imports():
    notifier = Notifier([replace(item(), notify=Notify()), item("b", enabled=False)])
    notifier.start()
    assert notifier.hook("a") is None
    assert notifier.hook("b") is None
    assert notifier.step(100) is None
    notifier.stop()


def apply(owner, views, hook, **fields):
    try:
        result = import_once(
            owner.store, *test_subscriber._plugin(views, **fields), before_change=hook.begin
        )
    except ImportFailed as exc:
        hook.finish(exc)
        raise
    hook.finish(result)
    return result


def test_a3_a7_a8_a9_a10_a11_view_changes(owner, views):
    fake = Fake()
    view = views / "conf/a.conf"
    seen = []
    fake.reply = lambda: seen.append(view.read_bytes())
    apply(owner, views, fake.hook, include=["a.conf"])
    fake.step(0.5)
    assert seen == [b"one"]
    for _ in range(10):
        assert fake.step(1) is None
    apply(owner, views, fake.hook, include=["a.conf"])
    (owner.root / "tree/x").write_bytes(b"outside include")
    owner.publish()
    apply(owner, views, fake.hook, include=["a.conf"])
    view.chmod(0o600)
    apply(owner, views, fake.hook, include=["a.conf"])
    fake.step(30)
    assert seen == [b"one"]
    view.write_bytes(b"broken")
    apply(owner, views, fake.hook, include=["a.conf"])
    fake.step(31)
    assert seen == [b"one", b"one"]


@pytest.mark.parametrize(
    "reason", ["body_missing", "body_mismatch", "backend", "publish_in_flight", "manifest"]
)
def test_a4_failure_before_any_change(reason):
    fake = Fake()
    fake.hook.finish(ImportFailed("a", reason, "no changes"))
    assert fake.step(100) is None
    assert fake.status.state == "clear"
    assert not fake.sent


@pytest.mark.parametrize("already_placed", [True, False])
@pytest.mark.parametrize("deletes_only", [True, False])
def test_a6_a36_a37_a38_partial_pass(owner, views, monkeypatch, already_placed, deletes_only):
    test_subscriber._run(owner.store, views)
    (owner.root / "a.conf").write_bytes(b"new")
    (owner.root / "tree/x").write_bytes(b"also new")
    owner.publish()
    fake = Fake(item(events=("delete",)) if deletes_only else item())
    original = subscriber._place

    def place(*args):
        if args[3] == "tree/x":
            if already_placed:
                original(*args)
            raise PermissionError("injected")
        original(*args)

    with monkeypatch.context() as patch:
        patch.setattr(subscriber, "_place", place)
        with pytest.raises(ImportFailed) as failed:
            apply(owner, views, fake.hook)
    assert failed.value.changes.updated[0] == "a.conf"
    assert fake.status.state == ("clear" if deletes_only else "held")
    assert fake.step(610) is None
    assert not fake.sent
    apply(owner, views, fake.hook)
    fake.step(611)
    assert len(fake.sent) == (0 if deletes_only else 1)
    assert test_subscriber._snapshot(views / "conf") == test_subscriber._snapshot(owner.root)


def test_a50_a52_a53_partial_removals_held_until_complete():
    fake = Fake(item(events=("delete",)))
    failure = ImportFailed("a", "local", "failed after removal")
    failure.changes.removed.append("x")
    fake.hook.begin()
    fake.hook.finish(failure)
    assert fake.status.kinds == {"delete"}
    assert fake.status.state == "held"
    fake.step(10)
    fake.trigger(11, created=("y",))
    fake.step(12)
    assert fake.times == [12]


@pytest.mark.parametrize(
    ("events", "expected"), [(("delete",), [3.5]), (("create", "update"), [1.5, 2.5])]
)
def test_a11a_a11b_event_filter(events, expected):
    fake = Fake(item(events=events))
    for t, field in enumerate(("created", "updated", "removed"), 1):
        fake.trigger(t, **{field: ("x",)})
        fake.step(t + 0.5)
    assert fake.times == expected


def test_a11c_one_call_for_multiple_kinds():
    fake = Fake()
    fake.trigger(0, created=("x",), removed=("y",))
    assert fake.status.kinds == {"create", "delete"}
    fake.step(1)
    assert fake.step(2) is None
    assert fake.times == [1]


def test_a11d_a11e_a11f_hold_pauses_retry_until_complete():
    fake = Fake()
    fake.trigger(0, created=("x",), complete=False)
    for revision in range(2, 5):
        fake.hook.finish(ImportResult("a", 1, revision, complete=False))
        assert fake.step(revision) is None
        assert fake.status.state == "held"
    fake.hook.finish(ImportResult("a", 1, 5))
    fake.reply = "connect"
    fake.step(4.5)
    fake.trigger(5, updated=("x",), complete=False)
    fake.step(20)
    assert fake.times == [4.5]
    fake.reply = None
    fake.hook.finish(ImportResult("a", 1, 7))
    fake.step(21)
    assert fake.times == [4.5, 21]
    assert fake.status.state == "clear"


def test_a49_a59a_applying_blocks_dispatch_then_first_change_fails():
    fake = Fake()
    fake.trigger(0)
    before = fake.status
    fake.hook.begin()
    assert fake.status.state == "applying"
    for t in range(1, 5):
        assert fake.step(t) is None
    fake.hook.finish(ImportFailed("a", "local", "replace failed"))
    assert fake.status == before
    fake.step(5)
    assert fake.times == [5]


def test_a49b_acknowledgement_during_next_pass():
    fake = Fake()
    fake.trigger(0, revision=10)
    fake.reply = fake.hook.begin
    fake.step(5)
    assert fake.status.notified == (1, 10)
    assert fake.status.state == "applying"
    fake.now = 5.1
    fake.hook.finish(ImportResult("a", 1, 11, updated=("x",)))
    fake.reply = None
    assert fake.step(5.2) == 5.6
    fake.step(5.6)
    assert fake.status.notified == (1, 11)


def test_a59_unchanged_check_does_not_invalidate_ack():
    fake = Fake()
    fake.trigger(0, revision=10)
    fake.reply = lambda: fake.hook.finish(ImportResult("a", 1, 11, unchanged=1))
    fake.step(1)
    assert fake.status.notified == (1, 10)
    assert fake.status.state == "clear"
    assert fake.times == [1]


def test_a12_a13_debounce_and_coalescing():
    fake = Fake()
    fake.trigger(0)
    assert fake.step(0.499) == 0.5
    fake.step(0.5)
    fake.trigger(1)
    fake.trigger(1.2)
    fake.trigger(1.4)
    assert fake.step(1.899) == 1.9
    fake.step(1.9)
    assert fake.times == [0.5, 1.9]
    assert fake.status.coalesced == 2


def test_a14_continuous_changes_hit_cap():
    fake = Fake()
    for tick in range(17):
        fake.trigger(tick * 0.3)
        fake.step(fake.now)
    assert fake.step(4.999) == 5
    fake.step(5)
    assert fake.times == [5]


def test_a15a_a49a_new_batch_during_request_resets_cap():
    fake = Fake()
    fake.trigger(0, revision=10)
    fake.reply = lambda: fake.trigger(5.1, revision=11)
    fake.step(5)
    assert fake.status.notified == (1, 10)
    assert fake.status.state == "owed"
    assert fake.step(5.2) == 5.6
    fake.reply = None
    fake.step(5.6)
    assert fake.status.notified == (1, 11)
    assert fake.times == [5, 5.6]


def test_a15b_independent_debounce():
    fake = Fake(item(), item("b", debounce_milliseconds=100))
    fake.trigger(0)
    fake.trigger(0, "b")
    fake.step(0.1)
    fake.step(0.5)
    assert fake.sent == [(item("b").notify.url, 0.1), (item().notify.url, 0.5)]


def test_a16_a20a_a20c_capped_backoff_and_repeated_triggers():
    fake = Fake()
    fake.reply = "connect"
    fake.trigger(-0.5)
    expected = [0, 1, 3, 7, 15, 31, 63, 123, 183]
    for when in expected:
        if when == 123:
            fake.trigger(122.9)
        if when == 183:
            for tick in range(100):
                fake.trigger(153 + tick * 0.3)
                assert fake.step(fake.now) == 183
        assert fake.step(when - 0.001) == when
        fake.step(when)
    assert fake.times == expected
    assert fake.status.retries == 8
    assert fake.status.failures["connect"] == 9


def test_a17_recovery(caplog):
    caplog.set_level(logging.INFO, logger="state_mirror.notifier")
    fake = Fake()
    fake.trigger(0)
    fake.reply = "connect"
    for when in (0.5, 1.5, 3.5):
        fake.step(when)
    fake.reply = None
    fake.step(7.5)
    assert fake.step(100) is None
    assert fake.status.attempts == 4
    assert fake.status.retries == 3
    assert fake.status.consecutive_failures == 0
    assert fake.status.last_success == 1007.5
    assert caplog.text.count("notification recovered") == 1
    assert caplog.text.count("notification failed") == 1


@pytest.mark.parametrize(
    ("replies", "reason"),
    [
        ([b"HTTP/1.1 500 Error\r\n", b"HTTP/1.1 404 Missing\r\n", OK], "status"),
        ([b"", OK], "protocol"),
    ],
)
def test_a18_a43_retry_with_real_receiver(replies, reason):
    # One endpoint processes every POST, including the one it fails to acknowledge.

    seen = []
    with listener() as server:

        def serve():
            for reply in replies:
                conn, _ = server.accept()
                with conn, conn.makefile("rb") as stream:
                    seen.append(stream.readline())
                    while stream.readline() not in (b"\r\n", b""):
                        pass
                    conn.sendall(reply)

        worker = threading.Thread(target=serve, daemon=True)
        worker.start()
        config = item(url=f"http://localhost:{server.getsockname()[1]}/reload")
        notifier = Notifier([config], clock=lambda: 0, jitter=lambda *_: 1)
        hook = notifier.hook("a")
        try:
            hook.begin()
            hook.finish(ImportResult("a", 1, 1, updated=("x",)))
            for when in (0.5, 1.5, 3.5):
                notifier.step(when)
            worker.join(2)
            assert not worker.is_alive()
            assert seen == [b"POST /reload HTTP/1.1\r\n"] * len(replies)
            assert hook.snapshot().failures[reason] == len(replies) - 1
            assert hook.snapshot().state == "clear"
        finally:
            notifier.stop()


def test_a20b_jitter_never_exceeds_sixty():
    fake = Fake(jitter=random.uniform)
    fake.trigger(0)
    fake.reply = "timeout"
    when = 0.5
    for attempt in range(500):
        fake.step(when)
        due = fake.step(when)
        base = min(60, 2 ** min(6, attempt))
        assert when + 0.8 * base <= due <= when + min(60, 1.2 * base)
        when = due


@pytest.mark.parametrize("reason", ["timeout", "status", "redirect", "internal"])
def test_a16_retries_each_failure(reason):
    fake = Fake()
    fake.trigger(0)
    if reason == "internal":

        def unexpected():
            raise RuntimeError

        fake.reply = unexpected
    else:
        fake.reply = reason
    fake.step(0.5)
    assert fake.step(1) == 1.5
    assert fake.status.failures[reason] == 1


def test_a42_a42a_hanging_imports_yield_to_eligible_peer():
    fake = Fake(*[item(name, timeout_seconds=1) for name in "abcd"])
    for name in "abcd":
        fake.trigger(0, name)

    def send():
        if fake.sent[-1][0].endswith("/d"):
            return None
        fake.now += 1
        return "timeout"

    fake.reply = send
    for _ in range(4):
        fake.step(max(0.5, fake.now))
    assert [url[-1] for url, _ in fake.sent] == list("abcd")
    for tick in range(6, 61, 3):
        fake.trigger(tick, "d")
        start = len(fake.sent)
        fake.step(tick + 0.5)
        while fake.sent[-1][0][-1] != "d":
            assert len(fake.sent) - start <= 3
            fake.step(fake.now)
        order = [url[-1] for url, _ in fake.sent[start:]]
        assert len(order) == len(set(order))


@pytest.mark.parametrize("duration", [0.05, 0.3])
def test_a54_round_robin_under_continuous_updates(duration):
    fake = Fake(item(debounce_milliseconds=100), item("d", debounce_milliseconds=100))
    # Change A every 100 ms for a minute, including while its POST is in flight.
    # D becomes eligible after A has already had several turns.
    next_tick = 0

    def publish_until(end):
        nonlocal next_tick
        while next_tick <= 600 and next_tick / 10 <= end:
            fake.trigger(next_tick / 10)
            if next_tick == 301:
                fake.trigger(30.1, "d")
            next_tick += 1

    def answer():
        end = fake.now + duration
        publish_until(end)
        fake.now = end

    fake.reply = answer
    for tick in range(601):
        now = tick / 10
        if now < fake.now:
            continue
        publish_until(now)
        fake.step(now)
    order = [url[-1] for url, when in fake.sent if when >= 30.2]
    assert order.count("d") == 1
    assert order.index("d") <= 1
    assert "a" in order[order.index("d") + 1 :]


@pytest.mark.parametrize("reason", [None, "status"])
def test_a39_a55_previous_endpoint_answer(reason):
    fake = Fake()
    fake.trigger(0)
    new = item(url="http://localhost:8090/new")

    def reload():
        fake.notifier.reconfigure([new])
        return reason

    fake.reply = reload
    fake.step(1)
    assert fake.status.state == "owed"
    assert fake.status.consecutive_failures == 0
    assert fake.status.failures["status"] == int(reason is not None)
    fake.reply = None
    fake.step(1)
    assert fake.sent[-1][0] == new.notify.url
    assert fake.status.attempts == 2
    assert fake.status.state == "clear"


def test_a40_a55a_disable_enable_during_request():
    fake = Fake()
    fake.trigger(0)

    def reload():
        fake.notifier.reconfigure([item(enabled=False)])
        fake.notifier.reconfigure([item()])
        fake.trigger(1, revision=2)

    fake.reply = reload
    fake.step(0.5)
    assert fake.status.notified is None
    assert fake.status.last_success == 0
    assert fake.status.attempts == 0
    fake.reply = None
    fake.step(1.5)
    assert fake.status.notified == (1, 2)
    assert len(fake.sent) == 2


def test_a56_filter_pending_kinds():
    fake = Fake()
    fake.trigger(0)
    fake.notifier.reconfigure([item(events=("delete",))])
    assert fake.status.state == "clear"
    fake.notifier.reconfigure([item()])
    fake.step(10)
    assert not fake.sent


@pytest.mark.parametrize(
    "change", [{"export": "other"}, {"owner": Owner("plugin", "test")}, {"destination": "/views/z"}]
)
def test_a41_replaced_import_cannot_inherit_pending(change):
    fake = Fake()
    fake.trigger(0)
    fake.notifier.reconfigure([replace(item(), **change)])
    assert fake.status.state == "clear"
    assert fake.step(1) is None


def test_a15_worker_debounces_real_requests():
    arrived = threading.Event()
    received = []

    def respond(conn, done):
        received.append(time.monotonic())
        conn.sendall(OK)
        arrived.set()

    with receiver(respond) as (port, requests):
        notifier = Notifier([item(url=f"http://localhost:{port}", debounce_milliseconds=200)])
        hook = notifier.hook("a")
        notifier.start()
        try:
            for revision in range(5):
                hook.begin()
                last = time.monotonic()
                hook.finish(ImportResult("a", 1, revision, updated=("x",)))
            assert arrived.wait(2)
            assert received[0] >= last + 0.2
            assert len(requests) == 1
            assert hook.snapshot().coalesced == 4
        finally:
            notifier.stop()


def test_a45_stop_preserves_pending():
    waiting = threading.Event()

    def never_answer(conn, done):
        waiting.set()
        hang(conn, done)

    with receiver(never_answer) as (port, _):
        notifier = Notifier(
            [item(url=f"http://localhost:{port}", debounce_milliseconds=1, timeout_seconds=60)]
        )
        hook = notifier.hook("a")
        hook.begin()
        hook.finish(ImportResult("a", 1, 1, updated=("x",)))
        notifier.start()
        try:
            assert waiting.wait(2)
        finally:
            notifier.stop(timeout=2)
        assert not notifier._thread.is_alive()
        assert hook.snapshot().state == "owed"
        assert sum(hook.snapshot().failures.values()) == 0


def test_a11a_filtered_change_does_not_extend_debounce():
    fake = Fake(item(events=("delete",)))
    fake.trigger(0, removed=("file",))
    fake.trigger(0.4, updated=("other",))
    fake.step(0.5)
    assert fake.times == [0.5]
    assert fake.status.coalesced == 0


def test_a56_only_unacknowledged_kinds_survive_filter_change():
    fake = Fake()
    fake.trigger(0, created=("one",))
    fake.reply = lambda: fake.trigger(1, updated=("two",))
    fake.step(0.5)
    assert fake.status.kinds == {"update"}
    assert fake.status.pending_since == 1001
    fake.notifier.reconfigure([item(events=("create",))])
    assert fake.status.state == "clear"


def test_a16_transport_creation_failure_retries(monkeypatch):
    fake = Fake()
    notifier = Notifier([item()], clock=lambda: 0, jitter=lambda *_: 1)
    hook = notifier.hook("a")
    hook.begin()
    hook.finish(ImportResult("a", 1, 1, created=("x",)))

    def exhausted():
        raise OSError("no file descriptors")

    monkeypatch.setattr(module, "Transport", exhausted)
    notifier.step(0.5)
    assert hook.snapshot().failures["internal"] == 1
    assert notifier.step(1) == 1.5
    monkeypatch.setattr(module, "Transport", lambda: fake)
    notifier.step(1.5)
    assert hook.snapshot().state == "clear"
    assert hook.snapshot().attempts == 2


def test_a29e_stop_between_worker_iterations(monkeypatch):
    notifier = Notifier([item()])
    clear = notifier._wake.clear
    entered = threading.Event()
    release = threading.Event()

    def block_clear():
        entered.set()
        release.wait(2)
        clear()

    monkeypatch.setattr(notifier._wake, "clear", block_clear)
    notifier.start()
    try:
        assert entered.wait(2)
        notifier.stop(timeout=0)
        release.set()
        notifier._thread.join(2)
        assert not notifier._thread.is_alive()
    finally:
        release.set()
        notifier._wake.set()


def test_a3_receiver_observes_committed_view(owner, views):
    seen = []

    def inspect(conn, done):
        seen.append(test_subscriber._snapshot(views / "conf"))
        conn.sendall(OK)

    with receiver(inspect) as (port, requests):
        notifier = Notifier([item(url=f"http://127.0.0.1:{port}")], clock=lambda: 0)
        try:
            apply(owner, views, notifier.hook("a"))
            notifier.step(0.5)
            assert seen == [test_subscriber._snapshot(owner.root)]
            assert len(requests) == 1
        finally:
            notifier.stop()


def test_a15a_a49a_pass_runs_while_receiver_holds_first_ack():
    received = threading.Event()
    release = threading.Event()
    done = threading.Event()
    with listener() as server:

        def serve():
            for event in (received, done):
                conn, _ = server.accept()
                with conn, conn.makefile("rb") as stream:
                    while stream.readline() not in (b"\r\n", b""):
                        pass
                    event.set()
                    release.wait(3)
                    conn.sendall(OK)

        worker = threading.Thread(target=serve, daemon=True)
        worker.start()
        config = item(url=f"http://127.0.0.1:{server.getsockname()[1]}", debounce_milliseconds=5)
        notifier = Notifier([config])
        hook = notifier.hook("a")
        notifier.start()
        try:
            hook.begin()
            hook.finish(ImportResult("a", 1, 10, created=("first",)))
            assert received.wait(2)
            hook.begin()
            hook.finish(ImportResult("a", 1, 11, updated=("second",)))
            assert not release.is_set()
            release.set()
            assert done.wait(2)
            assert hook.snapshot().attempts == 2
        finally:
            release.set()
            notifier.stop()
            worker.join(3)


def test_a16_real_connection_refused():
    # macOS can leave a connection pending until the bound socket closes.
    with socket.socket() as reserved:
        reserved.bind(("127.0.0.1", 0))
        config = item(url=f"http://127.0.0.1:{reserved.getsockname()[1]}")
    notifier = Notifier([config], clock=lambda: 0, jitter=lambda *_: 1)
    hook = notifier.hook("a")
    try:
        hook.begin()
        hook.finish(ImportResult("a", 1, 1, created=("x",)))
        notifier.step(0.5)
        assert hook.snapshot().failures["connect"] == 1
        assert notifier.step(1) == 1.5
    finally:
        notifier.stop()
