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

"""Crash recovery, provisional records and the startup barrier."""

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from unittest.mock import patch

import pytest
import test_subscriber

from state_mirror import notify_record
from state_mirror.health import HealthState, render_metrics
from state_mirror.notifier import Notifier
from state_mirror.subscriber import ImportFailed, ImportResult, import_once

views = test_subscriber.views
owner = test_subscriber.owner
NAME = "ufm-conf"


class Pod:
    now = 0
    reply = None

    def __init__(self, views, *, roots=(), **config):
        self.views = views
        self.marker = views / ".state-mirror/started"
        self.record = views / ".state-mirror/notify/ufm-conf.json"
        self.classifier, self.item = test_subscriber._plugin(
            views, notify=dict(enabled=True, url="http://localhost:8888/r", **config)
        )
        if roots:
            self.classifier = replace(self.classifier, view_roots=(str(views), *map(str, roots)))
        self.sent = []
        self.restart()

    def restart(self):
        self.notifier = Notifier(
            self.classifier,
            clock=lambda: self.now,
            wall_clock=lambda: 2000 + self.now,
            jitter=lambda a, b: 1,
            transport=self,
        )
        self.health = HealthState(allow_poll_only=True)
        self.health.set_startup_callback(self.notifier.mark_started)
        self.hook = self.notifier.hook(NAME)

    def ready(self):
        self.health.mark_initial_reconcile(True)
        check_ready(self.health, True)

    def post(self, url, timeout):
        self.sent.append(self.now)
        return self.reply

    def step(self, when):
        self.now = when
        self.notifier.step(when)

    def change(self, **kwargs):
        self.hook.begin()
        self.hook.finish(ImportResult(NAME, 1, 10, updated=("x",), **kwargs))

    def check(self, state):
        snapshot = self.hook.snapshot()
        assert snapshot.state == state
        if state == "clear":
            assert not self.record.exists()
            return
        data = json.loads(self.record.read_text())
        assert data["state"] == state
        assert (data["epoch"], data["revision"]) == self.hook.revision
        assert data["kinds"] == sorted(snapshot.kinds)
        assert data["kinds_unknown"] == snapshot.kinds_unknown
        assert data["pending_since"] == (snapshot.pending_since or 2000 + self.now)


def check_ready(health, expected):
    assert health.is_ready() is expected
    assert f"state_mirror_ready {int(expected)}" in render_metrics(health).splitlines()


def failed():
    error = ImportFailed(NAME, "local", "disk full")
    error.changes.updated.append("x")
    return error


def test_a28a_first_copy(owner, views):
    pod = Pod(views)
    result = import_once(owner.store, pod.classifier, pod.item, before_change=pod.hook.begin)
    assert (views / "conf/a.conf").read_bytes() == b"one"
    pod.check("applying")
    pod.hook.finish(result)
    pod.check("clear")
    pod.ready()
    pod.step(10)
    assert not pod.sent


def test_a28g_first_copy_in_three_passes(views):
    pod = Pod(views)
    for result in (
        ImportResult(NAME, 1, 1, created=("a",), complete=False),
        failed(),
        ImportResult(NAME, 1, 2, created=("c",)),
    ):
        pod.hook.begin()
        pod.check("applying")
        pod.hook.finish(result)
        pod.check("clear")
        pod.step(10)
    assert not pod.sent


def test_a28b_opt_in_retry_before_receiver_starts(views):
    pod = Pod(views, notifyOnInitialSync=True)
    pod.change()
    pod.reply = "connect"
    pod.step(1)
    pod.ready()
    pod.step(2)
    pod.step(4)
    pod.reply = None
    pod.step(5)
    pod.step(8)
    pod.step(20)
    assert pod.sent == [1, 2, 4, 8]
    assert pod.hook.snapshot().failures["connect"] == 3
    pod.check("clear")


