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

"""The loop that keeps a view up to date: poll, full check and checkpoint.

A real publisher (UFM) writes the export, as in ``test_subscriber``. The loop is
driven by ``run_once`` with a time the test sets; two tests run the real thread.
Every test that takes ``any_store`` runs on both backends.
"""

import dataclasses
import errno
import json
import logging
import os
import stat
import sys
import threading
import time

import pytest
import test_subscriber
from test_subscriber import (
    MANIFEST_KEY,
    PREFIX,
    UFM,
    Owner,
    _plugin,
    _RefusingStore,
    _rewrite_body,
    _rewrite_manifest,
    _snapshot,
)

from state_mirror import health, subscriber, subscriber_loop, wire
from state_mirror.classifier import Classifier
from state_mirror.events import EventsStatus
from state_mirror.health import HealthState, handle_request, render_metrics
from state_mirror.mirror import Mirror
from state_mirror.publisher import read_manifest
from state_mirror.store import RedisStore
from state_mirror.subscriber_loop import Subscriber, checkpoint_path, subscriber_from_env

# The publishing UFM pod and the view volume, as in test_subscriber.
owner = test_subscriber.owner
views = test_subscriber.views

POLL = 2.0
FULL = 60.0


def _subscriber(store, views, **fields):
    classifier, _imported = _plugin(views, **fields)
    return Subscriber(
        classifier,
        store,
        poll_interval_s=POLL,
        reconcile_interval_s=FULL,
        sleep=lambda _seconds: None,
    )


def _status(sub):
    return sub.status()["ufm-conf"]


def _applied(owner):
    manifest = read_manifest(owner.store, UFM, "conf")
    return manifest.epoch, manifest.revision


def _loop_records(caplog):
    """What the loop logged; other modules log during a publish as well."""
    return [record for record in caplog.records if record.name == "state_mirror.subscriber_loop"]


def _checkpoint(views):
    with open(checkpoint_path(str(views), "ufm-conf")) as handle:
        return json.load(handle)


class _CountingStore:
    """Passes everything to a store and records the keys that were read."""

    def __init__(self, store):
        self._store = store
        self.read = []

    def __getattr__(self, name):
        return getattr(self._store, name)

    def get(self, key):
        self.read.append(key)
        return self._store.get(key)


class _DownStore:
    """A store whose reads fail while ``down`` is set."""

    def __init__(self, store):
        self._store = store
        self.down = False
        self.reason = "connection"

    def __getattr__(self, name):
        return getattr(self._store, name)

    def get(self, key):
        if self.down:
            raise wire.WireError(f"{key}: read failed", reason=self.reason)
        return self._store.get(key)


class _BlockingStore:
    """A store whose reads of a body wait until the test lets them go."""

    def __init__(self, store):
        self._store = store
        self.waiting = threading.Event()
        self.release = threading.Event()

    def __getattr__(self, name):
        return getattr(self._store, name)

    def get(self, key):
        if key.startswith(PREFIX) and not self.release.is_set():
            self.waiting.set()
            assert self.release.wait(10), "the test did not let the read go"
        return self._store.get(key)


def _without_imports(views, **fields):
    classifier, _imported = _plugin(views, **fields)
    return dataclasses.replace(classifier, imports=())


class TestRetiredImport:
    """A reload that removes or changes an import ends what its pass was going to do."""

    def _run_in_thread(self, sub):
        thread = threading.Thread(target=sub.run_once, kwargs={"now": 0.0})
        thread.start()
        return thread

    def test_removed_while_its_check_waits_for_the_backend_nothing_is_changed(self, owner, views):
        store = _BlockingStore(owner.store)
        sub = _subscriber(store, views)
        thread = self._run_in_thread(sub)
        assert store.waiting.wait(5)

        started = time.monotonic()
        sub.reconfigure(_without_imports(views))
        # The backend is not waited for.
        assert time.monotonic() - started < 2.0
        assert thread.is_alive()

        store.release.set()
        thread.join(5)

        assert not thread.is_alive()
        assert _snapshot(views / "conf") == {}
        assert sub.status() == {}

    def test_changed_while_its_check_waits_for_the_backend_nothing_is_changed(self, owner, views):
        store = _BlockingStore(owner.store)
        sub = _subscriber(store, views)
        thread = self._run_in_thread(sub)
        assert store.waiting.wait(5)

        changed, _imported = _plugin(views, destination=str(views / "other"))
        sub.reconfigure(changed)
        store.release.set()
        thread.join(5)

        # The pass of the old import did not write into the old destination.
        assert _snapshot(views / "conf") == {}

    def test_reload_waits_for_a_pass_that_is_changing_the_view(self, owner, views, monkeypatch):
        sub = _subscriber(owner.store, views)
        placing = threading.Event()
        go = threading.Event()
        real_place = subscriber._place

        def place(*args, **kwargs):
            placing.set()
            assert go.wait(10), "the test did not let the pass go on"
            return real_place(*args, **kwargs)

        monkeypatch.setattr(subscriber, "_place", place)
        thread = self._run_in_thread(sub)
        assert placing.wait(5)

        reloaded = threading.Event()

        def reload():
            sub.reconfigure(_without_imports(views))
            reloaded.set()

        reloader = threading.Thread(target=reload)
        reloader.start()
        assert not reloaded.wait(0.3)  # the pass is changing the view: wait for it

        go.set()
        thread.join(5)
        reloader.join(5)

        # The pass that was changing the view ended before the reload returned.
        assert reloaded.is_set()
        assert _snapshot(views / "conf") == _snapshot(owner.root)


class TestPolling:
    def test_first_check_fills_the_view(self, owner, views):
        sub = _subscriber(owner.store, views)

        sub.run_once(now=0.0)

        assert _snapshot(views / "conf") == _snapshot(owner.root)
        status = _status(sub)
        assert (status.applied, status.failure, status.passes_total) == (_applied(owner), None, 1)

    def test_change_at_the_owner_is_in_the_view_at_the_next_poll(self, owner, views):
        sub = _subscriber(owner.store, views)
        sub.run_once(now=0.0)
        (owner.root / "a.conf").write_bytes(b"two")
        (owner.root / "tree" / "new").write_bytes(b"new")
        owner.delete("tree/x")

        sub.run_once(now=POLL)

        assert _snapshot(views / "conf") == _snapshot(owner.root)
        assert _status(sub).applied == _applied(owner)

    def test_unchanged_manifest_reads_nothing_but_the_manifest(self, owner, views):
        store = _CountingStore(owner.store)
        sub = _subscriber(store, views)
        sub.run_once(now=0.0)
        store.read.clear()

        sub.run_once(now=POLL)

        assert store.read == [MANIFEST_KEY]
        status = _status(sub)
        assert (status.passes_total, status.unchanged_checks_total) == (1, 1)

    def test_change_seen_twice_is_applied_once(self, owner, views):
        """Once by an event (a wake-up) and once by the poll."""
        sub = _subscriber(owner.store, views)
        sub.run_once(now=0.0)
        (owner.root / "a.conf").write_bytes(b"two")
        owner.publish()

        sub.wake("ufm-conf")
        sub.run_once(now=0.1)
        inode = os.stat(views / "conf" / "a.conf").st_ino
        sub.run_once(now=POLL)

        status = _status(sub)
        assert (status.passes_total, status.unchanged_checks_total) == (2, 1)
        assert os.stat(views / "conf" / "a.conf").st_ino == inode

    def test_thread_brings_a_change_into_the_view_within_the_poll_interval(self, owner, views):
        classifier, _imported = _plugin(views)
        sub = Subscriber(classifier, owner.store, poll_interval_s=0.05, reconcile_interval_s=30.0)
        sub.start()
        try:
            _wait(lambda: _snapshot(views / "conf") == _snapshot(owner.root))
            (owner.root / "a.conf").write_bytes(b"two")
            owner.publish()
            _wait(lambda: (views / "conf" / "a.conf").read_bytes() == b"two")
        finally:
            sub.stop()

    def test_wake_runs_a_check_without_waiting_for_the_poll(self, owner, views):
        classifier, _imported = _plugin(views)
        sub = Subscriber(
            classifier, owner.store, poll_interval_s=3600.0, reconcile_interval_s=7200.0
        )
        sub.start()
        try:
            _wait(lambda: _status(sub).passes_total == 1)
            (owner.root / "a.conf").write_bytes(b"two")
            owner.publish()
            sub.wake("ufm-conf")
            _wait(lambda: (views / "conf" / "a.conf").read_bytes() == b"two")
        finally:
            sub.stop()


