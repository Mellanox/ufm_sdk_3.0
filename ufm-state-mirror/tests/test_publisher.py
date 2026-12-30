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

"""Export manifests, the publisher epoch and fencing, on both backends.

Every test that takes ``any_store`` runs against the Redis store (with the fake
Redis) and against the ConfigMap store (with the fake API).
"""

import contextlib
import json
import os
import shutil
import sqlite3
from dataclasses import replace

import pytest

from state_mirror import keys, restore, wire
from state_mirror.classifier import Classifier
from state_mirror.handlers.base import MirrorResult
from state_mirror.health import HealthState, handle_request, render_metrics
from state_mirror.mirror import Mirror
from state_mirror.publisher import (
    Manifest,
    Publisher,
    PublisherError,
    PublisherRecord,
    read_manifest,
)
from state_mirror.store import KIND_LABEL, ConfigMapStore, RedisStore, configmap_name

UFM_VERSION = "7.0.1"
WRITTEN_BY = "state-mirror:test"
UFM = wire.Identity("fabric-a", "ufm")
PREFIX = "ufm:fabric-a:owner:ufm:"
MANIFEST_KEY = keys.manifest_key("fabric-a", "ufm", "conf")
RECORD_KEY = keys.publisher_key("fabric-a", "ufm")


def _classifier(root, baseline="skip"):
    return Classifier.from_dict(
        {
            "schemaVersion": 2,
            "deploymentId": "fabric-a",
            "owner": "ufm",
            "exports": [
                {
                    "name": "conf",
                    "root": str(root),
                    "sharedRoot": "/opt/ufm/files/conf",
                    "members": [
                        {"path": "a.conf", "handler": "blob", "baseline": baseline},
                        {"path": "tree", "handler": "directory", "recursive": True},
                    ],
                }
            ],
        }
    )


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class Sidecar:
    """One publisher pod: its files, health state, publisher and mirror loop."""

    def __init__(self, root, store, pod_uid="pod-1", grace=0.0, baseline="skip"):
        self.root = root
        self.store = store
        self.state = HealthState(allow_poll_only=True)
        self.clock = Clock()
        self.classifier = _classifier(root, baseline)
        self.publisher = Publisher(
            self.classifier,
            store,
            ufm_version=UFM_VERSION,
            written_by=WRITTEN_BY,
            claimant="ns/release/ufm",
            pod_uid=pod_uid,
            delete_grace_s=grace,
            on_fenced=lambda _epoch, _pod: self.state.mark_publisher_fenced(),
            on_revision=self.state.set_export_revision,
            monotonic=self.clock,
        )
        self.mirror = Mirror(
            self.classifier,
            store,
            UFM_VERSION,
            WRITTEN_BY,
            state=self.state,
            publisher=self.publisher,
        )

    def start(self):
        assert self.mirror._start_publisher()
        result = self.mirror.full_scan()
        assert result.succeeded, result.failures
        self.state.mark_initial_reconcile(True)
        return self

    def manifest(self):
        return read_manifest(self.store, UFM, "conf")

    def record(self):
        body, _meta = self.store.get(RECORD_KEY)
        return PublisherRecord.from_body(body, RECORD_KEY)

    def delete(self, relpath):
        """Remove a local file as the watcher would report it."""
        path = self.root / relpath
        path.unlink()
        entry = self.mirror._resolver.resolve(str(path))
        self.mirror._mark_delete(entry, str(path))

    def ready(self):
        return handle_request("/ready", self.state)[0]


@pytest.fixture
def tree(tmp_path):
    (tmp_path / "a.conf").write_bytes(b"one")
    os.chmod(tmp_path / "a.conf", 0o640)
    (tmp_path / "tree" / "sub").mkdir(parents=True)
    (tmp_path / "tree" / "x").write_bytes(b"xx")
    (tmp_path / "tree" / "sub" / "y").write_bytes(b"yyy")
    return tmp_path


class TestManifest:
    def test_lists_every_file_with_path_hash_size_and_mode(self, any_store, tree):
        sidecar = Sidecar(tree, any_store).start()
        manifest = sidecar.manifest()

        assert (manifest.deployment_id, manifest.owner, manifest.export) == (
            "fabric-a",
            "ufm",
            "conf",
        )
        assert manifest.epoch == 1
        assert manifest.revision == 1
        assert manifest.key_prefix == PREFIX + "conf:"
        assert manifest.state_mirror_version == WRITTEN_BY
        assert sorted(manifest.files) == ["a.conf", "tree/sub/y", "tree/x"]
        a = manifest.files["a.conf"]
        assert (a.hash, a.size, a.mode, a.revision, a.key) == (
            wire.content_hash(b"one"),
            3,
            0o640,
            1,
            None,
        )
        # The default key of every body is the manifest's key_prefix + path.
        for path in manifest.files:
            body, meta = any_store.get(manifest.key_of(path))
            assert wire.content_hash(body) == manifest.files[path].hash
            assert (meta.export, meta.path, meta.epoch, meta.revision) == ("conf", path, 1, 1)

    def test_body_is_canonical_json(self, any_store, tree):
        Sidecar(tree, any_store).start()
        body, meta = any_store.get(MANIFEST_KEY)
        assert meta.handler == "export_manifest"
        assert meta.identity == UFM
        assert body == json.dumps(json.loads(body), sort_keys=True, separators=(",", ":")).encode()
        assert Manifest.from_body(body, MANIFEST_KEY).to_body() == body

    def test_withheld_is_written_only_when_set_and_hides_the_files_from_readers(
        self, any_store, tree
    ):
        Sidecar(tree, any_store).start()
        body, _meta = any_store.get(MANIFEST_KEY)
        manifest = Manifest.from_body(body, MANIFEST_KEY)
        assert b"withheld" not in body
        assert manifest.published_files == manifest.files != {}

        manifest.withheld = True
        again = Manifest.from_body(manifest.to_body(), MANIFEST_KEY)

        assert again.withheld is True
        assert again.files == manifest.files
        assert again.published_files == {}
        # A reader that does not look at the flag must not take the empty list
        # for the whole truth and empty its view.
        manifest.complete = True
        assert Manifest.from_body(manifest.to_body(), MANIFEST_KEY).complete is False

    def test_withheld_that_is_not_a_boolean_is_refused(self, any_store, tree):
        Sidecar(tree, any_store).start()
        body, _meta = any_store.get(MANIFEST_KEY)
        broken = json.dumps({**json.loads(body), "withheld": "yes"}).encode()
        with pytest.raises(PublisherError, match="'withheld' must be true or false"):
            Manifest.from_body(broken, MANIFEST_KEY)

    def test_bodies_are_written_before_the_manifest_that_lists_them(self, any_store, tree):
        sidecar = Sidecar(tree, any_store)
        assert sidecar.mirror._start_publisher()
        seen = []
        real = any_store.put_if_unchanged

        def spy(key, expected, body, meta, **kwargs):
            if key == MANIFEST_KEY:
                for path in Manifest.from_body(body, key).files:
                    seen.append(any_store.get(PREFIX + "conf:" + path) is not None)
            return real(key, expected, body, meta, **kwargs)

        any_store.put_if_unchanged = spy
        assert sidecar.mirror.full_scan().succeeded
        assert seen == [True, True, True]

    def test_change_raises_the_revision_of_that_file_only(self, any_store, tree):
        sidecar = Sidecar(tree, any_store).start()
        (tree / "tree" / "x").write_bytes(b"changed")
        assert sidecar.mirror.full_scan().succeeded

        manifest = sidecar.manifest()
        assert manifest.revision == 2
        assert manifest.files["tree/x"].revision == 2
        assert manifest.files["tree/x"].hash == wire.content_hash(b"changed")
        assert manifest.files["a.conf"].revision == 1
        assert sidecar.state.export_revisions == {"conf": 2}

    def test_mode_change_alone_is_published_in_the_manifest_and_the_body_metadata(
        self, any_store, tree
    ):
        sidecar = Sidecar(tree, any_store).start()
        before = any_store.get(PREFIX + "conf:a.conf")[1]
        os.chmod(tree / "a.conf", 0o600)
        assert sidecar.mirror.full_scan().succeeded

        assert sidecar.manifest().files["a.conf"].mode == 0o600
        assert sidecar.manifest().revision == 2
        body, after = any_store.get(PREFIX + "conf:a.conf")
        assert (body, after.content_hash) == (b"one", before.content_hash)
        assert (before.mode, after.mode) == (0o640, 0o600)
        assert after.revision == 2

    def test_explicit_member_key_is_recorded_in_the_manifest(self, any_store, tmp_path):
        (tmp_path / "a.conf").write_bytes(b"one")
        classifier = Classifier.from_dict(
            {
                "schemaVersion": 2,
                "deploymentId": "fabric-a",
                "owner": "ufm",
                "exports": [
                    {
                        "name": "conf",
                        "root": str(tmp_path),
                        "sharedRoot": "/opt/ufm/files/conf",
                        "members": [{"path": "a.conf", "handler": "blob", "key": "renamed"}],
                    }
                ],
            }
        )
        publisher = Publisher(classifier, any_store, ufm_version=UFM_VERSION, written_by="t")
        mirror = Mirror(classifier, any_store, UFM_VERSION, "t", publisher=publisher)
        assert mirror._start_publisher()
        assert mirror.full_scan().succeeded
        manifest = read_manifest(any_store, UFM, "conf")
        assert manifest.files["a.conf"].key == PREFIX + "conf:renamed"
        assert manifest.key_of("a.conf") == PREFIX + "conf:renamed"

    def test_unchanged_files_cause_no_backend_write(self, fake_redis, cm_api, tree):
        for store, counter in (
            (RedisStore(_CountingRedis.wrap(fake_redis)), lambda s: s._client.writes),
            (ConfigMapStore(cm_api), lambda s: s._api.next_resource_version),
        ):
            sidecar = Sidecar(tree, store).start()
            before = counter(store)
            assert sidecar.mirror.drain_once(now=0.0) == 0
            sidecar.mirror._mark_dirty(sidecar.classifier.entries[0])
            assert sidecar.mirror.drain_once(now=0.0, rate_limited=False) == 0
            assert counter(store) == before
            assert sidecar.manifest().revision == 1

    def test_full_scan_of_unchanged_files_writes_only_the_heartbeat(self, any_store, tree):
        sidecar = Sidecar(tree, any_store).start()
        manifest_before = any_store.get(MANIFEST_KEY)[0]
        bodies_before = {p: any_store.get(PREFIX + "conf:" + p)[1].to_json() for p in ("a.conf",)}
        result = sidecar.mirror.full_scan()
        assert result.writes == 1  # the publisher record
        assert any_store.get(MANIFEST_KEY)[0] == manifest_before
        assert any_store.get(PREFIX + "conf:a.conf")[1].to_json() == bodies_before["a.conf"]

    def test_manifest_configmap_carries_the_kind_label(self, cm_api, tree):
        Sidecar(tree, ConfigMapStore(cm_api)).start()
        labels = cm_api.objs[configmap_name(MANIFEST_KEY)]["labels"]
        assert labels[KIND_LABEL] == "manifest"
        assert labels["state-mirror.nvidia.com/deployment"] == "fabric-a"


