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

"""Unit tests for the readiness/liveness/metrics server."""

import socket
import types
import urllib.error
import urllib.request

import pytest

from state_mirror import health
from state_mirror.health import HealthServer, HealthState, handle_request, render_metrics

# The servers under test are local, so a proxy from the environment must not
# carry the requests.
_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _ipv6_loopback_usable():
    if not socket.has_ipv6:
        return False
    try:
        with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as s:
            s.bind(("::1", 0))
    except OSError:
        return False
    return True


def _get(url):
    """GET returning (status, body), treating HTTP error codes as responses."""
    try:
        with _opener.open(url) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


class TestReadiness:
    def test_not_ready_until_milestones(self):
        s = HealthState()
        assert s.is_ready() is False
        s.mark_watching(watchdog_active=True)
        assert s.is_ready() is False
        s.mark_initial_reconcile(True)
        assert s.is_ready() is True

    def test_strict_mode_requires_watchers(self):
        s = HealthState()
        s.mark_initial_reconcile(True)
        s.mark_watching(False, all_required_armed=False)
        assert s.is_ready() is False

    def test_explicit_poll_only_mode_can_be_ready(self):
        s = HealthState(allow_poll_only=True)
        s.mark_watching(False, all_required_armed=False)
        s.mark_initial_reconcile(True)
        assert s.is_ready() is True

    def test_readiness_stays_latched_after_runtime_failure(self):
        s = HealthState()
        s.mark_watching(True)
        s.mark_initial_reconcile(True)
        s.mark_initial_reconcile(False)
        s.mark_watching(False, all_required_armed=False)
        assert s.is_ready() is True

    def test_ready_route(self):
        s = HealthState()
        status, _ct, body = handle_request("/ready", s)
        assert status == 503
        assert body == b"not ready\n"
        s.mark_watching(watchdog_active=True)
        s.mark_initial_reconcile(True)
        status, _ct, body = handle_request("/ready", s)
        assert status == 200
        assert body == b"ready\n"


class TestImportsGate:
    @staticmethod
    def _import(name, synced, required=True):
        return types.SimpleNamespace(name=name, required=required, synced=synced)

    def test_required_import_added_during_startup_retries_still_holds_ready(self):
        state = HealthState()
        # The first checks find nothing that waits (no import yet, or only
        # optional ones); the sidecar itself is not ready.
        state.set_imports([self._import("optional", False, required=False)])
        assert state.imports_synced_latched is False

        # A reload adds a required import while the startup is still retrying.
        state.set_imports([self._import("late", False)])
        state.mark_watching(True)
        state.mark_initial_reconcile(True)

        assert state.is_ready() is False
        state.set_imports([self._import("late", True)])
        assert state.is_ready() is True

    def test_import_gate_latches_once_the_sidecar_has_been_ready(self):
        state = HealthState()
        state.mark_watching(True)
        state.mark_initial_reconcile(True)
        state.set_imports([self._import("a", True)])
        assert state.is_ready() is True

        # Imports that wait after that do not withdraw readiness.
        state.set_imports([self._import("a", False)])
        assert state.is_ready() is True

    def test_imports_in_sync_before_the_sidecar_is_ready_latch_with_it(self):
        state = HealthState()
        state.set_imports([self._import("a", True)])
        assert state.is_ready() is False

        state.mark_watching(True)
        state.mark_initial_reconcile(True)
        assert state.is_ready() is True
        state.set_imports([self._import("a", False)])
        assert state.is_ready() is True


class TestLiveness:
    def test_alive_before_loop_starts(self):
        s = HealthState()
        assert s.is_alive() is True

    def test_alive_with_recent_tick(self):
        s = HealthState()
        s.tick(0, 0)
        assert s.is_alive() is True

    def test_dead_when_loop_stalls(self):
        s = HealthState()
        s.tick(0, 0)
        s.last_loop_tick = 1.0
        assert s.is_alive(now=1000.0, timeout=30.0) is False

    def test_healthz_route(self):
        s = HealthState()
        status, _ct, _body = handle_request("/healthz", s)
        assert status == 200

    def test_liveness_ignores_backend_down(self):
        s = HealthState()
        s.tick(0, 0)
        s.record_store_down()
        assert s.is_alive() is True


