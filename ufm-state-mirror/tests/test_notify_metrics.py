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

"""The notification series come from the last published snapshot of each hook."""

import json
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pytest
import test_subscriber
import yaml
from test_notify_loop import NAME, A, B, Loop, config, record
from test_subscriber_loop import _applied, _status

from state_mirror import notify_record
from state_mirror.classifier import Classifier
from state_mirror.health import HealthState, handle_request
from state_mirror.subscriber import ImportResult
from state_mirror.subscriber_loop import Subscriber

owner = test_subscriber.owner
views = test_subscriber.views
PREFIX = "state_mirror_import_notify_"


@pytest.fixture
def loop(owner, views):
    runner = Loop(owner, views)
    try:
        yield runner
    finally:
        runner.sub.stop()
        if runner.notifier is not runner.sub._notifier:
            runner.notifier.stop()


def scrape(health):
    code, _, body = handle_request("/metrics", health)
    assert code == 200
    return body.decode().splitlines()


def metrics(health):
    result = {}
    for line in scrape(health):
        if not line.startswith(PREFIX):
            continue
        key, number = line[len(PREFIX) :].split()
        name, labels = key.split("{")
        if name == "failures_total":
            assert labels.startswith('import="ufm-conf",reason="')
            reason = labels.split('reason="')[1][:-2]
            assert labels == 'import="ufm-conf",reason="' + reason + '"}'
            result.setdefault(name, {})[reason] = int(number)
        else:
            assert labels == 'import="ufm-conf"}'
            result[name] = float(number)
    return result


def test_a30_series_on_first_scrape(loop):
    expected = {
        "enabled": 1,
        "pending": 0,
        "held": 0,
        "pending_since_timestamp_seconds": 0,
        "attempts_total": 0,
        "record_failures_total": 0,
        "consecutive_failures": 0,
        "failures_total": dict.fromkeys(
            ("connect", "timeout", "status", "protocol", "redirect", "internal"), 0
        ),
    }
    with patch.object(loop.hook, "snapshot", side_effect=AssertionError):
        assert metrics(loop.health) == expected
    lines = scrape(loop.health)
    types = [line for line in lines if line.startswith("# TYPE " + PREFIX)]
    assert len(types) == 8
    for field in expected:
        kind = "counter" if field.endswith("_total") else "gauge"
        assert f"# TYPE {PREFIX}{field} {kind}" in types


def test_a1_a2_a29a_a35_disabled_hooks_have_only_enabled(owner, views):
    for options in ({}, {"notify": {"enabled": False, "url": A}}):
        health = HealthState()
        classifier, _ = test_subscriber._plugin(views, **options)
        sub = Subscriber(classifier, owner.store, health=health)
        sub.start()
        try:
            assert sub._notifier is None
            assert metrics(health) == {"enabled": 0}
        finally:
            sub.stop()
    assert not metrics(HealthState())
    loop = Loop(owner, views)
    try:
        loop.change()
        loop.reply = "status"
        loop.step()
        assert metrics(loop.health)["failures_total"]["status"] == 1
        loop.sub.reconfigure(classifier)
        assert metrics(loop.health) == {"enabled": 0}
        loop.sub.reconfigure(replace(classifier, imports=()))
        assert not metrics(loop.health)
    finally:
        loop.notifier.stop()


def test_a16_a17_a30a_a30c_retries_visible_between_checks(loop, owner):
    loop.sub.poll_interval_s = 3600
    loop.change()
    passes = _status(loop.sub).passes_total
    loop.reply = "connect"
    for attempt in range(1, 4):
        loop.step(10)
        values = metrics(loop.health)
        assert values["attempts_total"] == attempt
        assert values["failures_total"]["connect"] == attempt
        assert values["consecutive_failures"] == attempt
        assert values["pending"] == 1
    loop.reply = None
    loop.step(10)
    values = metrics(loop.health)
    assert values["attempts_total"] == 4
    assert values["failures_total"]["connect"] == 3
    assert values["consecutive_failures"] == 0
    assert values["pending"] == 0
    assert loop.hook.snapshot().retries == 3
    assert loop.hook.snapshot().notified == _applied(owner)
    assert _status(loop.sub).passes_total == passes


def test_a30d_log_uses_the_revision_sent(loop, owner, caplog):
    caplog.set_level(logging.INFO, logger="state_mirror.notifier")
    loop.change()
    first = _applied(owner)
    loop.reply = lambda: loop.change(b"newer")
    loop.step()
    second = _applied(owner)
    assert first != second
    assert loop.hook.snapshot().notified == first
    assert f"acknowledged epoch {first[0]} revision {first[1]}" in caplog.text
    assert metrics(loop.health)["pending"] == 1
    loop.reply = None
    loop.step()
    assert loop.hook.snapshot().notified == second
    assert f"acknowledged epoch {second[0]} revision {second[1]}" in caplog.text