class _CountingRedis:
    """Counts writes on a FakeRedis without changing its behaviour."""

    @staticmethod
    def wrap(client):
        client.writes = 0
        real_eval, real_pipeline = client.eval, client.pipeline

        def counting_eval(*args, **kwargs):
            result = real_eval(*args, **kwargs)
            client.writes += int(bool(result))
            return result

        def counting_pipeline(*args, **kwargs):
            client.writes += 1
            return real_pipeline(*args, **kwargs)

        client.eval, client.pipeline = counting_eval, counting_pipeline
        return client


class TestEpoch:
    def test_first_start_takes_epoch_1_and_writes_the_record(self, any_store, tree):
        sidecar = Sidecar(tree, any_store, pod_uid="pod-1").start()
        record = sidecar.record()
        assert record.epoch == 1
        assert (record.claimant, record.pod_uid) == ("ns/release/ufm", "pod-1")
        assert record.started_at
        assert record.state_mirror_version == WRITTEN_BY
        assert sidecar.state.publisher_epoch == 1
        assert "state_mirror_publisher_epoch 1" in render_metrics(sidecar.state)

    def test_each_start_raises_the_epoch_and_keeps_files_and_revision(self, any_store, tree):
        first = Sidecar(tree, any_store).start()
        files = first.manifest().files
        second = Sidecar(tree, any_store, pod_uid="pod-2")
        second.publisher.start()

        manifest = second.manifest()
        assert second.publisher.epoch == 2
        assert manifest.epoch == 2
        assert manifest.revision == 1
        assert manifest.files == files

    def test_start_writes_an_empty_manifest_for_a_new_export(self, any_store, tmp_path):
        sidecar = Sidecar(tmp_path, any_store)
        sidecar.publisher.start()
        manifest = sidecar.manifest()
        assert (manifest.epoch, manifest.revision, manifest.files) == (1, 0, {})

    def test_two_publishers_starting_together_get_different_epochs(self, any_store, tree):
        first = Sidecar(tree, any_store, pod_uid="pod-1")
        second = Sidecar(tree, any_store, pod_uid="pod-2")
        real = any_store.put_if_unchanged
        raced = []

        def racing(key, expected, body, meta, **kwargs):
            # The second publisher takes its epoch between the first one's read
            # of the record and its conditional write.
            if key == RECORD_KEY and not raced:
                raced.append(True)
                second.publisher.start()
            return real(key, expected, body, meta, **kwargs)

        any_store.put_if_unchanged = racing
        first.publisher.start()
        assert second.publisher.epoch == 1
        assert first.publisher.epoch == 2
        assert first.record().pod_uid == "pod-1"

    def test_epoch_in_a_manifest_never_goes_down(self, any_store, tree):
        """B takes its epoch and stamps between the two steps of A's start."""
        first = Sidecar(tree, any_store, pod_uid="pod-1")
        second = Sidecar(tree, any_store, pod_uid="pod-2")
        stamp = first.publisher._stamp_manifest

        def stamp_after_the_other_started(state, manifest, epoch, **kwargs):
            if not second.publisher.started:
                second.publisher.start()
            return stamp(state, manifest, epoch, **kwargs)

        first.publisher._stamp_manifest = stamp_after_the_other_started

        with pytest.raises(PublisherError, match="newer publisher"):
            first.publisher.start()
        assert not first.publisher.started
        assert (second.publisher.epoch, first.manifest().epoch) == (2, 2)

        # The start is retried as a whole; the last one to start holds the epoch.
        first.publisher.start()
        assert (first.publisher.epoch, first.manifest().epoch) == (3, 3)

    def test_epoch_stays_above_the_manifests_when_the_record_is_lost(self, any_store, tree):
        first = Sidecar(tree, any_store).start()
        Sidecar(tree, any_store).publisher.start()  # epoch 2
        any_store.delete(RECORD_KEY)
        third = Sidecar(tree, any_store)
        third.publisher.start()
        assert third.publisher.epoch == 3
        assert first.manifest().epoch == 3

    def test_heartbeat_is_rewritten_by_a_full_scan(self, any_store, tree, monkeypatch):
        sidecar = Sidecar(tree, any_store).start()
        monkeypatch.setattr(wire, "utcnow_iso", lambda: "2030-01-01T00:00:00Z")
        assert sidecar.mirror.full_scan().succeeded
        record = sidecar.record()
        assert record.heartbeat_at == "2030-01-01T00:00:00Z"
        assert record.started_at != record.heartbeat_at
        assert record.epoch == 1

    def test_backend_failure_at_start_is_retried(self, any_store, tree):
        sidecar = Sidecar(tree, any_store)
        real = any_store.put_if_unchanged

        def down(*args, **kwargs):
            raise wire.WireError("backend down", reason="timeout")

        any_store.put_if_unchanged = down
        assert sidecar.mirror._start_publisher() is False
        assert not sidecar.publisher.started
        any_store.put_if_unchanged = real
        assert sidecar.mirror._start_publisher() is True
        assert sidecar.publisher.epoch == 1


def _advance_manifest(store):
    """Change the stored manifest without taking the publisher's epoch."""
    body, _ = store.get(MANIFEST_KEY)
    manifest = Manifest.from_body(body, MANIFEST_KEY)
    manifest.revision = 5
    body = manifest.to_body()
    meta = wire.build_meta(body, "export_manifest", UFM_VERSION, "t", identity=UFM)
    store.put(MANIFEST_KEY, body, meta)


class TestShutdown:
    def test_refused_final_manifest_fails_shutdown(self, any_store, tree, caplog):
        pod = Sidecar(tree, any_store).start()
        _advance_manifest(any_store)
        # Only the final scan sees this change. There is no next cycle to retry.
        (tree / "a.conf").write_bytes(b"two")

        caplog.set_level("INFO")
        assert not pod.mirror._final_scan()
        assert not pod.publisher.fenced
        assert pod.manifest().revision == 5
        assert pod.manifest().files["a.conf"].hash == wire.content_hash(b"one")
        assert "final publication incomplete (pending manifests: conf)" in caplog.text
        assert "final scan and publication complete" not in caplog.text

    def test_final_scan_retries_a_manifest_refused_during_drain(self, any_store, tree):
        pod = Sidecar(tree, any_store).start()
        _advance_manifest(any_store)
        (tree / "a.conf").write_bytes(b"two")
        pod.mirror._mark_dirty(pod.classifier.entries[0])

        assert pod.mirror._final_scan()
        manifest = pod.manifest()
        assert manifest.revision == 6
        assert manifest.files["a.conf"].hash == wire.content_hash(b"two")

    def test_final_scan_publishes_a_last_write_and_an_observed_delete(
        self, any_store, tree, monkeypatch
    ):
        pod = Sidecar(tree, any_store).start()
        mirror = pod.mirror
        monkeypatch.setattr(mirror, "startup_once", lambda: True)

        def terminate(timeout):
            (tree / "a.conf").write_bytes(b"last")
            pod.delete("tree/x")
            mirror.shutdown.requested = True

        monkeypatch.setattr(mirror._wakeup, "wait", terminate)
        assert mirror.run_forever()
        assert "tree/x" not in pod.manifest().files
        (tree / "a.conf").unlink()
        assert restore.run(pod.classifier, any_store, UFM_VERSION) == 0
        assert (tree / "a.conf").read_bytes() == b"last"

    def test_replacement_fences_the_final_scan(self, any_store, tree):
        old = Sidecar(tree, any_store).start()
        (tree / "a.conf").write_bytes(b"new")
        Sidecar(tree, any_store, pod_uid="replacement").start()
        (tree / "a.conf").write_bytes(b"stale")
        assert not old.mirror._final_scan()
        assert old.publisher.fenced
        assert any_store.get(PREFIX + "conf:a.conf")[0] == b"new"

    def test_unreachable_backend_fails_final_scan(self, any_store, tree, monkeypatch, caplog):
        pod = Sidecar(tree, any_store).start()

        def unavailable(key):
            raise ConnectionError("unavailable")

        monkeypatch.setattr(any_store, "get", unavailable)
        assert not pod.mirror._final_scan()
        assert "could not confirm final publication" in caplog.text

    def test_shutdown_during_startup_does_not_start_a_writer(self, any_store, tree, monkeypatch):
        pod = Sidecar(tree, any_store)

        def failed_start():
            pod.mirror.shutdown.requested = True
            return False

        monkeypatch.setattr(pod.mirror, "startup_once", failed_start)
        assert not pod.mirror.run_forever()
        assert any_store.get(RECORD_KEY) is None