def test_a28h_a30h_markers_precede_readiness_and_probe_only_reads(views, tmp_path):
    root = tmp_path / "other"
    root.mkdir()
    pod = Pod(views, roots=[root])
    entered, release = threading.Event(), threading.Event()
    write = notify_record.write_marker

    def blocked(path):
        entered.set()
        assert release.wait(5)
        write(path)

    with patch.object(notify_record, "write_marker", blocked), ThreadPoolExecutor(1) as pool:
        future = pool.submit(pod.ready)
        assert entered.wait(5)
        try:
            check_ready(pod.health, False)
        finally:
            release.set()
        future.result()
    assert pod.marker.is_file()
    assert (root / ".state-mirror/started").is_file()
    with (
        patch("builtins.open", side_effect=AssertionError),
        patch("os.open", side_effect=AssertionError),
        patch("os.stat", side_effect=AssertionError),
    ):
        assert pod.health.is_ready()
    pod.change()
    pod.step(1)
    assert pod.sent == [1]


def test_a28d_a28e_latch_survives_marker_loss_and_fencing(views):
    pod = Pod(views)
    pod.ready()
    pod.health.mark_publisher_fenced()
    check_ready(pod.health, False)
    assert pod.marker.is_file()
    pod.change()
    pod.step(1)
    pod.marker.unlink()
    pod.change()
    pod.step(2)
    assert pod.sent == [1, 2]


def test_a28i_a30h_failed_marker_keeps_latch(views, caplog):
    pod = Pod(views)
    check_ready(pod.health, False)
    with patch.object(notify_record, "write_marker", side_effect=PermissionError):
        pod.ready()
    assert not pod.marker.exists()
    assert "Cannot write startup marker" in caplog.text
    assert pod.hook.snapshot().record_failures == 1
    pod.change()
    pod.step(1)
    assert pod.sent == [1]


@pytest.mark.parametrize("opt_in", [False, True])
def test_a28j_drop_unstarted_debt(views, opt_in):
    pod = Pod(views, notifyOnInitialSync=opt_in)
    pod.ready()
    pod.change()
    pod.marker.unlink()
    pod.restart()
    pod.check("clear")
    pod.ready()
    pod.step(100)
    assert not pod.sent


def test_a28k_a30h_no_callback_then_attach(views):
    health = HealthState(allow_poll_only=True)
    check_ready(health, False)
    health.mark_initial_reconcile(True)
    check_ready(health, True)
    assert health.startup_marked
    assert not list(views.iterdir())
    pod = Pod(views)
    health.set_startup_callback(pod.notifier.mark_started)
    assert pod.marker.is_file()
    pod.change()
    pod.step(1)
    assert pod.sent == [1]


@pytest.mark.parametrize(
    "field", ["deployment_id", "export", "owner", "destination", "schema_version", "invalid"]
)
def test_a46b_a46c_discard_invalid_records(views, caplog, field):
    pod = Pod(views)
    pod.ready()
    pod.change()
    data = json.loads(pod.record.read_text())
    data[field] = "other"
    pod.record.write_text("{" if field == "invalid" else json.dumps(data))
    pod.restart()
    assert "ignoring unreadable notification record" in caplog.text
    pod.check("clear")
    pod.hook.finish(ImportResult(NAME, 1, 10))
    pod.step(30)
    assert not pod.sent


def test_a46d_unwritable_record_does_not_prevent_apply_or_delivery(owner, views):
    pod = Pod(views)
    pod.ready()
    with patch.object(notify_record.Record, "_directory", side_effect=PermissionError):
        result = import_once(owner.store, pod.classifier, pod.item, before_change=pod.hook.begin)
        pod.hook.finish(result)
        pod.step(1)
    assert (views / "conf/a.conf").read_bytes() == b"one"
    assert pod.sent == [1]
    assert pod.hook.snapshot().record_failures == 1
    pod.check("clear")


@pytest.mark.parametrize("source", ["applying", "failed", "incomplete", "owed"])
def test_a46a_a46f_a46g_a59b_hold_until_complete(views, source):
    pod = Pod(views, events=["delete"] if source == "applying" else ["update"])
    pod.ready()
    pod.hook.begin()
    if source == "failed":
        pod.hook.finish(failed())
    elif source != "applying":
        pod.hook.finish(ImportResult(NAME, 1, 1, updated=("x",), complete=source == "owed"))
    pod.check(source if source in ("applying", "owed") else "held")
    pod.restart()
    pod.check("held")
    assert pod.hook.snapshot().kinds_unknown == (source == "applying")
    for when in range(60, 601, 60):
        pod.hook.finish(ImportResult(NAME, 1, 1, complete=False))
        pod.step(when)
        pod.check("held")
    assert not pod.sent
    pod.hook.finish(ImportResult(NAME, 1, 2))
    pod.check("owed")
    pod.step(601)
    pod.step(602)
    assert pod.sent == [601]
    pod.check("clear")