def test_a30f_a46j_pending_age(loop, views):
    field = "pending_since_timestamp_seconds"
    assert metrics(loop.health)[field] == 0
    hook = loop.hook
    hook.begin()
    assert metrics(loop.health)["pending"] == 1
    assert metrics(loop.health)[field] == 0
    hook.finish(ImportResult(NAME, 1, 10, updated=("a",)))
    since = metrics(loop.health)[field]
    assert since > 0
    loop.change()
    assert metrics(loop.health)[field] == since
    data = json.loads(record(views).read_text())
    data["pending_since"] = since - 1200
    record(views).write_text(json.dumps(data))
    for _ in range(3):
        loop.restart()
        assert metrics(loop.health)[field] == since - 1200
        assert metrics(loop.health)["held"] == 1
    loop.sub.run_once()
    loop.step()
    assert metrics(loop.health)[field] == 0


def test_a6_a11d_a11e_a11f_a36_a46h_hold_and_release(loop):
    loop.change()
    loop.reply = "status"
    loop.step()
    loop.hook.begin()
    loop.hook.finish(ImportResult(NAME, 1, 11, created=("a",), complete=False))
    for _ in range(10):
        loop.hook.finish(ImportResult(NAME, 1, 12, complete=False))
        loop.step(180)
        values = metrics(loop.health)
        assert values["held"] == 1
        assert values["pending"] == 1
        assert values["attempts_total"] == 1
    loop.hook.finish(ImportResult(NAME, 1, 13))
    assert metrics(loop.health)["held"] == 0
    loop.reply = None
    loop.step()
    assert metrics(loop.health)["pending"] == 0


def test_a28i_a46d_record_failure_counts(owner, views):
    with patch.object(notify_record, "write_marker", side_effect=PermissionError):
        loop = Loop(owner, views)
    try:
        assert metrics(loop.health)["record_failures_total"] == 1
        with patch.object(notify_record.Record, "save", side_effect=PermissionError):
            loop.change()
        loop.step()
        assert metrics(loop.health)["record_failures_total"] == 2
        assert metrics(loop.health)["pending"] == 0
    finally:
        loop.sub.stop()


def test_a55_stale_failure_counts_without_backoff(loop, views):
    loop.change()

    def redirect():
        loop.sub.reconfigure(config(views, B))
        return "status"

    loop.reply = redirect
    loop.step()
    values = metrics(loop.health)
    assert values["failures_total"]["status"] == 1
    assert values["consecutive_failures"] == 0
    loop.reply = None
    loop.step(0)
    assert metrics(loop.health)["attempts_total"] == 2
    assert loop.calls[-1][0] == B


def test_a48_concurrent_scrapes_delivery_and_reload(loop, views):
    barrier = threading.Barrier(2, timeout=10)
    configs = (config(views, A), config(views, B))

    def update():
        for i in range(100):
            barrier.wait()
            loop.sub.reconfigure(configs[i % 2])
            loop.hook.begin()
            loop.hook.finish(ImportResult(NAME, 1, i, created=("a",)))
            loop.reply = "status" if i % 2 else None
            loop.step(10)
            barrier.wait()

    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(update)
        for _ in range(100):
            barrier.wait()
            for _ in range(20):
                values = metrics(loop.health)
                assert values["attempts_total"] >= sum(values["failures_total"].values())
            barrier.wait()
        future.result()
    assert metrics(loop.health)["attempts_total"] == 100


def test_a30_example_loads():
    example = Path(__file__).resolve().parents[1] / "examples/classifier-v2-notify.yaml"
    classifier = Classifier.from_dict(yaml.safe_load(example.read_text()), view_roots=["/views"])
    assert classifier.imports[0].notify.enabled


@pytest.mark.parametrize("reason", ["status", "timeout", "connect"])
def test_a16_a18_a19_a20_failure_reason_and_view(loop, views, owner, reason):
    loop.change()
    loop.reply = reason
    loop.step()
    values = metrics(loop.health)
    assert values["failures_total"][reason] == 1
    assert values["pending"] == 1
    assert values["attempts_total"] == 1
    assert _status(loop.sub).applied == _applied(owner)
    assert (views / "conf/a.conf").read_bytes() == b"changed"
    assert handle_request("/ready", loop.health)[0] == 200