class TestStalePublisher:
    def test_first_publisher_is_fenced_by_a_second_one(self, any_store, tree, tmp_path):
        old = Sidecar(tree, any_store, pod_uid="pod-old").start()
        assert old.ready() == 200

        new = Sidecar(tree, any_store, pod_uid="pod-new").start()
        assert new.publisher.epoch == 2

        # The old publisher's next publish: the body may still be written, the
        # manifest write is refused, and it finds the higher epoch.
        (tree / "a.conf").write_bytes(b"stale")
        old.mirror._mark_dirty(old.classifier.entries[0])
        old.mirror.drain_once(now=0.0)

        assert old.publisher.fenced is True
        assert old.ready() == 503
        assert handle_request("/healthz", old.state)[0] == 200
        metrics = render_metrics(old.state)
        assert "state_mirror_publisher_fenced 1" in metrics
        assert "state_mirror_ready 0" in metrics
        manifest = new.manifest()
        assert manifest.epoch == 2
        assert manifest.files["a.conf"].hash == wire.content_hash(b"one")

    def test_fenced_publisher_stops_every_backend_write(self, any_store, tree):
        old = Sidecar(tree, any_store, pod_uid="pod-old").start()
        Sidecar(tree, any_store, pod_uid="pod-new").start()
        (tree / "a.conf").write_bytes(b"stale")
        old.mirror._mark_dirty(old.classifier.entries[0])
        old.mirror.drain_once(now=0.0)
        assert old.publisher.fenced

        snapshot = _dump(any_store)
        (tree / "a.conf").write_bytes(b"more")
        (tree / "tree" / "new").write_bytes(b"n")
        old.mirror._mark_dirty(old.classifier.entries[0])
        old.delete("tree/x")
        assert old.mirror.drain_once(now=1.0) == 0
        assert old.mirror.full_scan().writes == 0
        assert old.mirror.poll_sqlite(now=2.0) == 0
        assert _dump(any_store) == snapshot
        # It does not try to take the epoch back.
        assert old.record().pod_uid == "pod-new"
        assert old.ready() == 503

    def test_new_publisher_repairs_a_body_the_stale_one_overwrote(self, any_store, tree):
        old = Sidecar(tree, any_store, pod_uid="pod-old").start()
        new = Sidecar(tree, any_store, pod_uid="pod-new").start()
        # Bodies are written without a condition, so the stale publisher gets one
        # old body in before its manifest write is refused.
        key = PREFIX + "conf:a.conf"
        stale_body = b"written by the stale pod"
        any_store.put(key, stale_body, wire.build_meta(stale_body, "blob", UFM_VERSION, "old"))
        assert new.manifest().files["a.conf"].hash != wire.content_hash(stale_body)

        assert new.mirror.full_scan().succeeded
        assert any_store.get(key)[0] == b"one"
        assert old.publisher.epoch == 1

    def test_idle_stale_publisher_is_fenced_by_its_heartbeat(self, any_store, tree):
        old = Sidecar(tree, any_store, pod_uid="pod-old").start()
        Sidecar(tree, any_store, pod_uid="pod-new").start()
        # Nothing changed locally, so no manifest write would reveal the takeover.
        old.mirror.full_scan()
        assert old.publisher.fenced is True
        assert old.ready() == 503

    def test_refused_write_with_the_current_epoch_is_retried(self, any_store, tree):
        sidecar = Sidecar(tree, any_store).start()
        _advance_manifest(any_store)

        (tree / "a.conf").write_bytes(b"two")
        sidecar.mirror._mark_dirty(sidecar.classifier.entries[0])
        sidecar.mirror.drain_once(now=0.0)
        assert sidecar.publisher.fenced is False
        assert sidecar.manifest().revision == 5

        sidecar.mirror.drain_once(now=1.0)
        manifest = sidecar.manifest()
        assert manifest.revision == 6
        assert manifest.files["a.conf"].hash == wire.content_hash(b"two")
        assert sidecar.ready() == 200


def _dump(store):
    if isinstance(store, RedisStore):
        return dict(store._client.store)
    return {name: dict(obj) for name, obj in store._api.objs.items()}


class TestRedisEvent:
    def test_manifest_write_announces_the_revision_on_the_owners_channel(self, fake_redis, tree):
        sidecar = Sidecar(tree, RedisStore(fake_redis)).start()
        channel = keys.events_channel("fabric-a", "ufm")
        assert fake_redis.published == [
            (channel, b'{"epoch":1,"export":"conf","revision":1}'),
        ]
        (tree / "a.conf").write_bytes(b"two")
        sidecar.mirror.full_scan()
        assert fake_redis.published[-1] == (channel, b'{"epoch":1,"export":"conf","revision":2}')

    def test_refused_write_announces_nothing(self, fake_redis, tree):
        old = Sidecar(tree, RedisStore(fake_redis)).start()
        Sidecar(tree, RedisStore(fake_redis)).start()
        announced = list(fake_redis.published)
        (tree / "a.conf").write_bytes(b"stale")
        old.mirror._mark_dirty(old.classifier.entries[0])
        old.mirror.drain_once(now=0.0)
        assert old.publisher.fenced
        assert fake_redis.published == announced


