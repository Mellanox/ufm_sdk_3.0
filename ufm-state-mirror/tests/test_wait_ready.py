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

"""The init container that holds a plugin until its sidecar is ready."""

import io
import urllib.error

from state_mirror import wait_ready
from state_mirror.health import HealthServer, HealthState


def test_waits_until_ready_without_a_time_limit():
    answers = iter([False] * 1000 + [True])
    sleeps = []
    clock = iter(range(0, 10_000, 2))
    wait_ready.wait(
        "http://x/ready",
        check=lambda url: next(answers),
        sleep=sleeps.append,
        monotonic=lambda: float(next(clock)),
    )
    assert len(sleeps) == 1000


def test_reads_the_ready_endpoint_of_the_sidecar():
    state = HealthState()
    server = HealthServer(state, port=0)
    server.start()
    try:
        url = f"http://127.0.0.1:{server._httpd.server_address[1]}/ready"
        assert wait_ready.ready(url) is False
        state.mark_watching(True)
        state.mark_initial_reconcile(True)
        assert wait_ready.ready(url) is True
    finally:
        server.stop()


def test_nothing_listening_is_not_ready():
    assert wait_ready.ready("http://127.0.0.1:1/ready", timeout_s=0.5) is False


def test_reads_incomplete_import_reason_from_http_503(monkeypatch):
    def unavailable(url, timeout):
        raise urllib.error.HTTPError(
            url,
            503,
            "not ready",
            {},
            io.BytesIO(b"not ready\nrequired import config: incomplete at the owner\n"),
        )

    monkeypatch.setattr(wait_ready.urllib.request, "urlopen", unavailable)
    assert "required import config: incomplete at the owner" in wait_ready.readiness_details(
        "http://x/ready"
    )


def test_timed_out_attempt_reports_owner_failure(monkeypatch):
    import pytest

    clock = iter([0, 0, 2, 3])
    sleeps = []
    monkeypatch.setattr(wait_ready, "readiness_details", lambda url: "incomplete at the owner")
    with pytest.raises(TimeoutError, match="incomplete at the owner"):
        wait_ready.wait(
            "url",
            timeout_s=3,
            check=lambda _: False,
            sleep=sleeps.append,
            monotonic=lambda: next(clock),
        )
    assert sleeps == [2, 1]