def test_a46i_a59a_restore_record_after_failed_first_mutation(views):
    pod = Pod(views)
    pod.ready()
    empty = ImportFailed(NAME, "local", "replace")
    for state in ("clear", "owed", "held"):
        pod.check(state)
        before = pod.record.read_bytes() if state != "clear" else None
        pod.hook.begin()
        pod.check("applying")
        pod.hook.finish(empty)
        pod.check(state)
        if before:
            assert pod.record.read_bytes() == before
        pod.change(complete=state == "clear")
        pod.now += 5
    pod.check("held")
    pod.hook.finish(ImportResult(NAME, 1, 12))
    pod.check("owed")
    pod.reply = "status"
    pod.step(20)
    pod.check("owed")
    pod.reply = None
    pod.step(22)
    pod.check("clear")


@pytest.mark.parametrize("value", [2000, None, 99999])
def test_a46j_pending_age_across_repeated_restarts(views, value):
    pod = Pod(views)
    pod.ready()
    pod.change()
    data = json.loads(pod.record.read_text())
    if value is None:
        del data["pending_since"]
    else:
        data["pending_since"] = value
    pod.record.write_text(json.dumps(data))
    for pod.now in (1200, 1300, 1400):
        pod.restart()
        pod.check("held")
        assert pod.hook.snapshot().pending_since == (2000 if value == 2000 else 3200)


def test_a51_old_owed_is_not_safe_to_send_after_crash(views):
    pod = Pod(views)
    pod.ready()
    pod.change()
    first, second = views / "a", views / "b"
    second.write_text("old")
    with patch.object(notify_record.Record, "save", side_effect=PermissionError):
        pod.hook.begin()
        first.write_text("new")
    assert json.loads(pod.record.read_text())["state"] == "owed"
    pod.restart()
    pod.check("held")
    pod.step(10)
    assert not pod.sent
    pod.hook.begin()
    second.write_text("new")
    pod.hook.finish(ImportResult(NAME, 1, 11, updated=("b",)))
    pod.step(11)
    assert pod.sent == [11]


@pytest.mark.parametrize("crash", [True, False])
def test_a60_a60a_marker_during_initial_copy(views, crash):
    pod = Pod(views)
    pod.hook.begin()
    (views / "first").write_text("changed")
    pod.ready()
    pod.check("applying")
    if crash:
        pod.restart()
        pod.check("held")
        pod.step(10)
        assert not pod.sent
    pod.hook.finish(ImportResult(NAME, 1, 1, created=() if crash else ("first",)))
    pod.step(12)
    assert pod.sent == [12]
    pod.check("clear")


def test_a57_startup_and_pass_end_on_both_sides_of_marker(views):
    with ThreadPoolExecutor(1) as pool:
        for i in range(500):
            pod = Pod(views)
            pod.hook.begin()
            release = threading.Event()

            def blocked(operation, release=release):
                assert release.wait(5)
                operation()

            def finish(pod=pod):
                pod.hook.finish(ImportResult(NAME, 1, 1, created=("x",)))

            after = i % 2
            future = pool.submit(blocked, finish if after else pod.ready)
            if after:
                pod.ready()
            else:
                finish()
            release.set()
            future.result()
            assert pod.marker.is_file()
            assert pod.health.is_ready()
            pod.step(1)
            assert len(pod.sent) == after
            pod.check("clear")
            pod.marker.unlink()


def test_a46i_a59_unchanged_revision_preserves_owed_record(views):
    pod = Pod(views)
    pod.ready()
    pod.change()
    with patch.object(notify_record.Record, "save", side_effect=AssertionError):
        pod.hook.finish(ImportResult(NAME, 1, 11, unchanged=1))
    pod.check("owed")
    pod.step(1)
    assert pod.hook.snapshot().notified == (1, 10)
    pod.check("clear")