class TestDeletesAndRenames:
    def test_observed_delete_leaves_the_next_manifest(self, any_store, tree):
        sidecar = Sidecar(tree, any_store, grace=30.0).start()
        sidecar.delete("tree/x")
        sidecar.mirror.drain_once(now=0.0)

        manifest = sidecar.manifest()
        assert manifest.revision == 2
        assert sorted(manifest.files) == ["a.conf", "tree/sub/y"]

    def test_body_is_deleted_only_after_the_grace_period(self, any_store, tree):
        sidecar = Sidecar(tree, any_store, grace=30.0).start()
        key = PREFIX + "conf:tree/x"
        sidecar.delete("tree/x")
        sidecar.mirror.drain_once(now=0.0)
        assert any_store.get(key) is not None

        sidecar.clock.now += 29.0
        sidecar.mirror.drain_once(now=1.0)
        assert any_store.get(key) is not None

        sidecar.clock.now += 2.0
        sidecar.mirror.drain_once(now=2.0)
        assert any_store.get(key) is None
        assert any_store.get_meta(key) is None

    def test_body_is_not_deleted_before_the_manifest_is_written(self, any_store, tree):
        sidecar = Sidecar(tree, any_store, grace=0.0).start()
        real = any_store.put_if_unchanged

        def down(key, *args, **kwargs):
            if key == MANIFEST_KEY:
                raise wire.WireError("backend down", reason="timeout")
            return real(key, *args, **kwargs)

        any_store.put_if_unchanged = down
        sidecar.delete("tree/x")
        sidecar.mirror.drain_once(now=0.0)
        assert any_store.get(PREFIX + "conf:tree/x") is not None
        assert "tree/x" in sidecar.manifest().files

        any_store.put_if_unchanged = real
        sidecar.mirror.drain_once(now=1.0)
        assert "tree/x" not in sidecar.manifest().files
        assert any_store.get(PREFIX + "conf:tree/x") is None

    def test_old_pod_does_not_delete_a_body_the_new_pod_published_again(self, any_store, tree):
        key = PREFIX + "conf:tree/x"
        old = Sidecar(tree, any_store, pod_uid="pod-1", grace=10.0).start()
        old.delete("tree/x")
        old.mirror.drain_once(0.0)
        assert "tree/x" not in old.manifest().files
        assert any_store.get(key) is not None

        (tree / "tree" / "x").write_bytes(b"again")
        new = Sidecar(tree, any_store, pod_uid="pod-2").start()
        assert "tree/x" in new.manifest().files

        # The old pod has not heard of the new one when the grace period ends.
        old.clock.now += 11
        old.mirror.drain_once(1.0)

        assert any_store.get(key)[0] == b"again"
        assert old.publisher.fenced
        assert old.ready() == 503

    def test_nothing_is_deleted_while_the_publisher_record_cannot_be_read(
        self, any_store, tree, monkeypatch
    ):
        key = PREFIX + "conf:tree/x"
        sidecar = Sidecar(tree, any_store, grace=10.0).start()
        sidecar.delete("tree/x")
        sidecar.mirror.drain_once(0.0)
        sidecar.clock.now += 11
        get = any_store.get

        def failing_get(wanted):
            if wanted == RECORD_KEY:
                raise ConnectionError("backend down")
            return get(wanted)

        monkeypatch.setattr(any_store, "get", failing_get)
        sidecar.mirror.drain_once(1.0)
        assert get(key) is not None

        monkeypatch.setattr(any_store, "get", get)
        sidecar.mirror.drain_once(2.0)
        assert get(key) is None

    def test_rename_is_one_manifest_revision(self, any_store, tree):
        sidecar = Sidecar(tree, any_store).start()
        os.rename(tree / "tree" / "x", tree / "tree" / "renamed")
        # The watcher reports a move as a change of the new path and a delete of
        # the old one.
        entry = sidecar.classifier.entries[1]
        sidecar.mirror._mark_dirty(entry)
        sidecar.mirror._mark_delete(entry, str(tree / "tree" / "x"))
        sidecar.mirror.drain_once(now=0.0)

        manifest = sidecar.manifest()
        assert manifest.revision == 2
        assert "tree/x" not in manifest.files
        assert manifest.files["tree/renamed"].hash == wire.content_hash(b"xx")
        assert manifest.files["tree/renamed"].revision == 2

    def _rename_x(self, sidecar, tree):
        """Rename ``tree/x`` as the watcher reports it; return the tree entry."""
        os.rename(tree / "tree" / "x", tree / "tree" / "renamed")
        entry = sidecar.classifier.entries[1]
        sidecar.mirror._mark_dirty(entry)
        sidecar.mirror._mark_delete(entry, str(tree / "tree" / "x"))
        return entry

    def test_rename_whose_write_is_deferred_keeps_the_old_path_listed(self, any_store, tree):
        """The rate limit holds the write of the new path back for a cycle."""
        sidecar = Sidecar(tree, any_store, grace=0.0).start()
        entry = sidecar.classifier.entries[1]
        (tree / "tree" / "sub" / "y").write_bytes(b"changed")
        sidecar.mirror._mark_dirty(entry)
        sidecar.mirror.drain_once(now=10.0)
        before = sidecar.manifest().revision

        self._rename_x(sidecar, tree)
        sidecar.mirror.drain_once(now=10.01)

        manifest = sidecar.manifest()
        assert manifest.revision == before
        assert "tree/x" in manifest.files
        assert any_store.get(PREFIX + "conf:tree/x") is not None

        sidecar.mirror.drain_once(now=11.0)
        manifest = sidecar.manifest()
        assert manifest.revision == before + 1
        assert "tree/x" not in manifest.files
        assert manifest.files["tree/renamed"].hash == wire.content_hash(b"xx")

    @pytest.mark.parametrize("cycle", ["drain", "scan"])
    def test_rename_whose_write_fails_keeps_the_old_path_listed(
        self, any_store, tree, monkeypatch, cycle
    ):
        sidecar = Sidecar(tree, any_store).start()
        mirror = sidecar.mirror
        write = mirror._mirror_handler

        def fail_tree(handler):
            if handler.entry.is_directory:
                return MirrorResult(failures=(ConnectionError("backend down"),))
            return write(handler)

        self._rename_x(sidecar, tree)
        monkeypatch.setattr(mirror, "_mirror_handler", fail_tree)
        if cycle == "drain":
            mirror.drain_once(now=0.0, rate_limited=False)
        else:
            assert not mirror.full_scan().succeeded

        manifest = sidecar.manifest()
        assert "tree/x" in manifest.files
        assert "tree/renamed" not in manifest.files
        # A pod that restarts now still restores the file, under its old name.
        shutil.rmtree(tree / "tree")
        assert restore.run(sidecar.classifier, any_store, UFM_VERSION) == 0
        assert (tree / "tree" / "x").read_bytes() == b"xx"
        os.rename(tree / "tree" / "x", tree / "tree" / "renamed")

        monkeypatch.setattr(mirror, "_mirror_handler", write)
        if cycle == "drain":
            mirror.drain_once(now=1.0, rate_limited=False)
        else:
            assert mirror.full_scan().succeeded
        manifest = sidecar.manifest()
        assert "tree/x" not in manifest.files
        assert manifest.files["tree/renamed"].hash == wire.content_hash(b"xx")

    def test_delete_of_another_export_is_not_held_by_a_failed_write(self, any_store, tree):
        sidecar = Sidecar(tree, any_store).start()
        mirror = sidecar.mirror
        entry = sidecar.classifier.entries[1]
        (tree / "tree" / "x").unlink()
        mirror._mark_delete(entry, str(tree / "tree" / "x"))

        waiting = frozenset({("export", "other")})
        mirror.flush_pending_deletes(waiting)
        mirror._publish_manifests()

        assert "tree/x" not in sidecar.manifest().files

    def test_file_missing_without_an_observed_delete_stays_and_is_drift(self, any_store, tree):
        sidecar = Sidecar(tree, any_store).start()
        (tree / "tree" / "x").unlink()  # the watcher saw nothing
        assert sidecar.mirror.full_scan().succeeded

        manifest = sidecar.manifest()
        assert "tree/x" in manifest.files
        assert manifest.revision == 1
        assert any_store.get(PREFIX + "conf:tree/x") is not None
        assert sidecar.state.unexpected_deletes_total == 1

    def test_body_waiting_for_deletion_is_not_reported_as_drift(self, any_store, tree):
        sidecar = Sidecar(tree, any_store, grace=30.0).start()
        sidecar.delete("tree/x")
        sidecar.mirror.drain_once(now=0.0)
        assert sidecar.mirror.full_scan().succeeded
        assert sidecar.state.unexpected_deletes_total == 0

    def test_file_that_comes_back_is_listed_again_and_keeps_its_body(self, any_store, tree):
        sidecar = Sidecar(tree, any_store, grace=30.0).start()
        sidecar.delete("tree/x")
        sidecar.mirror.drain_once(now=0.0)
        (tree / "tree" / "x").write_bytes(b"xx")
        sidecar.mirror.full_scan()
        sidecar.clock.now += 60.0
        sidecar.mirror.full_scan()

        manifest = sidecar.manifest()
        assert manifest.files["tree/x"].revision == 3
        assert any_store.get(PREFIX + "conf:tree/x")[0] == b"xx"

    def test_removed_directory_takes_all_its_files_out_in_one_revision(self, any_store, tree):
        sidecar = Sidecar(tree, any_store).start()
        (tree / "tree" / "sub" / "y").unlink()
        (tree / "tree" / "sub").rmdir()
        sidecar.mirror._mark_delete(sidecar.classifier.entries[1], str(tree / "tree" / "sub"))
        sidecar.mirror.drain_once(now=0.0)
        manifest = sidecar.manifest()
        assert sorted(manifest.files) == ["a.conf", "tree/x"]
        assert manifest.revision == 2

    def test_delete_of_a_single_file_member(self, any_store, tree):
        sidecar = Sidecar(tree, any_store).start()
        sidecar.delete("a.conf")
        sidecar.mirror.drain_once(now=0.0)
        assert "a.conf" not in sidecar.manifest().files
        assert any_store.get(PREFIX + "conf:a.conf") is None


def _moved(root, members):
    """The ``conf`` export with ``members``, for a classifier that moves one."""
    return Classifier.from_dict(
        {
            "schemaVersion": 2,
            "deploymentId": "fabric-a",
            "owner": "ufm",
            "exports": [
                {
                    "name": "conf",
                    "root": str(root),
                    "sharedRoot": "/opt/ufm/files/conf",
                    "members": members,
                }
            ],
        }
    )


class TestSqliteSnapshotOfAReplacedPod:
    def _db(self, path, value):
        with contextlib.closing(sqlite3.connect(path)) as db:
            db.execute("CREATE TABLE IF NOT EXISTS t (v TEXT)")
            db.execute("DELETE FROM t")
            db.execute("INSERT INTO t VALUES (?)", (value,))
            db.commit()

    def _value(self, body, tmp_path):
        copy = tmp_path / "copy.db"
        copy.write_bytes(body)
        with contextlib.closing(sqlite3.connect(copy)) as db:
            return db.execute("SELECT v FROM t").fetchone()[0]

    def test_older_snapshot_written_over_the_stored_one_is_repaired_by_a_full_scan(
        self, any_store, tmp_path
    ):
        """An old pod writes its snapshot before it is fenced; the database here is unchanged."""
        root = tmp_path / "state"
        root.mkdir()
        self._db(root / "app.db", "old")
        classifier = _moved(root, [{"path": "app.db", "handler": "sqlite"}])
        key = PREFIX + "conf:app.db"
        publisher = Publisher(classifier, any_store, ufm_version=UFM_VERSION, written_by="t")
        mirror = Mirror(classifier, any_store, UFM_VERSION, "t", publisher=publisher)
        assert mirror._start_publisher()
        assert mirror.full_scan().succeeded
        older = any_store.get(key)
        self._db(root / "app.db", "new")
        assert mirror.full_scan().succeeded
        assert self._value(any_store.get(key)[0], tmp_path) == "new"

        any_store.put(key, *older)
        assert mirror.poll_sqlite(now=100.0) == 0
        assert mirror.full_scan().succeeded

        assert self._value(any_store.get(key)[0], tmp_path) == "new"


@pytest.mark.skipif(not shutil.which("helm"), reason="requires Helm to render the plugin chart")
def test_chart_rename_and_rollback_keep_the_latest_body(tmp_path, any_store):
    import subprocess
    from pathlib import Path

    import yaml

    chart = Path(__file__).resolve().parents[2] / "ufm-plugin-helm-template"
    for index, filename in enumerate(["old.ini", "new.ini", "old.ini"]):
        entry = {
            "image": "busybox",
            "tag": "1.36",
            "publishers": [{"name": "settings", "path": f"/config/{filename}", "handler": "blob"}],
        }
        rendered = subprocess.check_output(
            [
                "helm",
                "template",
                "test",
                str(chart),
                "-s",
                "templates/plugin-state-mirror-classifier.yaml",
                "--set",
                "stateMirror.deploymentId=fabric-a,stateMirror.image.tag=test",
                "--set-json",
                "plugins.entries.ndt=" + json.dumps(entry),
            ]
        )
        doc = yaml.safe_load(yaml.safe_load(rendered)["data"]["state_mirror.yaml"])
        volume = tmp_path / str(index)
        volume.mkdir()
        export = doc["exports"][0]
        assert export["source"] == f"/config/{filename}"
        target = volume / filename
        export["source"] = str(target)
        classifier = Classifier.from_dict(doc)
        key = "ufm:fabric-a:owner:plugin:ndt:settings:file"
        assert classifier.entries[0].redis_key == key
        if index:
            assert restore.run(classifier, any_store, UFM_VERSION) == 0
            assert target.read_bytes() == (b"initial" if index == 1 else b"latest")
            assert target.stat().st_mode & 0o777 == 0o640
        if index < 2:
            target.write_bytes(b"initial" if index == 0 else b"latest")
            target.chmod(0o640)
        clock = Clock()
        publisher = Publisher(
            classifier,
            any_store,
            ufm_version=UFM_VERSION,
            written_by="test",
            monotonic=clock,
            delete_grace_s=10,
        )
        mirror = Mirror(classifier, any_store, UFM_VERSION, "test", publisher=publisher)
        assert mirror._start_publisher()
        assert mirror.full_scan().succeeded
        assert mirror._sweep_unlisted().succeeded
        clock.now += 11
        assert mirror.full_scan().succeeded
        assert any_store.get(key)[0] == target.read_bytes()


