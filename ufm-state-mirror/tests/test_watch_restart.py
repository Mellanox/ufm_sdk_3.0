"""A watchdog observer that stops while the sidecar runs is started again.

An observer stops as a whole when a watched directory is removed. Before this
was handled the sidecar kept running without any watcher: changes were found
only by the periodic scan, and deletions were never published.
"""

import sys
import time

import pytest

from state_mirror import mirror as mirror_mod
from state_mirror.classifier import Classifier
from state_mirror.health import HealthState, render_metrics
from state_mirror.mirror import WATCH_RESTART_MAX_S, WATCH_RESTART_MIN_S, Mirror
from state_mirror.store import RedisStore
from state_mirror.watcher import ObserverSetup


class _Observer:
    def __init__(self):
        self.alive = False
        self.stopped = False

    def start(self):
        self.alive = True

    def stop(self):
        self.alive = False
        self.stopped = True

    def join(self, timeout=None):
        pass

    def is_alive(self):
        return self.alive


class _Builder:
    """Stands in for ``build_observer``: counts calls, can be told to fail."""

    def __init__(self):
        self.built = []
        self.fail = False

    def __call__(self, _resolver, _handler):
        if self.fail:
            self.built.append(None)
            return ObserverSetup(
                observer=_Observer(), required=1, scheduled=0, failures=(OSError("no inotify"),)
            )
        observer = _Observer()
        self.built.append(observer)
        return ObserverSetup(observer=observer, required=1, scheduled=1)


def _classifier(root):
    return Classifier.from_dict(
        {
            "entries": [
                {
                    "path": str(root),
                    "handler": "directory",
                    "redis_key_prefix": "ufm:cfg:sites:",
                    "recursive": True,
                }
            ]
        }
    )


@pytest.fixture
def running(fake_redis, tmp_path, monkeypatch):
    """A started mirror with a stand-in observer: (mirror, state, builder)."""
    builder = _Builder()
    monkeypatch.setattr(mirror_mod, "build_observer", builder)
    state = HealthState()
    root = tmp_path / "sites"
    root.mkdir()
    mirror = Mirror(_classifier(root), RedisStore(fake_redis), "1.0", "test", state=state)
    assert mirror.startup_once() is True
    assert len(builder.built) == 1
    return mirror, state, builder


class TestCheckWatching:
    def test_running_observer_is_left_alone(self, running):
        mirror, state, builder = running
        first = mirror._observer
        assert mirror.check_watching(now=10.0) is False
        assert mirror._observer is first
        assert len(builder.built) == 1
        assert state.watchdog_restarts_total == 0

    def test_stopped_observer_is_started_again_at_once(self, running):
        mirror, state, builder = running
        first = mirror._observer
        first.alive = False

        assert mirror.check_watching(now=10.0) is True

        assert first.stopped
        assert mirror._observer is builder.built[1]
        assert mirror._observer.is_alive()
        assert state.watchdog_active is True
        assert state.watchdog_restarts_total == 1
        assert "state_mirror_watchdog_restarts_total 1" in render_metrics(state)
        # And it is one restart, not one per call.
        assert mirror.check_watching(now=10.5) is False
        assert len(builder.built) == 2

    def test_observer_with_a_dead_watch_counts_as_stopped(self, running):
        mirror, state, builder = running

        class _DeadEmitter:
            def is_alive(self):
                return False

        mirror._observer.emitters = (_DeadEmitter(),)
        assert mirror.check_watching(now=10.0) is True
        assert state.watchdog_restarts_total == 1

    def test_failed_restart_is_reported_and_tried_again_after_a_pause(self, running, caplog):
        mirror, state, builder = running
        mirror._observer.alive = False
        builder.fail = True

        assert mirror.check_watching(now=100.0) is False
        assert state.watchdog_active is False
        assert state.watchdog_restarts_total == 0
        assert len(builder.built) == 2
        assert "could not be started again" in caplog.text

        # Not before the pause is over.
        assert mirror.check_watching(now=100.0 + WATCH_RESTART_MIN_S - 0.1) is False
        assert len(builder.built) == 2
        # Then again, and the pause doubles.
        assert mirror.check_watching(now=100.0 + WATCH_RESTART_MIN_S) is False
        assert len(builder.built) == 3
        assert mirror.check_watching(now=100.0 + 2 * WATCH_RESTART_MIN_S) is False
        assert len(builder.built) == 3
        assert mirror.check_watching(now=100.0 + 3 * WATCH_RESTART_MIN_S) is False
        assert len(builder.built) == 4

        builder.fail = False
        assert mirror.check_watching(now=10_000.0) is True
        assert state.watchdog_active is True
        assert state.watchdog_restarts_total == 1

    def test_pause_between_attempts_has_a_limit(self, running):
        mirror, _state, builder = running
        mirror._observer.alive = False
        builder.fail = True
        now = 0.0
        pauses = []
        for _ in range(12):
            assert mirror.check_watching(now=now) is False
            pauses.append(mirror._watch_restart_at - now)
            now = mirror._watch_restart_at
        assert pauses[0] == WATCH_RESTART_MIN_S
        assert max(pauses) == WATCH_RESTART_MAX_S
        assert pauses[-1] == WATCH_RESTART_MAX_S

    def test_pause_starts_short_again_after_a_successful_restart(self, running):
        mirror, _state, builder = running
        mirror._observer.alive = False
        builder.fail = True
        for now in (0.0, 1.0, 3.0, 7.0):
            mirror.check_watching(now=now)
        builder.fail = False
        assert mirror.check_watching(now=1000.0) is True
        mirror._observer.alive = False
        builder.fail = True
        assert mirror.check_watching(now=2000.0) is False
        assert mirror._watch_restart_at == 2000.0 + WATCH_RESTART_MIN_S

    def test_sidecar_that_never_had_an_observer_does_not_try(
        self, fake_redis, tmp_path, monkeypatch
    ):
        builder = _Builder()
        monkeypatch.setattr(mirror_mod, "build_observer", builder)
        mirror = Mirror(_classifier(tmp_path / "sites"), RedisStore(fake_redis), "1.0", "test")
        assert mirror.check_watching(now=5.0) is False
        assert builder.built == []

    def test_reload_during_the_pause_ends_it(self, running):
        mirror, state, builder = running
        mirror._observer.alive = False
        builder.fail = True
        assert mirror.check_watching(now=0.0) is False
        builder.fail = False
        # A reload arms its own observer.
        mirror._observer = mirror._arm(mirror._resolver, mirror._event_handler)
        assert mirror.check_watching(now=0.5) is False
        assert mirror._watch_restart_at is None