class TestMetrics:
    def test_metrics_route_content_type(self):
        s = HealthState()
        status, content_type, body = handle_request("/metrics", s)
        assert status == 200
        assert "text/plain" in content_type
        assert b"state_mirror_ready" in body

    def test_metrics_reflect_state(self):
        s = HealthState()
        s.mark_watching(watchdog_active=True)
        s.mark_initial_reconcile(True)
        s.record_write_ok()
        s.add_mirror_ops(3)
        s.inc_full_scans()
        s.inc_events()
        text = render_metrics(s)
        assert "state_mirror_ready 1" in text
        assert "state_mirror_backend_reachable 1" in text
        assert "state_mirror_watchdog_active 1" in text
        assert "state_mirror_poll_only_enabled 0" in text
        assert "state_mirror_mirror_ops_total 3" in text
        assert "state_mirror_full_scans_total 1" in text
        assert "state_mirror_events_total 1" in text
        assert text.count("# HELP") == text.count("# TYPE")

    def test_unknown_route_404(self):
        s = HealthState()
        status, _ct, body = handle_request("/nope", s)
        assert status == 404
        assert body == b"not found\n"

    def test_backend_errors_series_present_at_zero(self):
        text = render_metrics(HealthState())
        # A reason from each backend's label set is pre-seeded to 0.
        assert 'state_mirror_backend_errors_total{reason="oom"} 0' in text  # redis
        assert 'state_mirror_backend_errors_total{reason="forbidden"} 0' in text  # configmap
        assert 'state_mirror_backend_errors_total{reason="conn"} 0' in text  # shared

    def test_backend_errors_counter_increments_by_reason(self):
        s = HealthState()
        s.record_store_down("oom")
        s.record_store_down("oom")
        s.record_store_down("forbidden")
        text = render_metrics(s)
        assert 'state_mirror_backend_errors_total{reason="oom"} 2' in text
        assert 'state_mirror_backend_errors_total{reason="forbidden"} 1' in text
        assert s.backend_reachable is False

    def test_local_error_is_counted_without_marking_backend_unreachable(self):
        s = HealthState()
        s.record_read_ok()
        s.record_error("local_io", backend_unreachable=False)
        assert s.backend_errors["local_io"] == 1
        assert s.backend_reachable is True

    def test_unknown_reason_buckets_to_other(self):
        s = HealthState()
        s.record_store_down("not-a-real-reason")
        text = render_metrics(s)
        assert 'state_mirror_backend_errors_total{reason="other"} 1' in text

    def test_read_ok_does_not_advance_write_timestamp(self):
        s = HealthState()
        s.record_store_down("conn")
        s.record_read_ok()
        assert s.backend_reachable is True
        assert s.last_store_write == 0.0

    def test_write_ok_advances_timestamp(self):
        s = HealthState()
        s.record_write_ok()
        assert s.backend_reachable is True
        assert s.last_store_write > 0.0

    def test_dropped_events_counter(self):
        s = HealthState()
        assert "state_mirror_dropped_events_total 0" in render_metrics(s)
        s.inc_dropped_events(5)
        assert "state_mirror_dropped_events_total 5" in render_metrics(s)

    def test_unexpected_delete_counter(self):
        s = HealthState()
        assert "state_mirror_unexpected_delete_total 0" in render_metrics(s)
        s.inc_unexpected_deletes(2)
        assert "state_mirror_unexpected_delete_total 3" not in render_metrics(s)
        s.inc_unexpected_deletes()
        assert "state_mirror_unexpected_delete_total 3" in render_metrics(s)

    def test_snapshot_duration_gauge_labeled_by_db(self):
        s = HealthState()
        # Present (with HELP/TYPE) even before any snapshot.
        assert "state_mirror_snapshot_duration_seconds" in render_metrics(s)
        s.set_snapshot_duration("gv.db", 0.42)
        text = render_metrics(s)
        assert 'state_mirror_snapshot_duration_seconds{db="gv.db"} 0.42' in text


class TestLiveServer:
    def test_end_to_end_over_http(self):
        s = HealthState()
        server = HealthServer(s, port=0)
        assert server.start() is True
        try:
            port = server._httpd.server_address[1]
            base = f"http://127.0.0.1:{port}"
            status, body = _get(base + "/ready")
            assert status == 503
            assert body == b"not ready\n"
            s.mark_watching(watchdog_active=True)
            s.mark_initial_reconcile(True)
            status, body = _get(base + "/ready")
            assert status == 200
            assert body == b"ready\n"
            status, body = _get(base + "/metrics")
            assert b"state_mirror_ready 1" in body
        finally:
            server.stop()

    @pytest.mark.parametrize(
        "host",
        [
            "127.0.0.1",
            pytest.param(
                "[::1]",
                marks=pytest.mark.skipif(
                    not _ipv6_loopback_usable(), reason="no IPv6 loopback on this host"
                ),
            ),
        ],
    )
    def test_default_bind_serves_ipv4_and_ipv6(self, host):
        server = HealthServer(HealthState(), port=0)
        assert server.start() is True
        try:
            port = server._httpd.server_address[1]
            status, _ = _get(f"http://{host}:{port}/healthz")
            assert status == 200
        finally:
            server.stop()

    def test_falls_back_to_ipv4_without_ipv6(self, monkeypatch):
        def no_ipv6(*args, **kwargs):
            raise OSError("Address family not supported by protocol")

        monkeypatch.setattr(health, "_DualStackServer", no_ipv6)
        server = HealthServer(HealthState(), port=0)
        assert server.start() is True
        try:
            port = server._httpd.server_address[1]
            status, _ = _get(f"http://127.0.0.1:{port}/healthz")
            assert status == 200
        finally:
            server.stop()