class TestRestoreOfAMemberThatMovedAndKeptItsKey:
    """An upgrade moves a member to another path and keeps its ``key``."""

    def _upgrade(self, store, root, before, after):
        old = _moved(root, before)
        publisher = Publisher(old, store, ufm_version=UFM_VERSION, written_by="t")
        mirror = Mirror(old, store, UFM_VERSION, "t", publisher=publisher)
        assert mirror._start_publisher()
        assert mirror.full_scan().succeeded
        new = _moved(root, after)
        return new, restore.run(new, store, UFM_VERSION)

    def test_file_is_restored_at_its_new_path(self, any_store, tmp_path):
        (tmp_path / "a.conf").write_bytes(b"saved")
        new, rc = self._upgrade(
            any_store,
            tmp_path,
            [{"path": "a.conf", "handler": "blob", "key": "a.conf"}],
            [{"path": "b.conf", "handler": "blob", "key": "a.conf", "baseline": "empty"}],
        )
        assert rc == 0
        assert (tmp_path / "b.conf").read_bytes() == b"saved"

        # The first scan of the new pod publishes the saved state, not a default.
        publisher = Publisher(new, any_store, ufm_version=UFM_VERSION, written_by="t")
        mirror = Mirror(new, any_store, UFM_VERSION, "t", publisher=publisher)
        assert mirror._start_publisher()
        assert mirror.full_scan().succeeded
        assert any_store.get(PREFIX + "conf:a.conf")[0] == b"saved"
        assert "b.conf" in read_manifest(any_store, UFM, "conf").files

    @pytest.mark.parametrize("kind", ["file", "directory"])
    def test_old_listing_stays_until_the_new_path_is_published(
        self, any_store, tmp_path, monkeypatch, kind
    ):
        """The first publication at the new path fails, and the pod restarts again."""
        if kind == "file":
            (tmp_path / "a.conf").write_bytes(b"saved")
            before = [{"path": "a.conf", "handler": "blob", "key": "a.conf"}]
            after = [{"path": "b.conf", "handler": "blob", "key": "a.conf", "baseline": "empty"}]
            old_path, new_path, new_file = "a.conf", "b.conf", tmp_path / "b.conf"
        else:
            (tmp_path / "old").mkdir()
            (tmp_path / "old" / "x").write_bytes(b"saved")
            before = [{"path": "old", "handler": "directory", "recursive": True, "key": "tree/"}]
            after = [{"path": "new", "handler": "directory", "recursive": True, "key": "tree/"}]
            old_path, new_path, new_file = "old/x", "new/x", tmp_path / "new" / "x"
        new, rc = self._upgrade(any_store, tmp_path, before, after)
        assert rc == 0

        publisher = Publisher(new, any_store, ufm_version=UFM_VERSION, written_by="t")
        mirror = Mirror(new, any_store, UFM_VERSION, "t", publisher=publisher)
        assert mirror._start_publisher()
        monkeypatch.setattr(
            mirror,
            "_mirror_handler",
            lambda _handler: MirrorResult(failures=(ConnectionError("backend down"),)),
        )
        assert not mirror.full_scan().succeeded
        assert old_path in read_manifest(any_store, UFM, "conf").files

        # The pod restarts before a scan succeeded: the saved body is still found.
        new_file.unlink()
        assert restore.run(new, any_store, UFM_VERSION) == 0
        assert new_file.read_bytes() == b"saved"

        publisher = Publisher(new, any_store, ufm_version=UFM_VERSION, written_by="t")
        mirror = Mirror(new, any_store, UFM_VERSION, "t", publisher=publisher)
        assert mirror._start_publisher()
        assert mirror.full_scan().succeeded
        assert sorted(read_manifest(any_store, UFM, "conf").files) == [new_path]

    def test_directory_children_are_restored_below_its_new_path(self, any_store, tmp_path):
        (tmp_path / "old" / "sub").mkdir(parents=True)
        (tmp_path / "old" / "x").write_bytes(b"x")
        (tmp_path / "old" / "sub" / "y").write_bytes(b"y")
        _new, rc = self._upgrade(
            any_store,
            tmp_path,
            [{"path": "old", "handler": "directory", "recursive": True, "key": "tree"}],
            [{"path": "new", "handler": "directory", "recursive": True, "key": "tree"}],
        )
        assert rc == 0
        assert (tmp_path / "new" / "x").read_bytes() == b"x"
        assert (tmp_path / "new" / "sub" / "y").read_bytes() == b"y"

    def test_missing_body_of_a_moved_directory_child_fails_closed(self, any_store, tmp_path):
        (tmp_path / "old").mkdir()
        (tmp_path / "old" / "x").write_bytes(b"x")
        (tmp_path / "old" / "z").write_bytes(b"z")
        old = _moved(
            tmp_path, [{"path": "old", "handler": "directory", "recursive": True, "key": "tree/"}]
        )
        publisher = Publisher(old, any_store, ufm_version=UFM_VERSION, written_by="t")
        mirror = Mirror(old, any_store, UFM_VERSION, "t", publisher=publisher)
        assert mirror._start_publisher()
        assert mirror.full_scan().succeeded
        any_store.delete(PREFIX + "conf:tree/x")
        new = _moved(
            tmp_path, [{"path": "new", "handler": "directory", "recursive": True, "key": "tree/"}]
        )

        assert restore.run(new, any_store, UFM_VERSION) == 1

    def test_missing_body_of_a_moved_file_fails_closed(self, any_store, tmp_path, caplog):
        (tmp_path / "a.conf").write_bytes(b"saved")
        old = _moved(tmp_path, [{"path": "a.conf", "handler": "blob", "key": "a.conf"}])
        publisher = Publisher(old, any_store, ufm_version=UFM_VERSION, written_by="t")
        mirror = Mirror(old, any_store, UFM_VERSION, "t", publisher=publisher)
        assert mirror._start_publisher()
        assert mirror.full_scan().succeeded
        any_store.delete(PREFIX + "conf:a.conf")
        new = _moved(
            tmp_path, [{"path": "b.conf", "handler": "blob", "key": "a.conf", "baseline": "empty"}]
        )

        assert restore.run(new, any_store, UFM_VERSION) == 1
        assert not (tmp_path / "b.conf").exists()


class TestRestoreFollowsTheManifest:
    def test_restore_brings_back_what_the_manifest_lists(self, any_store, tree):
        sidecar = Sidecar(tree, any_store).start()
        for rel in ("a.conf", "tree/x", "tree/sub/y"):
            (tree / rel).unlink()
        assert restore.run(sidecar.classifier, any_store, UFM_VERSION) == 0
        assert (tree / "a.conf").read_bytes() == b"one"
        assert (tree / "tree" / "sub" / "y").read_bytes() == b"yyy"

    def test_deleted_file_does_not_come_back_during_the_grace_period(self, any_store, tree):
        sidecar = Sidecar(tree, any_store, grace=3600.0).start()
        sidecar.delete("tree/x")
        sidecar.delete("a.conf")
        sidecar.mirror.drain_once(now=0.0)
        assert any_store.get(PREFIX + "conf:tree/x") is not None  # body still stored

        assert restore.run(sidecar.classifier, any_store, UFM_VERSION) == 0
        assert not (tree / "tree" / "x").exists()
        assert not (tree / "a.conf").exists()
        assert (tree / "tree" / "sub" / "y").exists()

    def test_next_run_deletes_the_bodies_an_earlier_run_left(self, any_store, tree):
        first = Sidecar(tree, any_store, grace=3600.0).start()
        first.delete("tree/x")
        first.mirror.drain_once(now=0.0)
        key = PREFIX + "conf:tree/x"
        assert any_store.get(key) is not None

        # The pod is replaced before the grace period is over.
        second = Sidecar(tree, any_store, pod_uid="pod-2", grace=0.0)
        assert second.mirror.startup_once()
        second.mirror.drain_once(now=0.0)
        assert any_store.get(key) is None
        assert sorted(second.manifest().files) == ["a.conf", "tree/sub/y"]

    def test_deleted_file_with_a_baseline_does_not_come_back(self, any_store, tree):
        sidecar = Sidecar(tree, any_store, baseline="empty").start()
        sidecar.delete("a.conf")
        sidecar.mirror.drain_once(now=0.0)
        assert sidecar.manifest().deleted == ("a.conf",)
        assert any_store.get(PREFIX + "conf:a.conf") is None

        assert restore.run(sidecar.classifier, any_store, UFM_VERSION) == 0
        assert not (tree / "a.conf").exists()

    def test_deleted_file_stays_deleted_under_the_next_publisher(self, any_store, tree):
        first = Sidecar(tree, any_store, baseline="empty").start()
        first.delete("a.conf")
        first.mirror.drain_once(now=0.0)

        second = Sidecar(tree, any_store, pod_uid="pod-2", baseline="empty").start()
        assert second.manifest().deleted == ("a.conf",)
        assert restore.run(second.classifier, any_store, UFM_VERSION) == 0
        assert not (tree / "a.conf").exists()

    def test_file_published_again_is_no_longer_recorded_as_deleted(self, any_store, tree):
        sidecar = Sidecar(tree, any_store, baseline="empty").start()
        sidecar.delete("a.conf")
        sidecar.mirror.drain_once(now=0.0)
        (tree / "a.conf").write_bytes(b"back")
        assert sidecar.mirror.full_scan().succeeded

        manifest = sidecar.manifest()
        assert (manifest.deleted, "a.conf" in manifest.files) == ((), True)

    def test_member_that_was_never_published_is_seeded_from_its_baseline(self, any_store, tree):
        """A manifest that does not list a path is not a record of its delete."""
        (tree / "a.conf").unlink()
        sidecar = Sidecar(tree, any_store, baseline="empty").start()
        assert (sidecar.manifest().deleted, "a.conf" in sidecar.manifest().files) == ((), False)

        assert restore.run(sidecar.classifier, any_store, UFM_VERSION) == 0
        assert (tree / "a.conf").read_bytes() == b""

    @pytest.mark.parametrize("rel", ["a.conf", "tree/x", "tree/sub/y"])
    def test_listed_file_without_a_body_fails_restore_closed(self, any_store, tree, rel, caplog):
        sidecar = Sidecar(tree, any_store, baseline="empty").start()
        any_store.delete(PREFIX + "conf:" + rel)
        for path in ("a.conf", "tree/x", "tree/sub/y"):
            (tree / path).unlink()

        assert restore.run(sidecar.classifier, any_store, UFM_VERSION) == 1
        assert f"lists {rel!r} but its body is not in the backend" in caplog.text
        # Not seeded from the baseline either: the owner had published it.
        assert not (tree / rel).exists()

    @pytest.mark.parametrize("rel", ["a.conf", "tree/x"])
    def test_body_written_after_the_manifest_is_restored_and_reported(
        self, any_store, tree, rel, caplog
    ):
        """A crash between the body write and the manifest write must not stop a restart."""
        sidecar = Sidecar(tree, any_store).start()
        key = PREFIX + "conf:" + rel
        meta = wire.build_meta(
            b"newer",
            any_store.get(key)[1].handler,
            UFM_VERSION,
            "t",
            identity=UFM,
            export="conf",
            path=rel,
            mode=0o640,
            epoch=1,
            revision=2,
        )
        any_store.put(key, b"newer", meta)

        with caplog.at_level("WARNING"):
            assert restore.run(sidecar.classifier, any_store, UFM_VERSION) == 0
        assert (tree / rel).read_bytes() == b"newer"
        assert f"is not what export manifest revision 1 lists for {rel!r}" in caplog.text

    def test_corrupt_manifest_fails_restore_closed(self, any_store, tree):
        sidecar = Sidecar(tree, any_store).start()
        body = b"not json"
        meta = wire.build_meta(body, "export_manifest", UFM_VERSION, "t", identity=UFM)
        any_store.put(MANIFEST_KEY, body, meta)
        assert restore.run(sidecar.classifier, any_store, UFM_VERSION) == 1