class _Stop(BaseException):
    pass


class TestLoop:
    def test_loop_restarts_the_observer_and_scans(self, running, monkeypatch):
        mirror, state, builder = running
        scans = []
        monkeypatch.setattr(mirror, "startup_once", lambda: True)
        monkeypatch.setattr(mirror, "full_scan", lambda: scans.append(len(builder.built)))
        monkeypatch.setattr(mirror, "apply_claims", lambda: True)
        waits = []

        def wait(timeout=None):
            waits.append(timeout)
            if len(waits) == 1:
                mirror._observer.alive = False
            if len(waits) == 4:
                raise _Stop

        monkeypatch.setattr(mirror._wakeup, "wait", wait)
        with pytest.raises(_Stop):
            mirror.run_forever(scan_interval_s=3600.0, poll_interval_s=0.0)

        # One scan, run when the second observer was already there.
        assert scans == [2]
        assert state.watchdog_restarts_total == 1
        assert state.watchdog_active is True


@pytest.mark.skipif(sys.platform != "linux", reason="needs inotify")
class TestRealWatcher:
    def test_removed_and_recreated_directory_is_watched_again(self, fake_redis, tmp_path):
        """What happened in the lab: ``rm -rf`` of a watched directory, then ``mkdir``."""
        root = tmp_path / "sites"
        root.mkdir()
        (root / "a.conf").write_text("one")
        state = HealthState()
        mirror = Mirror(_classifier(root), RedisStore(fake_redis), "1.0", "test", state=state)
        assert mirror.startup_once() is True
        assert fake_redis.get("ufm:cfg:sites:a.conf") is not None
        try:
            (root / "a.conf").unlink()
            root.rmdir()
            root.mkdir()

            deadline = time.monotonic() + 10
            restarted = False
            while time.monotonic() < deadline and not restarted:
                restarted = mirror.check_watching()
                time.sleep(0.05)
            assert restarted, "the observer did not stop, or was not started again"
            assert state.watchdog_active is True
            mirror.full_scan()

            # A new file and its deletion are both seen by the new observer.
            (root / "b.conf").write_text("two")
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline and fake_redis.get("ufm:cfg:sites:b.conf") is None:
                mirror.drain_once(now=time.monotonic(), rate_limited=False)
                time.sleep(0.05)
            assert fake_redis.get("ufm:cfg:sites:b.conf") is not None
            (root / "b.conf").unlink()
            deadline = time.monotonic() + 10
            while (
                time.monotonic() < deadline and fake_redis.get("ufm:cfg:sites:b.conf") is not None
            ):
                mirror.drain_once(now=time.monotonic(), rate_limited=False)
                time.sleep(0.05)
            assert fake_redis.get("ufm:cfg:sites:b.conf") is None
        finally:
            mirror._cleanup_observer(mirror._observer)