def _wait(condition, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if condition():
                return
        except OSError:
            pass
        time.sleep(0.01)
    raise AssertionError("the condition did not become true in time")


class TestFullCheck:
    def test_file_changed_by_hand_is_repaired_by_the_full_check_only(self, owner, views):
        sub = _subscriber(owner.store, views)
        sub.run_once(now=0.0)
        (views / "conf" / "a.conf").write_bytes(b"edited")
        (views / "conf" / "tree" / "x").unlink()
        (views / "conf" / "stray").write_bytes(b"stray")

        sub.run_once(now=FULL - POLL)
        assert (views / "conf" / "a.conf").read_bytes() == b"edited"

        sub.run_once(now=FULL)
        assert _snapshot(views / "conf") == _snapshot(owner.root)

    def test_full_check_of_a_correct_view_rewrites_nothing(self, owner, views):
        sub = _subscriber(owner.store, views)
        sub.run_once(now=0.0)
        before = {p: os.stat(views / "conf" / p).st_ino for p in _snapshot(views / "conf")}

        sub.run_once(now=FULL)

        after = {p: os.stat(views / "conf" / p).st_ino for p in _snapshot(views / "conf")}
        assert after == before
        assert _status(sub).passes_total == 2

    def test_wake_for_a_full_check_repairs_a_view_whose_manifest_did_not_change(self, owner, views):
        sub = _subscriber(owner.store, views)
        sub.run_once(now=0.0)
        (views / "conf" / "tree" / "x").unlink()

        sub.wake("ufm-conf")
        sub.run_once(now=POLL)
        assert not (views / "conf" / "tree" / "x").exists()

        sub.wake("ufm-conf", full=True)
        sub.run_once(now=2 * POLL)
        assert _snapshot(views / "conf") == _snapshot(owner.root)
        # Asked for once: the next check is a poll again.
        (views / "conf" / "tree" / "x").unlink()
        sub.run_once(now=3 * POLL)
        assert not (views / "conf" / "tree" / "x").exists()

    def test_wake_for_a_full_check_of_every_import(self, owner, views):
        sub = _subscriber(owner.store, views)
        sub.run_once(now=0.0)
        (views / "conf" / "a.conf").write_bytes(b"edited")

        sub.wake(full=True)
        sub.run_once(now=POLL)

        assert (views / "conf" / "a.conf").read_bytes() == b"one"

    def test_full_check_that_failed_is_repeated_at_the_next_poll(self, owner, views):
        """A poll that finds the manifest unchanged does not stand in for it."""
        _subscriber(owner.store, views).run_once(now=0.0)
        # The sidecar restarts; the view and its checkpoint are still there.
        sub = _subscriber(owner.store, views)
        (views / "conf" / "tree" / "x").unlink()
        body = owner.store.get(PREFIX + "tree/x")
        owner.store.delete(PREFIX + "tree/x")

        sub.run_once(now=0.0)
        assert _status(sub).failure == subscriber.REASON_BODY_MISSING
        sub.run_once(now=POLL)
        assert _status(sub).failure == subscriber.REASON_BODY_MISSING
        assert _status(sub).last_success_at is None

        owner.store.put(PREFIX + "tree/x", *body)
        sub.run_once(now=2 * POLL)
        assert _status(sub).failure is None
        assert _snapshot(views / "conf") == _snapshot(owner.root)

    def test_full_check_that_was_asked_for_and_failed_is_repeated_as_well(self, owner, views):
        """Asked for between two scheduled ones, as after a reconnect of the events."""
        sub = _subscriber(owner.store, views)
        sub.run_once(now=0.0)
        (views / "conf" / "tree" / "x").unlink()
        body = owner.store.get(PREFIX + "tree/x")
        owner.store.delete(PREFIX + "tree/x")

        sub.wake(full=True)
        sub.run_once(now=POLL)
        assert _status(sub).failure == subscriber.REASON_BODY_MISSING
        success = _status(sub).last_success_at

        for tick in range(2, 6):  # long before the next scheduled full check
            sub.run_once(now=tick * POLL)
            assert _status(sub).failure == subscriber.REASON_BODY_MISSING
        assert _status(sub).last_success_at == success
        assert not (views / "conf" / "tree" / "x").exists()

        owner.store.put(PREFIX + "tree/x", *body)
        sub.run_once(now=6 * POLL)
        assert _status(sub).failure is None
        assert _snapshot(views / "conf") == _snapshot(owner.root)
        # Paid: the next check is a poll again.
        (views / "conf" / "tree" / "x").unlink()
        sub.run_once(now=7 * POLL)
        assert not (views / "conf" / "tree" / "x").exists()

    def test_wake_by_the_key_of_a_manifest(self, owner, views):
        sub = _subscriber(owner.store, views)

        assert sub.manifest_keys() == {MANIFEST_KEY}
        assert sub.wake_manifest(MANIFEST_KEY) is True
        assert sub.wake_manifest(MANIFEST_KEY + "-other") is False

    def test_next_full_check_is_one_interval_after_the_last(self, owner, views):
        sub = _subscriber(owner.store, views)
        sub.run_once(now=0.0)
        sub.run_once(now=FULL)
        (views / "conf" / "a.conf").write_bytes(b"edited")

        sub.run_once(now=2 * FULL - POLL)
        assert (views / "conf" / "a.conf").read_bytes() == b"edited"
        sub.run_once(now=2 * FULL)
        assert (views / "conf" / "a.conf").read_bytes() == b"one"


def _stats(root):
    """Inode and the times of the last write and of the last change of anything, per path."""
    out = {}
    for base, dirs, names in os.walk(root):
        for name in [".", *dirs, *names]:
            info = os.lstat(os.path.join(base, name))
            path = os.path.relpath(os.path.join(base, name), root)
            out[path] = (info.st_ino, info.st_mtime_ns, info.st_ctime_ns)
    return out


class TestNoOp:
    """A file that already is what the manifest lists is not touched."""

    def test_full_check_of_a_correct_view_touches_no_file_and_no_directory(self, owner, views):
        sub = _subscriber(owner.store, views)
        sub.run_once(now=0.0)
        before = _stats(views / "conf")
        checkpoint = os.stat(checkpoint_path(str(views), "ufm-conf"))
        time.sleep(0.02)  # a write after this has another time

        sub.run_once(now=FULL)
        sub.run_once(now=2 * FULL)

        assert _status(sub).passes_total == 3
        assert _stats(views / "conf") == before
        after = os.stat(checkpoint_path(str(views), "ufm-conf"))
        assert (after.st_ino, after.st_mtime_ns) == (checkpoint.st_ino, checkpoint.st_mtime_ns)

    def test_change_of_one_file_touches_that_file_only(self, owner, views):
        sub = _subscriber(owner.store, views)
        sub.run_once(now=0.0)
        before = _stats(views / "conf")
        time.sleep(0.02)

        (owner.root / "tree" / "x").write_bytes(b"changed")
        owner.publish()
        sub.run_once(now=POLL)

        after = _stats(views / "conf")
        changed = sorted(path for path in after if after[path] != before[path])
        # The file, and its directory: the new file was renamed into it.
        assert changed == ["tree", "tree/x"]

    def test_mode_alone_is_set_without_writing_the_file(self, owner, views):
        sub = _subscriber(owner.store, views)
        sub.run_once(now=0.0)
        before = os.stat(views / "conf" / "a.conf")
        os.chmod(views / "conf" / "a.conf", 0o600)

        sub.run_once(now=FULL)

        after = os.stat(views / "conf" / "a.conf")
        assert stat.S_IMODE(after.st_mode) == 0o640
        assert (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns)
        assert _status(sub).files_written_total == 3  # those of the first pass

    def test_files_are_counted_as_written_unchanged_or_removed(self, owner, views):
        sub = _subscriber(owner.store, views)

        sub.run_once(now=0.0)
        assert _counts(sub) == (3, 0, 0)

        sub.run_once(now=POLL)  # the manifest did not change: no pass
        assert _counts(sub) == (3, 0, 0)
        assert _status(sub).unchanged_checks_total == 1

        sub.run_once(now=FULL)  # full check of a correct view
        assert _counts(sub) == (3, 3, 0)

        (owner.root / "a.conf").write_bytes(b"two")
        owner.publish()
        sub.run_once(now=FULL + POLL)
        assert _counts(sub) == (4, 5, 0)

        owner.delete("tree/x")
        sub.run_once(now=FULL + 2 * POLL)
        assert _counts(sub) == (4, 7, 1)

    def test_failed_pass_counts_no_file(self, owner, views):
        sub = _subscriber(owner.store, views)
        sub.run_once(now=0.0)
        _rewrite_body(owner.store, "a.conf", b"other")

        (views / "conf" / "a.conf").write_bytes(b"edited")
        sub.run_once(now=FULL)

        assert _status(sub).failure == subscriber.REASON_BODY_MISMATCH
        assert _counts(sub) == (3, 0, 0)

    @pytest.mark.skipif(sys.platform != "linux", reason="needs inotify")
    def test_file_watcher_on_the_view_sees_nothing_during_a_full_check(self, owner, views):
        from watchdog.events import FileSystemEventHandler
        from watchdog.observers import Observer

        sub = _subscriber(owner.store, views)
        sub.run_once(now=0.0)
        seen = []

        class Record(FileSystemEventHandler):
            def on_any_event(self, event):
                # Reading a file is not a change of it.
                if event.event_type not in ("opened", "closed_no_write"):
                    seen.append((event.event_type, event.src_path))

        observer = Observer()
        observer.schedule(Record(), str(views / "conf"), recursive=True)
        observer.start()
        try:
            time.sleep(0.2)
            sub.run_once(now=FULL)
            sub.run_once(now=2 * FULL)
            time.sleep(0.5)
            assert seen == []

            # The watcher does see a change, so its silence above means something.
            (owner.root / "a.conf").write_bytes(b"two")
            owner.publish()
            sub.run_once(now=2 * FULL + POLL)
            _wait(lambda: any(path.endswith("a.conf") for _kind, path in seen))
        finally:
            observer.stop()
            observer.join()


def _counts(sub):
    status = _status(sub)
    return status.files_written_total, status.files_unchanged_total, status.files_removed_total


class TestRemovedCounter:
    def test_files_removed_to_make_room_for_a_replacement_are_counted(self, owner, views):
        sub = _subscriber(owner.store, views)
        sub.run_once(now=0.0)
        written, _unchanged, removed = _counts(sub)

        # The owner lists "tree/x/deep" where "tree/x" was a file: the file goes
        # to make room for the directory.
        def nest(manifest):
            manifest.files["tree/x/deep"] = manifest.files.pop("tree/x")
            manifest.files["tree/x/deep"].key = PREFIX + "tree/x"
            manifest.revision += 1

        _rewrite_manifest(owner.store, nest)
        _rewrite_body(owner.store, "tree/x", path="tree/x/deep")
        sub.run_once(now=POLL)

        assert (views / "conf" / "tree" / "x" / "deep").read_bytes() == b"xx"
        new_written, _unchanged, new_removed = _counts(sub)
        assert (new_written, new_removed) == (written + 1, removed + 1)


class TestDeletion:
    """Found at the next poll; an event brings it sooner (see test_events)."""

    def test_deletion_and_restore_are_found_by_the_poll(self, owner, views):
        sub = _subscriber(owner.store, views)
        sub.run_once(now=0.0)

        owner.delete("tree/sub/y")
        sub.run_once(now=POLL)
        assert not (views / "conf" / "tree" / "sub").exists()

        (owner.root / "tree" / "sub" / "y").write_bytes(b"back")
        owner.publish()
        sub.run_once(now=2 * POLL)
        assert (views / "conf" / "tree" / "sub" / "y").read_bytes() == b"back"

    @pytest.mark.parametrize("reason", ["forbidden", "timeout", "conn"])
    def test_backend_that_refuses_or_fails_removes_nothing(self, owner, views, reason):
        store = _DownStore(owner.store)
        store.reason = reason
        sub = _subscriber(store, views)
        sub.run_once(now=0.0)
        before = _snapshot(views / "conf")
        owner.delete("tree/x")

        store.down = True
        sub.run_once(now=POLL)
        sub.run_once(now=FULL)

        assert _status(sub).failure == subscriber.REASON_BACKEND
        assert _snapshot(views / "conf") == before

    def test_manifest_that_is_gone_removes_nothing(self, owner, views):
        sub = _subscriber(owner.store, views)
        sub.run_once(now=0.0)
        before = _snapshot(views / "conf")

        owner.store.delete(MANIFEST_KEY)
        sub.run_once(now=POLL)
        sub.run_once(now=FULL)

        assert _status(sub).failure == subscriber.REASON_NOT_PUBLISHED
        assert _snapshot(views / "conf") == before

    def test_incomplete_manifest_that_needs_a_path_replaced_is_not_applied(self, owner, views):
        sub = _subscriber(owner.store, views)
        sub.run_once(now=0.0)
        before = _snapshot(views / "conf")
        applied = _status(sub).applied

        def directory_is_listed_as_a_file(manifest):
            manifest.files["tree"] = manifest.files.pop("tree/x")
            del manifest.files["tree/sub/y"]
            manifest.revision += 1
            manifest.complete = False

        _rewrite_manifest(owner.store, directory_is_listed_as_a_file)
        sub.run_once(now=POLL)

        assert _status(sub).failure == subscriber.REASON_INCOMPLETE
        assert _status(sub).applied == applied
        assert _checkpoint(views)["revision"] == applied[1]
        assert _snapshot(views / "conf") == before


def _ready_state():
    """Health of a sidecar whose own startup is done; only imports can hold it."""
    state = HealthState()
    state.mark_watching(True)
    state.mark_initial_reconcile(True)
    return state


def _gated(store, views, state, **fields):
    classifier, _imported = _plugin(views, **fields)
    return Subscriber(
        classifier,
        store,
        poll_interval_s=POLL,
        reconcile_interval_s=FULL,
        sleep=lambda _seconds: None,
        on_status=state.set_imports,
    )


def _ready(state):
    return handle_request("/ready", state)[0]


class TestReadiness:
    """/ready waits for the first sync of every required import, and only for that."""

    def test_sidecar_without_imports_is_not_held(self):
        assert _ready(_ready_state()) == 200

    def test_required_import_holds_readiness_until_its_first_sync(self, owner, views):
        state = _ready_state()
        sub = _gated(owner.store, views, state, required=True)
        assert _ready(state) == 503
        assert handle_request("/healthz", state)[0] == 200

        sub.run_once(now=0.0)

        assert _status(sub).synced is True
        assert _ready(state) == 200

    def test_required_custom_sqlite_export_explains_wait(self, owner, views):
        state = _ready_state()
        sub = _gated(owner.store, views, state, required=True)
        _rewrite_manifest(owner.store, lambda m: setattr(m, "handlers", ("sqlite",)))
        sub.run_once(now=0.0)
        code, _, body = handle_request("/ready", state)
        assert code == 503
        assert b"required import ufm-conf" in body
        assert b"SQLite" in body
        assert _status(sub).failure == subscriber.REASON_CONFIG
        _rewrite_manifest(owner.store, lambda m: setattr(m, "handlers", ("blob",)))
        sub.run_once(now=POLL)
        assert _ready(state) == 200

    def test_required_import_that_is_not_published_is_not_ready(self, any_store, views):
        state = _ready_state()
        sub = _gated(any_store, views, state, required=True)

        sub.run_once(now=0.0)

        assert _status(sub).failure == subscriber.REASON_NOT_PUBLISHED
        assert _ready(state) == 503
        assert handle_request("/healthz", state)[0] == 200

    def test_optional_import_never_holds_readiness(self, any_store, views):
        state = _ready_state()
        sub = _gated(any_store, views, state)
        assert _ready(state) == 200

        sub.run_once(now=0.0)

        assert _status(sub).synced is False
        assert _ready(state) == 200

    def test_sidecar_that_is_not_ready_itself_is_not_made_ready_by_its_imports(self, owner, views):
        state = HealthState()
        sub = _gated(owner.store, views, state, required=True)

        sub.run_once(now=0.0)

        assert _status(sub).synced is True
        assert _ready(state) == 503

    def test_incomplete_manifest_does_not_count_as_the_first_sync(self, any_store, tmp_path, views):
        """The owner cannot publish one of its files; the others are in the view."""
        store = _RefusingStore(any_store)
        root = tmp_path / "ufm"
        (root / "tree").mkdir(parents=True)
        (root / "a.conf").write_bytes(b"one")
        (root / "tree" / "x").write_bytes(b"xx")
        (root / "tree" / "big").write_bytes(b"too large")
        store.refused = {PREFIX + "tree/big"}
        owner = Owner(root, store)
        owner.mirror.full_scan()
        state = _ready_state()
        sub = _gated(store, views, state, required=True)

        sub.run_once(now=0.0)

        assert _status(sub).failure is None
        assert _status(sub).complete is False
        assert (
            b"required import ufm-conf: incomplete at the owner"
            in handle_request("/ready", state)[2]
        )
        assert 'state_mirror_import_incomplete{import="ufm-conf"} 1' in render_metrics(state)
        assert sorted(_snapshot(views / "conf")) == ["a.conf", "tree/x"]
        assert _ready(state) == 503

        store.refused = set()
        owner.publish()
        sub.run_once(now=POLL)

        assert _status(sub).complete is True
        assert _snapshot(views / "conf") == _snapshot(owner.root)
        assert _ready(state) == 200

    def test_every_required_import_must_be_in_sync(self, owner, views):
        classifier = Classifier.from_dict(
            {
                "schemaVersion": 2,
                "deploymentId": "fabric-a",
                "owner": "plugin:warden",
                "imports": [
                    {
                        "name": "ufm-conf",
                        "from": "ufm/conf",
                        "destination": str(views / "conf"),
                        "required": True,
                    },
                    {
                        "name": "ufm-missing",
                        "from": "ufm/missing",
                        "destination": str(views / "missing"),
                        "required": True,
                    },
                ],
            },
            view_roots=[str(views)],
        )
        state = _ready_state()
        sub = Subscriber(classifier, owner.store, on_status=state.set_imports)

        sub.run_once(now=0.0)

        assert sub.status()["ufm-conf"].synced is True
        assert sub.status()["ufm-missing"].synced is False
        assert _ready(state) == 503

    def test_checkpoint_of_an_earlier_run_is_not_the_first_sync(self, owner, views):
        """After a restart the view must be compared again, and repaired if needed."""
        first = _ready_state()
        _gated(owner.store, views, first, required=True).run_once(now=0.0)
        assert _ready(first) == 200

        # The sidecar restarts. The view and the checkpoint are there, a file of
        # the view is gone and its body cannot be read.
        state = _ready_state()
        sub = _gated(owner.store, views, state, required=True)
        (views / "conf" / "tree" / "x").unlink()
        body = owner.store.get(PREFIX + "tree/x")
        owner.store.delete(PREFIX + "tree/x")

        sub.run_once(now=0.0)
        assert _status(sub).applied == _applied(owner)  # from the checkpoint
        assert _ready(state) == 503

        # Polls find the manifest unchanged. That is not a comparison of the view.
        for tick in range(1, 5):
            sub.run_once(now=tick * POLL)
        assert _status(sub).synced is False
        assert _ready(state) == 503

        owner.store.put(PREFIX + "tree/x", *body)
        sub.run_once(now=5 * POLL)

        assert _snapshot(views / "conf") == _snapshot(owner.root)
        assert _ready(state) == 200

    def test_outage_or_lag_after_the_first_sync_keeps_ready(self, owner, views):
        state = _ready_state()
        store = _DownStore(owner.store)
        sub = _gated(store, views, state, required=True)
        sub.run_once(now=0.0)
        assert _ready(state) == 200

        store.down = True
        for tick in range(1, 40):
            sub.run_once(now=tick * POLL)

        assert _status(sub).failure == subscriber.REASON_BACKEND
        assert _ready(state) == 200
        assert handle_request("/healthz", state)[0] == 200

    def test_incomplete_manifest_after_the_first_sync_keeps_ready(self, owner, views):
        state = _ready_state()
        sub = _gated(owner.store, views, state, required=True)
        sub.run_once(now=0.0)

        def incomplete(manifest):
            manifest.revision += 1
            manifest.complete = False

        _rewrite_manifest(owner.store, incomplete)
        sub.run_once(now=POLL)

        assert _status(sub).complete is False
        assert _ready(state) == 200

    def test_fenced_publisher_is_not_ready_also_after_it_was(self, owner, views):
        state = _ready_state()
        sub = _gated(owner.store, views, state, required=True)
        sub.run_once(now=0.0)
        assert _ready(state) == 200

        state.mark_publisher_fenced()

        assert _ready(state) == 503
        assert handle_request("/healthz", state)[0] == 200
        sub.run_once(now=FULL)
        assert _ready(state) == 503

    def test_required_import_added_by_a_reload_does_not_withdraw_readiness(self, owner, views):
        state = _ready_state()
        sub = _gated(owner.store, views, state)
        sub.run_once(now=0.0)
        assert _ready(state) == 200

        classifier, _imported = _plugin(views, **{"from": "ufm/missing"}, required=True)
        sub.reconfigure(classifier)
        sub.run_once(now=POLL)

        assert _status(sub).required is True
        assert _status(sub).synced is False
        assert _ready(state) == 200

    def test_required_import_added_before_the_first_sync_is_waited_for(self, owner, views):
        state = _ready_state()
        sub = _gated(owner.store, views, state, **{"from": "ufm/missing"}, required=True)
        sub.run_once(now=0.0)
        assert _ready(state) == 503

        classifier, _imported = _plugin(views, required=True)
        sub.reconfigure(classifier)
        assert _ready(state) == 503
        sub.run_once(now=POLL)

        assert _ready(state) == 200

    def test_report_taken_before_a_reload_cannot_arrive_after_it(self, owner, views):
        """The first sync is reported while a reload adds a required import, before startup ends."""
        state = HealthState()
        state.mark_watching(True)
        reloaded = threading.Event()
        reloads = []

        def on_status(statuses):
            if not reloads and any(s.synced for s in statuses):
                classifier, _imported = _plugin(views, **{"from": "ufm/missing"}, required=True)
                thread = threading.Thread(target=sub.reconfigure, args=(classifier,))
                reloads.append(thread)
                thread.start()
                # The reload reports its import while this older copy is held back.
                reloaded.wait(0.5)
            state.set_imports(statuses)
            if reloads and statuses and not statuses[0].synced:
                reloaded.set()

        classifier, _imported = _plugin(views, required=True)
        sub = Subscriber(
            classifier,
            owner.store,
            poll_interval_s=POLL,
            reconcile_interval_s=FULL,
            sleep=lambda _seconds: None,
            on_status=on_status,
        )
        sub.run_once(now=0.0)
        reloads[0].join(5)

        state.mark_initial_reconcile(True)

        assert _status(sub).synced is False
        assert _ready(state) == 503

    def test_ready_metric_follows_the_gate(self, owner, views):
        state = _ready_state()
        sub = _gated(owner.store, views, state, required=True)
        assert "state_mirror_ready 0" in render_metrics(state)

        sub.run_once(now=0.0)

        assert "state_mirror_ready 1" in render_metrics(state)


def _metric(state, name, now=None, **labels):
    """Value of one series of /metrics."""
    wanted = name
    if labels:
        ordered = sorted(labels.items(), key=lambda item: item[0] != "import")
        wanted += "{" + ",".join(f'{key}="{value}"' for key, value in ordered) + "}"
    for line in render_metrics(state, now=now).splitlines():
        if line.rsplit(" ", 1)[0] == wanted:
            return float(line.rsplit(" ", 1)[1])
    raise AssertionError(f"no series {wanted}")


class TestMetrics:
    @pytest.fixture
    def clock(self):
        return [1000.0]

    @pytest.fixture
    def state(self):
        return _ready_state()

    @pytest.fixture
    def sub(self, owner, views, state, clock):
        self.store = _DownStore(owner.store)
        classifier, _imported = _plugin(views, required=True)
        return Subscriber(
            classifier,
            self.store,
            poll_interval_s=POLL,
            reconcile_interval_s=FULL,
            sleep=lambda _seconds: None,
            clock=lambda: clock[0],
            on_status=state.set_imports,
        )

    def test_reasons_of_the_counter_are_those_of_the_loop(self):
        assert health.IMPORT_FAILURE_REASONS == subscriber_loop.FAILURE_REASONS

    def test_import_that_never_succeeded(self, owner, sub, state, clock):
        self.store.down = True
        sub.run_once(now=0.0)
        clock[0] += 30

        def value(name, **labels):
            return _metric(state, name, now=clock[0], **{"import": "ufm-conf", **labels})

        assert value("state_mirror_import_required") == 1
        assert value("state_mirror_import_synced") == 0
        assert value("state_mirror_import_complete") == 0
        assert value("state_mirror_import_failing") == 1
        assert value("state_mirror_import_applied_revision") == 0
        assert value("state_mirror_import_lag_seconds") == 30  # since it started
        assert value("state_mirror_import_last_check_timestamp_seconds") == 0
        assert value("state_mirror_import_failures_total", reason="backend") == 1
        assert value("state_mirror_import_failures_total", reason="body_missing") == 0
        assert value("state_mirror_import_full_check_failures_total") == 1
        assert _metric(state, "state_mirror_imports_ready") == 0
        assert _metric(state, "state_mirror_ready") == 0

    def test_import_in_sync(self, owner, sub, state, clock):
        sub.run_once(now=0.0)
        epoch, revision = _applied(owner)

        def value(name, **labels):
            return _metric(state, name, now=clock[0], **{"import": "ufm-conf", **labels})

        assert value("state_mirror_import_synced") == 1
        assert value("state_mirror_import_complete") == 1
        assert value("state_mirror_import_failing") == 0
        assert value("state_mirror_import_applied_epoch") == epoch
        assert value("state_mirror_import_applied_revision") == revision
        assert value("state_mirror_import_lag_seconds") == 0
        assert value("state_mirror_import_last_check_timestamp_seconds") == 1000
        assert value("state_mirror_import_last_applied_timestamp_seconds") == 1000
        assert value("state_mirror_import_last_verified_timestamp_seconds") == 1000
        assert value("state_mirror_import_passes_total") == 1
        assert value("state_mirror_import_files_total", result="written") == 3
        assert value("state_mirror_import_files_total", result="unchanged") == 0
        assert _metric(state, "state_mirror_imports_ready") == 1

    def test_three_times_of_an_export_that_does_not_change(self, owner, sub, state, clock):
        """Applied stays old, verified moves with the full check, checked with every poll."""
        sub.run_once(now=0.0)

        def times():
            return tuple(
                _metric(state, f"state_mirror_import_last_{what}_timestamp_seconds", **LABEL)
                for what in ("check", "applied", "verified")
            )

        clock[0] = 1002
        sub.run_once(now=POLL)
        assert times() == (1002, 1000, 1000)

        clock[0] = 1060
        sub.run_once(now=FULL)
        assert times() == (1060, 1000, 1060)
        assert _metric(state, "state_mirror_import_files_total", result="unchanged", **LABEL) == 3
        assert _metric(state, "state_mirror_import_unchanged_checks_total", **LABEL) == 1

        clock[0] = 1062
        (owner.root / "a.conf").write_bytes(b"two")
        owner.publish()
        sub.run_once(now=FULL + POLL)
        assert times() == (1062, 1062, 1062)

    def test_lag_grows_while_the_checks_fail_and_ends_when_one_succeeds(
        self, owner, sub, state, clock
    ):
        sub.run_once(now=0.0)
        self.store.down = True
        for tick in range(1, 31):
            clock[0] = 1000 + tick * POLL
            sub.run_once(now=tick * POLL)

        assert _metric(state, "state_mirror_import_lag_seconds", now=clock[0], **LABEL) == 60
        assert _metric(state, "state_mirror_import_failing", **LABEL) == 1
        assert _metric(state, "state_mirror_import_synced", **LABEL) == 1  # it was, and stays
        assert _metric(state, "state_mirror_ready") == 1

        self.store.down = False
        clock[0] += POLL
        sub.run_once(now=31 * POLL)
        assert _metric(state, "state_mirror_import_lag_seconds", now=clock[0], **LABEL) == 0
        assert _metric(state, "state_mirror_import_failures_total", reason="backend", **LABEL) == 30

    def test_poll_of_an_unchanged_manifest_does_not_hide_a_full_check_that_failed(
        self, owner, sub, state, clock, views
    ):
        """The view is damaged and cannot be repaired; reading the manifest still works."""
        sub.run_once(now=0.0)
        (views / "conf" / "tree" / "x").unlink()
        owner.store.delete(PREFIX + "tree/x")

        clock[0] = 1060
        sub.run_once(now=FULL)  # the full check finds the damage and cannot repair it
        for tick in range(1, 11):
            clock[0] = 1060 + tick * POLL
            sub.run_once(now=FULL + tick * POLL)

        # The last success is the poll before the full check that failed.
        assert _metric(state, "state_mirror_import_lag_seconds", now=clock[0], **LABEL) == 80
        assert _metric(state, "state_mirror_import_failing", **LABEL) == 1
        assert _metric(state, "state_mirror_import_full_check_failures_total", **LABEL) == 11
        assert (
            _metric(state, "state_mirror_import_failures_total", reason="body_missing", **LABEL)
            == 11
        )

    def test_import_that_a_reload_removed_has_no_series(self, owner, sub, state, views):
        sub.run_once(now=0.0)
        classifier, _imported = _plugin(views)
        sub.reconfigure(dataclasses.replace(classifier, imports=()))

        assert 'import="ufm-conf"' not in render_metrics(state)
        assert "# TYPE state_mirror_import_lag_seconds gauge" in render_metrics(state)

    def test_labels_are_the_import_a_reason_or_a_result_only(self, owner, sub, state, views):
        self.store.down = True
        sub.run_once(now=0.0)
        text = render_metrics(state)

        labels = set()
        for line in text.splitlines():
            if line.startswith("state_mirror_import") and "{" in line:
                inside = line[line.index("{") + 1 : line.index("}")]
                labels.update(part.split("=")[0] for part in inside.split(","))
        assert labels == {"import", "reason", "result"}
        assert str(views) not in text
        assert "read failed" not in text

    def test_loop_and_listener(self, owner, views, state):
        assert _metric(state, "state_mirror_import_loop_last_run_timestamp_seconds") == 0
        assert _metric(state, "state_mirror_import_events_enabled") == 0
        classifier, _imported = _plugin(views)
        sub = Subscriber(
            classifier, owner.store, poll_interval_s=0.01, on_run=state.import_loop_ran
        )
        sub.start()
        try:
            _wait(lambda: _metric(state, "state_mirror_import_loop_last_run_timestamp_seconds") > 0)
        finally:
            sub.stop()

        state.set_import_events(
            EventsStatus(
                enabled=True, connected=True, connects_total=2, events_total=5, failures_total=1
            )
        )
        assert _metric(state, "state_mirror_import_events_enabled") == 1
        assert _metric(state, "state_mirror_import_events_connected") == 1
        assert _metric(state, "state_mirror_import_events_connects_total") == 2
        assert _metric(state, "state_mirror_import_events_received_total") == 5
        assert _metric(state, "state_mirror_import_events_failures_total") == 1


LABEL = {"import": "ufm-conf"}


class TestIntervals:
    def test_intervals_come_from_the_environment(self, owner, views, monkeypatch):
        monkeypatch.setenv("STATE_MIRROR_IMPORT_POLL_SECONDS", "7.5")
        monkeypatch.setenv("STATE_MIRROR_IMPORT_RECONCILE_SECONDS", "300")
        classifier, _imported = _plugin(views)

        sub = subscriber_from_env(classifier, owner.store)

        assert (sub.poll_interval_s, sub.reconcile_interval_s) == (7.5, 300.0)

    def test_defaults(self, owner, views, monkeypatch):
        monkeypatch.delenv("STATE_MIRROR_IMPORT_POLL_SECONDS", raising=False)
        monkeypatch.delenv("STATE_MIRROR_IMPORT_RECONCILE_SECONDS", raising=False)
        classifier, _imported = _plugin(views)

        sub = subscriber_from_env(classifier, owner.store)

        assert (sub.poll_interval_s, sub.reconcile_interval_s) == (2.0, 60.0)

    @pytest.mark.parametrize("value", ["0", "-1"])
    def test_interval_must_be_positive(self, owner, views, monkeypatch, value):
        monkeypatch.setenv("STATE_MIRROR_IMPORT_POLL_SECONDS", value)
        classifier, _imported = _plugin(views)

        with pytest.raises(ValueError, match="must be positive"):
            subscriber_from_env(classifier, owner.store)


@pytest.mark.parametrize("handlers", [None, ("sqlite",), ("sqlite", "blob"), ("unknown",)])
def test_unsafe_export_refused_before_filters_and_cached_success(owner, views, handlers):
    sub = _subscriber(owner.store, views, include=["a.conf"])
    sub.run_once(now=0)
    before = _snapshot(views / "conf")
    _rewrite_manifest(owner.store, lambda m: setattr(m, "handlers", handlers))
    sub.run_once(now=POLL)
    assert _status(sub).failure == subscriber.REASON_CONFIG
    assert _snapshot(views / "conf") == before
    # A new process reading the same checkpoint must refuse it too.
    again = _subscriber(owner.store, views, include=["a.conf"])
    again.run_once(now=0)
    assert _status(again).failure == subscriber.REASON_CONFIG
    assert not _status(again).synced


class TestOutage:
    def test_loop_keeps_running_and_recovers_without_a_restart(self, owner, views, caplog):
        store = _DownStore(owner.store)
        sub = _subscriber(store, views)
        sub.run_once(now=0.0)
        before = _snapshot(views / "conf")
        applied = _status(sub).applied
        (owner.root / "a.conf").write_bytes(b"two")
        owner.publish()

        store.down = True
        caplog.clear()  # the first sync is logged too
        with caplog.at_level(logging.INFO, logger="state_mirror.subscriber_loop"):
            for tick in range(1, 6):
                sub.run_once(now=tick * POLL)
        status = _status(sub)
        assert (status.failure, status.consecutive_failures) == (subscriber.REASON_BACKEND, 5)
        assert status.failures_total == {subscriber.REASON_BACKEND: 5}
        assert status.applied == applied
        assert _snapshot(views / "conf") == before
        # One line for the outage, not one per poll.
        assert [r.levelno for r in _loop_records(caplog)] == [logging.WARNING]

        store.down = False
        with caplog.at_level(logging.INFO, logger="state_mirror.subscriber_loop"):
            sub.run_once(now=6 * POLL)
        status = _status(sub)
        assert (status.failure, status.consecutive_failures) == (None, 0)
        assert _snapshot(views / "conf") == _snapshot(owner.root)
        assert "recovered" in _loop_records(caplog)[-1].getMessage()

    def test_export_that_is_not_published_yet_is_picked_up_later(self, any_store, tmp_path, views):
        sub = _subscriber(any_store, views)
        sub.run_once(now=0.0)
        assert _status(sub).failure == subscriber.REASON_NOT_PUBLISHED

        root = tmp_path / "ufm"
        (root / "tree").mkdir(parents=True)
        (root / "a.conf").write_bytes(b"one")
        Owner(root, any_store).publish()
        sub.run_once(now=POLL)

        assert _status(sub).failure is None
        assert _snapshot(views / "conf") == _snapshot(root)

    def test_unexpected_error_does_not_stop_the_loop(self, owner, views, monkeypatch):
        sub = _subscriber(owner.store, views)

        def broken(*_args, **_kwargs):
            raise RuntimeError("bug")

        monkeypatch.setattr(subscriber_loop, "read_import_manifest", broken)
        sub.run_once(now=0.0)
        assert _status(sub).failure == subscriber_loop.REASON_INTERNAL

        monkeypatch.undo()
        sub.run_once(now=POLL)
        assert _status(sub).failure is None


class TestCheckpoint:
    def test_checkpoint_records_the_applied_epoch_and_revision(self, owner, views):
        sub = _subscriber(owner.store, views)
        sub.run_once(now=0.0)
        epoch, revision = _applied(owner)

        assert _checkpoint(views) == {
            "schema_version": 1,
            "deployment_id": "fabric-a",
            "owner": "ufm",
            "export": "conf",
            "destination": str(views / "conf"),
            "epoch": epoch,
            "revision": revision,
        }

        (owner.root / "a.conf").write_bytes(b"two")
        owner.publish()
        sub.run_once(now=POLL)
        assert (_checkpoint(views)["epoch"], _checkpoint(views)["revision"]) == (
            epoch,
            revision + 1,
        )

    def test_checkpoint_is_private_and_outside_the_destination(self, owner, views):
        _subscriber(owner.store, views).run_once(now=0.0)

        path = checkpoint_path(str(views), "ufm-conf")
        assert path == str(views / ".state-mirror" / "checkpoint" / "ufm-conf.json")
        assert os.stat(os.path.dirname(path)).st_mode & 0o777 == 0o700
        assert os.listdir(os.path.dirname(path)) == ["ufm-conf.json"]

    @pytest.mark.parametrize("older", [(0, -1), (-1, 5)])
    def test_manifest_older_than_the_checkpoint_is_not_applied(self, owner, views, older):
        sub = _subscriber(owner.store, views)
        (owner.root / "a.conf").write_bytes(b"two")
        owner.publish()
        sub.run_once(now=0.0)
        before = _snapshot(views / "conf")
        applied = _status(sub).applied

        def go_back(manifest):
            manifest.epoch += older[0]
            manifest.revision += older[1]
            del manifest.files["tree/x"]

        _rewrite_manifest(owner.store, go_back)
        sub.run_once(now=POLL)
        sub.run_once(now=FULL)  # not by a full check either

        status = _status(sub)
        assert status.failure == subscriber_loop.REASON_STALE_MANIFEST
        assert status.applied == applied
        assert _snapshot(views / "conf") == before
        assert (_checkpoint(views)["epoch"], _checkpoint(views)["revision"]) == applied

    def test_failed_checkpoint_write_does_not_let_an_older_manifest_in(
        self, owner, views, monkeypatch
    ):
        """The view holds revision 3; the checkpoint still says 1, and the backend goes back."""
        sub = _subscriber(owner.store, views)
        sub.run_once(now=0.0)
        (owner.root / "a.conf").write_bytes(b"two")
        owner.publish()
        (owner.root / "a.conf").write_bytes(b"three")
        owner.publish()
        applied = _applied(owner)
        real = subscriber_loop._write_checkpoint
        monkeypatch.setattr(
            subscriber_loop,
            "_write_checkpoint",
            lambda *args: (_ for _ in ()).throw(OSError(errno.ENOSPC, "no space")),
        )

        sub.run_once(now=POLL)
        assert _status(sub).failure == subscriber_loop.REASON_LOCAL
        assert (views / "conf" / "a.conf").read_bytes() == b"three"

        def go_back(manifest):
            manifest.revision -= 1
            del manifest.files["tree/x"]

        _rewrite_manifest(owner.store, go_back)
        sub.run_once(now=2 * POLL)
        sub.run_once(now=FULL)
        assert _status(sub).failure == subscriber_loop.REASON_STALE_MANIFEST
        assert (views / "conf" / "a.conf").read_bytes() == b"three"
        assert (views / "conf" / "tree" / "x").exists()

        # The disk recovers: the checkpoint that is owed is written.
        monkeypatch.setattr(subscriber_loop, "_write_checkpoint", real)
        _rewrite_manifest(owner.store, lambda manifest: setattr(manifest, "revision", applied[1]))
        sub.run_once(now=FULL + POLL)

        assert _status(sub).failure is None
        assert (_checkpoint(views)["epoch"], _checkpoint(views)["revision"]) == applied

    def test_restarted_sidecar_keeps_refusing_an_older_manifest(self, owner, views):
        """The container restarted; the view volume and its checkpoint are still there."""
        (owner.root / "a.conf").write_bytes(b"two")
        owner.publish()
        _subscriber(owner.store, views).run_once(now=0.0)
        before = _snapshot(views / "conf")

        def go_back(manifest):
            manifest.revision -= 1
            del manifest.files["tree/x"]

        _rewrite_manifest(owner.store, go_back)
        restarted = _subscriber(owner.store, views)
        restarted.run_once(now=0.0)

        assert _status(restarted).failure == subscriber_loop.REASON_STALE_MANIFEST
        assert _snapshot(views / "conf") == before

    def test_owner_that_started_again_is_followed_after_the_stale_reset_time(self, owner, views):
        """The backend was flushed: the owner publishes from epoch 1 again, for good."""
        clock = [1000.0]
        classifier, _imported = _plugin(views)
        sub = Subscriber(
            classifier,
            owner.store,
            poll_interval_s=POLL,
            reconcile_interval_s=FULL,
            stale_reset_after_s=300.0,
            monotonic=lambda: clock[0],
            sleep=lambda _seconds: None,
        )
        (owner.root / "a.conf").write_bytes(b"two")
        owner.publish()
        sub.run_once(now=0.0)
        applied = _status(sub).applied

        def started_again(manifest):
            manifest.epoch = applied[0] - 1
            manifest.revision = 1
            del manifest.files["tree/x"]

        _rewrite_manifest(owner.store, started_again)
        sub.run_once(now=POLL)
        clock[0] += 299.0
        sub.run_once(now=2 * POLL)
        assert _status(sub).failure == subscriber_loop.REASON_STALE_MANIFEST
        assert (views / "conf" / "tree" / "x").exists()

        clock[0] += 1.0
        sub.run_once(now=3 * POLL)

        status = _status(sub)
        assert status.failure is None
        assert status.applied == (applied[0] - 1, 1)
        assert not (views / "conf" / "tree" / "x").exists()
        assert (_checkpoint(views)["epoch"], _checkpoint(views)["revision"]) == (applied[0] - 1, 1)

        # Its next revisions are newer than the new checkpoint and go in at once.
        _rewrite_manifest(owner.store, lambda manifest: setattr(manifest, "revision", 2))
        sub.run_once(now=4 * POLL)
        assert _status(sub).applied == (applied[0] - 1, 2)

    def test_a_newer_manifest_restarts_the_stale_reset_time(self, owner, views):
        clock = [1000.0]
        classifier, _imported = _plugin(views)
        sub = Subscriber(
            classifier,
            owner.store,
            poll_interval_s=POLL,
            reconcile_interval_s=FULL,
            stale_reset_after_s=300.0,
            monotonic=lambda: clock[0],
            sleep=lambda _seconds: None,
        )
        (owner.root / "a.conf").write_bytes(b"two")
        owner.publish()
        sub.run_once(now=0.0)
        applied = _status(sub).applied
        _rewrite_manifest(owner.store, lambda manifest: setattr(manifest, "revision", 1))
        sub.run_once(now=POLL)
        clock[0] += 200.0
        _rewrite_manifest(owner.store, lambda manifest: setattr(manifest, "revision", applied[1]))
        sub.run_once(now=2 * POLL)
        assert _status(sub).failure is None
        _rewrite_manifest(owner.store, lambda manifest: setattr(manifest, "revision", 1))
        sub.run_once(now=3 * POLL)
        clock[0] += 200.0
        sub.run_once(now=4 * POLL)

        assert _status(sub).failure == subscriber_loop.REASON_STALE_MANIFEST
        assert _status(sub).applied == applied

    def test_new_pod_has_no_checkpoint_and_applies_what_it_finds(self, owner, views, tmp_path):
        (owner.root / "a.conf").write_bytes(b"two")
        owner.publish()
        _subscriber(owner.store, views).run_once(now=0.0)
        _rewrite_manifest(owner.store, lambda manifest: setattr(manifest, "revision", 1))
        new_views = tmp_path / "new-pod"
        new_views.mkdir()

        sub = _subscriber(owner.store, new_views)
        sub.run_once(now=0.0)

        assert _status(sub).failure is None
        assert _snapshot(new_views / "conf") == _snapshot(owner.root)

    def test_failed_pass_does_not_move_the_checkpoint(self, owner, views):
        sub = _subscriber(owner.store, views)
        sub.run_once(now=0.0)
        before = _checkpoint(views)
        (owner.root / "a.conf").write_bytes(b"two")
        owner.publish()
        owner.store.delete(PREFIX + "a.conf")

        sub.run_once(now=POLL)

        assert _status(sub).failure == subscriber.REASON_BODY_MISSING
        assert _checkpoint(views) == before

    @pytest.mark.parametrize(
        "content",
        [b"{not json", b"[]", b'{"schema_version": 2}', b'{"schema_version": 1, "epoch": "1"}'],
    )
    def test_checkpoint_that_cannot_be_read_counts_as_none(self, owner, views, content):
        _subscriber(owner.store, views).run_once(now=0.0)
        with open(checkpoint_path(str(views), "ufm-conf"), "wb") as handle:
            handle.write(content)

        sub = _subscriber(owner.store, views)
        sub.run_once(now=0.0)

        assert _status(sub).failure is None
        assert _checkpoint(views)["revision"] == _applied(owner)[1]

    def test_checkpoint_of_another_export_is_not_used(self, owner, views):
        _subscriber(owner.store, views).run_once(now=0.0)
        path = checkpoint_path(str(views), "ufm-conf")
        data = _checkpoint(views)
        data.update(export="other", epoch=99, revision=99)
        with open(path, "w") as handle:
            json.dump(data, handle)

        sub = _subscriber(owner.store, views)
        sub.run_once(now=0.0)

        assert _status(sub).failure is None
        assert _status(sub).applied == _applied(owner)

    def test_checkpoint_that_is_a_link_is_not_followed(self, owner, views, tmp_path):
        _subscriber(owner.store, views).run_once(now=0.0)
        path = checkpoint_path(str(views), "ufm-conf")
        victim = tmp_path / "victim"
        victim.write_bytes(b"keep")
        os.unlink(path)
        os.symlink(victim, path)
        (owner.root / "a.conf").write_bytes(b"two")
        owner.publish()

        sub = _subscriber(owner.store, views)
        sub.run_once(now=0.0)

        assert victim.read_bytes() == b"keep"
        assert not os.path.islink(path)
        assert _checkpoint(views)["revision"] == _applied(owner)[1]


class TestPublishInFlight:
    def _next_body(self, owner):
        """The owner wrote the next content of a.conf and not yet its manifest."""
        manifest = read_manifest(owner.store, UFM, "conf")
        _rewrite_body(owner.store, "a.conf", body=b"next", revision=manifest.revision + 1)

    def test_check_is_repeated_at_once_and_succeeds_when_the_manifest_arrives(self, owner, views):
        classifier, _imported = _plugin(views)
        pauses = []

        def manifest_arrives(seconds):
            pauses.append(seconds)
            if len(pauses) == 2:
                (owner.root / "a.conf").write_bytes(b"next")
                owner.publish()

        sub = Subscriber(classifier, owner.store, sleep=manifest_arrives)
        sub.run_once(now=0.0)
        # The view is one change behind, and the owner is already writing the next.
        (owner.root / "a.conf").write_bytes(b"two")
        owner.publish()
        self._next_body(owner)

        sub.run_once(now=POLL)

        assert pauses == [subscriber_loop.IN_FLIGHT_RETRY_PAUSE_S] * 2
        assert _status(sub).failure is None
        assert (views / "conf" / "a.conf").read_bytes() == b"next"
        assert _snapshot(views / "conf") == _snapshot(owner.root)

    def test_publication_that_does_not_end_is_reported_as_a_warning_once(
        self,
        owner,
        views,
        caplog,
    ):
        pauses = []
        classifier, _imported = _plugin(views)
        sub = Subscriber(classifier, owner.store, sleep=pauses.append)
        sub.run_once(now=0.0)
        before = _snapshot(views / "conf")
        # The view is one change behind, and the owner is already writing the next.
        (owner.root / "a.conf").write_bytes(b"two")
        owner.publish()
        self._next_body(owner)

        caplog.clear()  # the first sync is logged too
        with caplog.at_level(logging.INFO, logger="state_mirror.subscriber_loop"):
            for tick in range(1, subscriber_loop.IN_FLIGHT_WARN_AFTER + 3):
                sub.run_once(now=tick * POLL)

        status = _status(sub)
        assert status.failure == subscriber.REASON_PUBLISH_IN_FLIGHT
        assert status.consecutive_failures == subscriber_loop.IN_FLIGHT_WARN_AFTER + 2
        assert _snapshot(views / "conf") == before
        assert len(pauses) == subscriber_loop.IN_FLIGHT_RETRIES * status.consecutive_failures
        records = _loop_records(caplog)
        assert [record.levelno for record in records] == [logging.INFO, logging.WARNING]
        assert "may have stopped" in records[1].getMessage()


class TestReload:
    def _two_imports(self, views):
        classifier, _imported = _plugin(views)
        doc_import = {
            "name": "ufm-tree",
            "from": "ufm/conf",
            "destination": str(views / "tree-only"),
            "include": ["tree"],
        }
        both = Classifier.from_dict(
            {
                "schemaVersion": 2,
                "deploymentId": "fabric-a",
                "owner": "plugin:warden",
                "imports": [
                    {
                        "name": "ufm-conf",
                        "from": "ufm/conf",
                        "destination": str(views / "conf"),
                    },
                    doc_import,
                ],
            },
            view_roots=[str(views)],
        )
        return classifier, both

    def test_two_imports_sharing_a_failed_read_log_only_transitions(
        self, owner, views, caplog, monkeypatch
    ):
        _, both = self._two_imports(views)
        store = owner.store
        sub = Subscriber(both, store)
        sub.run_once(now=0)
        if isinstance(store, RedisStore):
            backend, method = store.client, "get"
        else:
            backend, method = store.api, "read_cm"
        read = getattr(backend, method)
        error = RuntimeError("connection refused")

        def fail(key):
            raise error

        monkeypatch.setattr(backend, method, fail)
        caplog.clear()
        for tick in range(1, 31):
            sub.run_once(now=tick * POLL)
        # Count all loggers, including wire and store. Both imports read
        # one manifest, so there is one backend error and two loop warnings.
        assert len([r for r in caplog.records if r.levelno >= logging.ERROR]) == 1
        assert len(_loop_records(caplog)) == 2
        assert [s.consecutive_failures for s in sub.status().values()] == [30, 30]

        error = RuntimeError("NOPERM denied")
        error.status = 403
        sub.run_once(now=31 * POLL)
        sub.run_once(now=32 * POLL)
        assert len([r for r in caplog.records if r.levelno >= logging.ERROR]) == 2

        # A different key and a different caller must still get diagnostics.
        for _ in range(2):
            with pytest.raises(wire.WireError):
                store.get("ufm:other")
        assert len([r for r in caplog.records if r.levelno >= logging.ERROR]) == 3

        monkeypatch.setattr(backend, method, read)
        sub.run_once(now=33 * POLL)
        assert all(s.failure is None for s in sub.status().values())
        monkeypatch.setattr(backend, method, fail)
        sub.run_once(now=34 * POLL)
        assert len([r for r in caplog.records if r.levelno >= logging.ERROR]) == 4

    def test_added_import_is_filled_and_the_other_keeps_its_state(self, owner, views):
        one, both = self._two_imports(views)
        sub = Subscriber(one, owner.store, sleep=lambda _s: None)
        sub.run_once(now=0.0)

        sub.reconfigure(both)
        sub.run_once(now=POLL)

        status = sub.status()
        assert status["ufm-conf"].passes_total == 1  # no new full check for it
        assert status["ufm-tree"].passes_total == 1
        assert sorted(_snapshot(views / "tree-only")) == ["tree/sub/y", "tree/x"]

    def test_removed_import_keeps_its_files_and_is_no_longer_updated(self, owner, views):
        one, both = self._two_imports(views)
        sub = Subscriber(both, owner.store, sleep=lambda _s: None)
        sub.run_once(now=0.0)
        before = _snapshot(views / "tree-only")

        sub.reconfigure(one)
        (owner.root / "tree" / "x").write_bytes(b"changed")
        owner.publish()
        sub.run_once(now=POLL)

        assert sorted(sub.status()) == ["ufm-conf"]
        assert _snapshot(views / "tree-only") == before
        assert (views / "conf" / "tree" / "x").read_bytes() == b"changed"

    def test_changed_import_starts_again_with_a_full_check(self, owner, views):
        sub = _subscriber(owner.store, views)
        sub.run_once(now=0.0)
        narrowed, _imported = _plugin(views, include=["a.conf"])

        sub.reconfigure(narrowed)
        sub.run_once(now=POLL)

        assert sorted(_snapshot(views / "conf")) == ["a.conf"]

    def test_mirror_reload_passes_the_new_classifier_on(self, owner, views):
        one, both = self._two_imports(views)
        sub = Subscriber(one, owner.store, sleep=lambda _s: None)
        mirror = Mirror(
            one,
            owner.store,
            "7.0.1",
            "state-mirror:test",
            state=HealthState(allow_poll_only=True),
            subscriber=sub,
        )

        mirror.reload(both)

        assert sorted(sub.status()) == ["ufm-conf", "ufm-tree"]


class TestSidecar:
    def test_sidecar_that_only_imports_starts_and_fills_its_view(self, owner, views):
        """As ``main`` builds it: a mirror without entries and the import loop."""
        classifier, _imported = _plugin(views)
        sub = Subscriber(classifier, owner.store, poll_interval_s=0.05, reconcile_interval_s=30.0)
        mirror = Mirror(
            classifier,
            owner.store,
            "7.0.1",
            "state-mirror:test",
            state=HealthState(allow_poll_only=True),
            subscriber=sub,
        )
        sub.start()
        try:
            assert mirror.startup_once()
            _wait(lambda: _snapshot(views / "conf") == _snapshot(owner.root))
        finally:
            sub.stop()