class TestManifestSize:
    def test_manifest_too_large_for_a_configmap_names_the_export(self, cm_api, tree, caplog):
        for index in range(40):
            (tree / "tree" / f"file-{index:03d}").write_bytes(b"x")
        store = ConfigMapStore(cm_api, max_object_bytes=4096)
        sidecar = Sidecar(tree, store)
        assert sidecar.mirror._start_publisher()

        result = sidecar.mirror.full_scan()

        assert [getattr(exc, "reason", None) for exc in result.failures] == ["toolarge"]
        assert "export conf lists 43 file(s) and its manifest no longer fits" in caplog.text
        assert sidecar.manifest().files == {}

    def test_deleted_paths_are_left_out_of_a_manifest_that_has_none(self, any_store, tree):
        Sidecar(tree, any_store).start()
        assert b'"deleted"' not in any_store.get(MANIFEST_KEY)[0]


class TestReadManifest:
    def test_absent(self, any_store):
        assert read_manifest(any_store, UFM, "conf") is None

    def test_manifest_of_another_owner_is_rejected(self, any_store, tree):
        Sidecar(tree, any_store).start()
        body, _meta = any_store.get(MANIFEST_KEY)
        other = wire.Identity("fabric-a", "plugin:ndt")
        key = keys.manifest_key("fabric-a", "plugin:ndt", "conf")
        any_store.put(key, body, wire.build_meta(body, "export_manifest", "v", "t", identity=other))
        with pytest.raises(PublisherError, match="manifest is for ufm/conf"):
            read_manifest(any_store, other, "conf")

    def test_newer_schema_is_rejected(self, any_store):
        body = b'{"schema_version":2}'
        meta = wire.build_meta(body, "export_manifest", "v", "t", identity=UFM)
        any_store.put(MANIFEST_KEY, body, meta)
        with pytest.raises(PublisherError, match="newer than supported"):
            read_manifest(any_store, UFM, "conf")

    @pytest.mark.parametrize(
        "body",
        [b"[]", b'{"schema_version":1}', b'{"schema_version":1,"files":{"a":{"hash":""}}}'],
    )
    def test_malformed_manifest_is_rejected(self, any_store, body):
        meta = wire.build_meta(body, "export_manifest", "v", "t", identity=UFM)
        any_store.put(MANIFEST_KEY, body, meta)
        with pytest.raises(PublisherError):
            read_manifest(any_store, UFM, "conf")


class TestEntriesClassifierHasNoPublisher:
    def test_mirror_without_a_publisher_writes_no_control_objects(self, fake_redis, tmp_path):
        target = tmp_path / "a.json"
        target.write_bytes(b"{}")
        classifier = Classifier.from_dict(
            {"entries": [{"path": str(target), "handler": "blob", "redis_key": "ufm:state:a"}]}
        )
        state = HealthState(allow_poll_only=True)
        mirror = Mirror(classifier, RedisStore(fake_redis), UFM_VERSION, WRITTEN_BY, state=state)
        assert mirror.full_scan().succeeded
        assert sorted(fake_redis.store) == ["ufm:state:a", "ufm:state:a:meta"]
        assert state.publisher_epoch == 0
        assert state.export_revisions == {}


class TestPreparedReloadManifests:
    """An aborted reload must not establish exports that it never published."""

    @staticmethod
    def classifier(root, *names):
        return Classifier.from_dict(
            {
                "schemaVersion": 2,
                "deploymentId": "fabric-a",
                "owner": "ufm",
                "exports": [
                    {
                        "name": name,
                        "root": str(root / name),
                        "sharedRoot": f"/opt/ufm/files/{name}",
                        "members": [{"path": "a.conf", "handler": "blob"}],
                    }
                    for name in names
                ],
            }
        )

    @staticmethod
    def publisher(classifier, store):
        return Publisher(classifier, store, ufm_version=UFM_VERSION, written_by=WRITTEN_BY)

    def fail_second_add(self, publisher, monkeypatch):
        load = publisher._load

        def failed_load(state):
            if state.export.name == "b":
                raise wire.WireError("backend unavailable while preparing b")
            return load(state)

        monkeypatch.setattr(publisher, "_load", failed_load)

    def test_partial_reload_can_restart_original_classifier(self, any_store, tmp_path, monkeypatch):
        original = self.classifier(tmp_path, "conf")
        publisher = self.publisher(original, any_store)
        publisher.start()
        self.fail_second_add(publisher, monkeypatch)
        with pytest.raises(wire.WireError, match="preparing b"):
            publisher.reconfigure(self.classifier(tmp_path, "conf", "a", "b"))
        prepared = read_manifest(any_store, UFM, "a")
        assert prepared.provisional
        assert not prepared.complete
        assert not prepared.files
        assert set(publisher._exports) == {"conf"}

        replacement = self.publisher(original, any_store)
        replacement.start()
        # Even a crash before the retirement write must permit another restart.
        assert read_manifest(any_store, UFM, "a").provisional
        replacement = self.publisher(original, any_store)
        replacement.start()
        assert replacement.commit().succeeded
        retired = read_manifest(any_store, UFM, "a")
        assert retired.complete
        assert not retired.provisional
        assert not retired.files

    def test_successful_publication_establishes_even_empty_incomplete_export(
        self, any_store, tmp_path
    ):
        original = self.classifier(tmp_path, "conf")
        publisher = self.publisher(original, any_store)
        publisher.start()
        publisher.reconfigure(self.classifier(tmp_path, "conf", "a"))
        assert read_manifest(any_store, UFM, "a").provisional
        publisher._exports["a"].dirty = True
        assert publisher.commit().succeeded
        established = read_manifest(any_store, UFM, "a")
        assert not established.provisional
        assert not established.complete
        assert not established.files
        with pytest.raises(PublisherError, match="retiredExports"):
            self.publisher(original, any_store).start()

    def test_start_with_added_export_establishes_its_manifest(self, any_store, tmp_path):
        original = self.classifier(tmp_path, "conf")
        expanded = self.classifier(tmp_path, "conf", "a")
        publisher = self.publisher(original, any_store)
        publisher.start()
        publisher.reconfigure(expanded)
        self.publisher(expanded, any_store).start()
        assert not read_manifest(any_store, UFM, "a").provisional
        with pytest.raises(PublisherError, match="retiredExports"):
            self.publisher(original, any_store).start()

    def test_start_rechecks_retirement_when_provisional_manifest_is_published(
        self, any_store, tmp_path, monkeypatch
    ):
        original = self.classifier(tmp_path, "conf")
        publisher = self.publisher(original, any_store)
        publisher.start()
        publisher.reconfigure(self.classifier(tmp_path, "conf", "a"))
        assert read_manifest(any_store, UFM, "a").provisional

        replacement = self.publisher(original, any_store)
        record_before = any_store.get(RECORD_KEY)
        take_epoch = replacement._take_epoch
        established = []

        def publish_before_taking_epoch(highest):
            # The replacement has read the provisional manifest and passed
            # its retirement check, but the current publisher still owns the
            # epoch and may finish its first publication before being fenced.
            publisher._exports["a"].dirty = True
            assert publisher.commit().succeeded
            established.append(read_manifest(any_store, UFM, "a"))
            assert not established[0].provisional
            assert not established[0].complete
            return take_epoch(highest)

        monkeypatch.setattr(replacement, "_take_epoch", publish_before_taking_epoch)
        with pytest.raises(PublisherError, match="retiredExports"):
            replacement.start()
        assert read_manifest(any_store, UFM, "a") == established[0]
        assert any_store.get(RECORD_KEY) == record_before
        assert publisher.can_flush()
        assert not publisher.fenced
        # The live publisher must still be able to save after refusal.
        publisher._exports["a"].dirty = True
        assert publisher.commit().succeeded
        assert read_manifest(any_store, UFM, "a").revision == established[0].revision + 1

    def test_reload_registration_wins_stale_takeover_cas(self, any_store, tmp_path, monkeypatch):
        original = self.classifier(tmp_path, "conf")
        expanded = self.classifier(tmp_path, "conf", "a")
        publisher = self.publisher(original, any_store)
        publisher.start()
        replacement = self.publisher(original, any_store)
        put = any_store.put_if_unchanged
        registrations = []

        def reload_before_takeover(key, expected, body, meta, **kwargs):
            if (
                key == RECORD_KEY
                and json.loads(body)["epoch"] > publisher.epoch
                and not registrations
            ):
                registrations.append(True)
                publisher.reconfigure(expanded)
            return put(key, expected, body, meta, **kwargs)

        monkeypatch.setattr(any_store, "put_if_unchanged", reload_before_takeover)
        with pytest.raises(PublisherError, match="retiredExports"):
            replacement.start()
        assert registrations == [True]
        record = PublisherRecord.from_body(any_store.get(RECORD_KEY)[0], RECORD_KEY)
        assert record.epoch == publisher.epoch
        assert set(record.exports) == {"conf", "a"}
        assert publisher.can_flush()
        publisher._exports["a"].dirty = True
        assert publisher.commit().succeeded
        assert read_manifest(any_store, UFM, "a").revision == 1

    def test_takeover_wins_reload_registration_cas(self, any_store, tmp_path, monkeypatch):
        original = self.classifier(tmp_path, "conf")
        expanded = self.classifier(tmp_path, "conf", "a")
        publisher = self.publisher(original, any_store)
        publisher.start()
        replacement = self.publisher(original, any_store)
        put = any_store.put_if_unchanged
        takeovers = []

        def takeover_before_registration(key, expected, body, meta, **kwargs):
            if key == RECORD_KEY:
                payload = json.loads(body)
                if (
                    payload["epoch"] == publisher.epoch
                    and "a" in payload.get("exports", [])
                    and not takeovers
                ):
                    takeovers.append(True)
                    replacement.start()
            return put(key, expected, body, meta, **kwargs)

        monkeypatch.setattr(any_store, "put_if_unchanged", takeover_before_registration)
        with pytest.raises(PublisherError):
            publisher.reconfigure(expanded)
        assert takeovers == [True]
        assert publisher.fenced
        assert set(publisher._exports) == {"conf"}
        assert not publisher.can_flush()
        assert replacement.can_flush()
        replacement._exports["conf"].dirty = True
        assert replacement.commit().succeeded
        assert read_manifest(any_store, UFM, "conf").epoch == replacement.epoch

    def test_takeover_retires_export_registered_after_manifest_snapshot(
        self, any_store, tmp_path, monkeypatch
    ):
        original = self.classifier(tmp_path, "conf")
        expanded = self.classifier(tmp_path, "conf", "a")
        publisher = self.publisher(original, any_store)
        publisher.start()
        retiring = replace(original, retired_exports=("a",))
        replacement = self.publisher(retiring, any_store)
        take_epoch = replacement._take_epoch
        pending = []

        def activate_after_manifest_snapshot(highest):
            # start() already enumerated omitted manifests. Add an export and
            # pause its first commit just after the live writer's fence check.
            publisher.reconfigure(expanded)
            state = publisher._exports["a"]
            state.dirty = True
            assert state.unconfirmed
            assert not publisher._check_fence()
            state.unconfirmed = False
            pending.append(state)
            return take_epoch(highest)

        monkeypatch.setattr(replacement, "_take_epoch", activate_after_manifest_snapshot)
        replacement.start()
        assert set(replacement._retired) == {"a"}
        # Resume the old commit after takeover. The refreshed omitted-manifest
        # stamp must reject this write even though its fence check passed.
        assert not publisher._commit_export(pending[0])
        assert publisher.fenced
        assert replacement.commit().succeeded
        retired = read_manifest(any_store, UFM, "a")
        assert retired.epoch == replacement.epoch
        assert retired.complete
        assert not retired.files
        assert not retired.provisional

    def test_quiescent_upgrade_accepts_retained_legacy_record(self, any_store, tmp_path):
        original = self.classifier(tmp_path, "conf")
        legacy = self.publisher(original, any_store)
        legacy.start()
        body, meta = any_store.get(RECORD_KEY)
        payload = json.loads(body)
        payload.pop("exports")
        legacy_body = json.dumps(payload).encode()
        any_store.put(
            RECORD_KEY,
            legacy_body,
            wire.build_meta(legacy_body, meta.handler, UFM_VERSION, WRITTEN_BY, identity=UFM),
        )

        # The upgrade hook has ended the old pods: no legacy writes overlap
        # takeover. Retaining their record must not require manual deletion.
        replacement = self.publisher(original, any_store)
        replacement.start()
        assert replacement.epoch > legacy.epoch
        assert replacement.can_flush()
        replacement._exports["conf"].dirty = True
        assert replacement.commit().succeeded
        assert read_manifest(any_store, UFM, "conf").epoch == replacement.epoch

    def test_failed_registration_does_not_activate_export(self, any_store, tmp_path, monkeypatch):
        original = self.classifier(tmp_path, "conf")
        publisher = self.publisher(original, any_store)
        publisher.start()
        record_before = any_store.get(RECORD_KEY)
        put = any_store.put_if_unchanged

        def fail_registration(key, expected, body, meta, **kwargs):
            if key == RECORD_KEY and "a" in json.loads(body).get("exports", []):
                raise ConnectionError("cannot register active exports")
            return put(key, expected, body, meta, **kwargs)

        monkeypatch.setattr(any_store, "put_if_unchanged", fail_registration)
        with pytest.raises(ConnectionError, match="cannot register"):
            publisher.reconfigure(self.classifier(tmp_path, "conf", "a"))
        restored = PublisherRecord.from_body(any_store.get(RECORD_KEY)[0], RECORD_KEY)
        previous = PublisherRecord.from_body(record_before[0], RECORD_KEY)
        assert restored.exports == previous.exports
        assert restored.epoch == previous.epoch
        assert restored.activation_id != previous.activation_id
        assert set(publisher._exports) == {"conf"}
        assert read_manifest(any_store, UFM, "a").provisional
        assert publisher.can_flush()
        self.publisher(original, any_store).start()

    @pytest.mark.parametrize("newer_epoch", [False, True])
    def test_cas_collision_never_marks_existing_manifest_provisional(
        self, any_store, tmp_path, monkeypatch, newer_epoch
    ):
        original = self.classifier(tmp_path, "conf")
        publisher = self.publisher(original, any_store)
        publisher.start()
        self.fail_second_add(publisher, monkeypatch)
        put = any_store.put_if_unchanged
        added_key = keys.manifest_key("fabric-a", "ufm", "a")
        raced = []

        def racing_put(key, expected, body, meta, **kwargs):
            if key == added_key and expected is None and not raced:
                payload = json.loads(body)
                payload.pop("provisional")
                payload["epoch"] += int(newer_epoch)
                other_body = json.dumps(payload).encode()
                other_meta = wire.build_meta(
                    other_body, meta.handler, UFM_VERSION, WRITTEN_BY, identity=UFM
                )
                assert put(key, None, other_body, other_meta)
                raced.append(any_store.get(key))
                return False
            return put(key, expected, body, meta, **kwargs)

        monkeypatch.setattr(any_store, "put_if_unchanged", racing_put)
        with pytest.raises(PublisherError if newer_epoch else wire.WireError):
            publisher.reconfigure(self.classifier(tmp_path, "conf", "a", "b"))
        assert not read_manifest(any_store, UFM, "a").provisional
        if newer_epoch:
            assert any_store.get(added_key) == raced[0]
        with pytest.raises(PublisherError, match="retiredExports"):
            self.publisher(original, any_store).start()

    @pytest.mark.parametrize(
        "change",
        [
            {"provisional": "true"},
            {"revision": 1},
            {"complete": True},
            {"deleted": ["a.conf"]},
            {"legacy_migrated": True},
            {"files": {"a.conf": {"hash": "abc", "size": 1, "mode": 420, "revision": 1}}},
        ],
    )
    def test_provisional_marker_cannot_hide_published_state(self, change):
        body = Manifest("fabric-a", "ufm", "a", 1, 0, "prefix:", WRITTEN_BY).to_body()
        payload = dict(json.loads(body), provisional=True)
        payload.update(change)
        with pytest.raises(PublisherError, match="provisional"):
            Manifest.from_body(json.dumps(payload).encode(), "manifest-key")


class TestPublisherRecordExports:
    def test_legacy_record_has_unknown_exports(self):
        record = PublisherRecord(1, "claimant", "pod", "start", "beat", WRITTEN_BY)
        assert "exports" not in json.loads(record.to_body())
        assert PublisherRecord.from_body(record.to_body(), RECORD_KEY).exports is None

    def test_known_exports_round_trip_and_empty_set_stays_known(self):
        for exports in ((), ("conf", "a")):
            record = PublisherRecord(1, "claimant", "pod", "start", "beat", WRITTEN_BY, exports)
            assert json.loads(record.to_body())["exports"] == list(exports)
            assert PublisherRecord.from_body(record.to_body(), RECORD_KEY).exports == exports

    @pytest.mark.parametrize("exports", ["conf", [""], [1], {}])
    def test_invalid_export_names_refuse_record(self, exports):
        body = json.loads(PublisherRecord(1, "c", "p", "s", "b", "w").to_body())
        body["exports"] = exports
        with pytest.raises(PublisherError, match="exports"):
            PublisherRecord.from_body(json.dumps(body).encode(), RECORD_KEY)


class TestUncertainActivation:
    @pytest.fixture
    def activation(self, any_store, tmp_path):
        original = TestPreparedReloadManifests.classifier(tmp_path, "conf")
        expanded = TestPreparedReloadManifests.classifier(tmp_path, "conf", "a")
        publisher = TestPreparedReloadManifests.publisher(original, any_store)
        publisher.start()
        return original, expanded, publisher

    @staticmethod
    def lose_activation_reply(store, monkeypatch, *, unreadable=False):
        put = store.put_if_unchanged
        get = store.get
        outage = {"unreadable": False, "saved": False}

        def uncertain_put(key, expected, body, meta, **kwargs):
            if (
                key == RECORD_KEY
                and "a" in json.loads(body).get("exports", [])
                and not outage["saved"]
            ):
                assert put(key, expected, body, meta, **kwargs)
                outage["saved"] = True
                outage["unreadable"] = unreadable
                raise ConnectionError("activation reply lost")
            return put(key, expected, body, meta, **kwargs)

        def uncertain_get(key):
            if key == RECORD_KEY and outage["unreadable"]:
                raise ConnectionError("activation readback unavailable")
            return get(key)

        monkeypatch.setattr(store, "put_if_unchanged", uncertain_put)
        monkeypatch.setattr(store, "get", uncertain_get)
        return outage

    @pytest.mark.parametrize(
        "operation", ["commit", "heartbeat", "can_flush", "reconfigure", "_activate_exports"]
    )
    def test_pending_activation_blocks_writes(self, any_store, activation, monkeypatch, operation):
        original, expanded, publisher = activation
        outage = self.lose_activation_reply(any_store, monkeypatch, unreadable=True)
        with pytest.raises(ConnectionError):
            publisher.reconfigure(expanded)
        writes = []
        monkeypatch.setattr(
            any_store, "put_if_unchanged", lambda *args, **kwargs: writes.append(args)
        )
        call = getattr(publisher, operation)
        if operation in ("commit", "heartbeat"):
            assert isinstance(call().failures[0], ConnectionError)
        else:
            args = {"reconfigure": (original,), "_activate_exports": ({"other"},)}
            with pytest.raises(ConnectionError):
                call(*args.get(operation, ()))
        assert outage["unreadable"]
        assert publisher._pending_activation_restore
        assert not writes

    def test_unexpected_same_epoch_fences(self, any_store, activation, monkeypatch):
        _, expanded, publisher = activation
        outage = self.lose_activation_reply(any_store, monkeypatch, unreadable=True)
        with pytest.raises(ConnectionError):
            publisher.reconfigure(expanded)
        outage["unreadable"] = False
        stored = any_store.get(RECORD_KEY)
        changed = replace(PublisherRecord.from_body(stored[0], RECORD_KEY), pod_uid="other")
        assert publisher._put_control(RECORD_KEY, stored, changed.to_body(), stored[1].handler)
        fenced = []
        publisher._on_fenced = lambda epoch, uid: fenced.append((epoch, uid))
        with pytest.raises(PublisherError, match="unexpectedly"):
            publisher.reconcile_activation()
        assert publisher.fenced
        assert fenced == [(changed.epoch, "other")]

    def test_saved_registration_with_lost_reply_completes(self, any_store, activation, monkeypatch):
        _original, expanded, publisher = activation
        self.lose_activation_reply(any_store, monkeypatch)
        publisher.reconfigure(expanded)
        assert set(publisher._exports) == {"conf", "a"}
        record = PublisherRecord.from_body(any_store.get(RECORD_KEY)[0], RECORD_KEY)
        assert set(record.exports) == {"conf", "a"}
        assert publisher._pending_activation_restore is None
        publisher._exports["a"].dirty = True
        assert publisher.commit().succeeded
        assert not read_manifest(any_store, UFM, "a").provisional

    def test_unavailable_readback_is_undone_before_restart(
        self, any_store, activation, monkeypatch
    ):
        original, expanded, publisher = activation
        outage = self.lose_activation_reply(any_store, monkeypatch, unreadable=True)
        with pytest.raises(ConnectionError):
            publisher.reconfigure(expanded)
        assert publisher._pending_activation_restore is not None
        assert set(publisher._exports) == {"conf"}
        outage["unreadable"] = False
        publisher.reconcile_activation()
        record = PublisherRecord.from_body(any_store.get(RECORD_KEY)[0], RECORD_KEY)
        assert record.exports == ("conf",)
        assert publisher._pending_activation_restore is None
        assert read_manifest(any_store, UFM, "a").provisional
        TestPreparedReloadManifests.publisher(original, any_store).start()

    def test_undo_with_lost_reply_is_confirmed(self, any_store, activation, monkeypatch):
        _original, expanded, publisher = activation
        outage = self.lose_activation_reply(any_store, monkeypatch, unreadable=True)
        with pytest.raises(ConnectionError):
            publisher.reconfigure(expanded)
        outage["unreadable"] = False
        put = any_store.put_if_unchanged
        lost_undo = []

        def lose_undo_reply(key, expected, body, meta, **kwargs):
            if key == RECORD_KEY and json.loads(body).get("exports") == ["conf"] and not lost_undo:
                assert put(key, expected, body, meta, **kwargs)
                lost_undo.append(True)
                raise ConnectionError("undo reply lost")
            return put(key, expected, body, meta, **kwargs)

        monkeypatch.setattr(any_store, "put_if_unchanged", lose_undo_reply)
        publisher.reconcile_activation()
        assert lost_undo == [True]
        assert publisher._pending_activation_restore is None
        assert PublisherRecord.from_body(any_store.get(RECORD_KEY)[0], RECORD_KEY).exports == (
            "conf",
        )

    def test_newer_publisher_is_preserved_during_reconciliation(
        self, any_store, activation, monkeypatch
    ):
        _original, expanded, publisher = activation
        outage = self.lose_activation_reply(any_store, monkeypatch, unreadable=True)
        with pytest.raises(ConnectionError):
            publisher.reconfigure(expanded)
        outage["unreadable"] = False
        replacement = TestPreparedReloadManifests.publisher(expanded, any_store)
        replacement.start()
        newer = any_store.get(RECORD_KEY)
        with pytest.raises(PublisherError):
            publisher.reconcile_activation()
        assert publisher.fenced
        assert any_store.get(RECORD_KEY) == newer
        assert replacement.can_flush()

    def test_lost_heartbeat_then_failed_removal_recovers(self, any_store, activation, monkeypatch):
        original, expanded, publisher = activation
        publisher.reconfigure(expanded)
        put = any_store.put_if_unchanged
        faults = ["lost", "refused"]

        def faulty(key, *args, **kwargs):
            if key == RECORD_KEY and faults:
                if faults.pop(0) == "lost":
                    assert put(key, *args, **kwargs)
                raise ConnectionError("uncertain write")
            return put(key, *args, **kwargs)

        monkeypatch.setattr(any_store, "put_if_unchanged", faulty)
        monkeypatch.setattr(wire, "utcnow_iso", lambda: "2026-12-29T09:00:00Z")
        assert not publisher.heartbeat().succeeded
        retiring = replace(original, retired_exports=("a",))
        with pytest.raises(ConnectionError):
            publisher.reconfigure(retiring)
        assert not faults
        assert publisher.heartbeat().succeeded
        assert publisher.can_flush()
        publisher.reconfigure(retiring)
        assert PublisherRecord.from_body(any_store.get(RECORD_KEY)[0], RECORD_KEY).exports == (
            "conf",
        )

    def test_unexpected_same_epoch_record_is_not_overwritten(
        self, any_store, activation, monkeypatch
    ):
        _original, expanded, publisher = activation
        outage = self.lose_activation_reply(any_store, monkeypatch, unreadable=True)
        with pytest.raises(ConnectionError):
            publisher.reconfigure(expanded)
        outage["unreadable"] = False
        body, meta = any_store.get(RECORD_KEY)
        unexpected = replace(PublisherRecord.from_body(body, RECORD_KEY), pod_uid="another-pod")
        other_body = unexpected.to_body()
        any_store.put(
            RECORD_KEY,
            other_body,
            wire.build_meta(other_body, meta.handler, UFM_VERSION, WRITTEN_BY, identity=UFM),
        )
        saved = any_store.get(RECORD_KEY)
        with pytest.raises(PublisherError):
            publisher.reconcile_activation()
        assert any_store.get(RECORD_KEY) == saved

    def test_rollback_nonce_rejects_delayed_original_registration(
        self, any_store, activation, monkeypatch
    ):
        original, expanded, publisher = activation
        put = any_store.put_if_unchanged
        delayed = []

        def delay_registration(key, expected, body, meta, **kwargs):
            if key == RECORD_KEY and "a" in json.loads(body).get("exports", []):
                delayed.append((key, expected, body, meta, kwargs))
                raise ConnectionError("registration delivery is delayed")
            return put(key, expected, body, meta, **kwargs)

        monkeypatch.setattr(any_store, "put_if_unchanged", delay_registration)
        with pytest.raises(ConnectionError, match="delayed"):
            publisher.reconfigure(expanded)
        assert len(delayed) == 1
        key, expected, body, meta, kwargs = delayed[0]
        assert not put(key, expected, body, meta, **kwargs)
        assert PublisherRecord.from_body(any_store.get(RECORD_KEY)[0], RECORD_KEY).exports == (
            "conf",
        )
        assert publisher._pending_activation_restore is None
        TestPreparedReloadManifests.publisher(original, any_store).start()
