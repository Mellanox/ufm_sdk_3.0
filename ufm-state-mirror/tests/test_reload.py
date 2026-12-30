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

"""Classifier reload while the sidecar runs: add, remove and a refused change.

Every test that takes ``any_store`` runs against the Redis store (with the fake
Redis) and against the ConfigMap store (with the fake API).
"""

import json

import pytest
import yaml

from state_mirror import keys, restore, wire
from state_mirror import mirror as mirror_mod
from state_mirror.classifier import VIEW_ROOTS_ENV, Classifier, ClassifierError
from state_mirror.handlers.base import MirrorResult
from state_mirror.health import HealthState, handle_request, render_metrics
from state_mirror.mirror import Mirror
from state_mirror.publisher import Publisher, read_manifest
from state_mirror.reload import ClassifierFile, WatchUnavailable
from state_mirror.watcher import ObserverSetup

UFM_VERSION = "7.0.1"
WRITTEN_BY = "state-mirror:test"
UFM = wire.Identity("fabric-a", "ufm")
PREFIX = "ufm:fabric-a:owner:ufm:"


def _export(root, name, members):
    return {
        "name": name,
        "root": str(root / name),
        "sharedRoot": f"/opt/ufm/files/{name}",
        "members": members,
    }


def _doc(root, exports, **overrides):
    doc = {
        "schemaVersion": 2,
        "deploymentId": "fabric-a",
        "owner": "ufm",
        "exports": exports,
    }
    doc.update(overrides)
    return doc


BLOB_A = {"path": "a.conf", "handler": "blob"}
BLOB_B = {"path": "b.conf", "handler": "blob"}
TREE = {"path": "tree", "handler": "directory", "recursive": True}


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class Sidecar:
    """A running publisher that reads its classifier from a file."""

    def __init__(self, root, store, doc):
        self.root = root
        self.store = store
        self.path = root / "state_mirror.yaml"
        self.write(doc)
        self.state = HealthState(allow_poll_only=True)
        self.clock = Clock()
        self.file, classifier = ClassifierFile.load(str(self.path))
        self.publisher = None
        if classifier.exports or classifier.identity is not None:
            self.publisher = Publisher(
                classifier,
                store,
                ufm_version=UFM_VERSION,
                written_by=WRITTEN_BY,
                delete_grace_s=0.0,
                on_fenced=lambda _epoch, _pod: self.state.mark_publisher_fenced(),
                on_revision=self.state.set_export_revision,
                monotonic=self.clock,
            )
        self.mirror = Mirror(
            classifier,
            store,
            UFM_VERSION,
            WRITTEN_BY,
            state=self.state,
            publisher=self.publisher,
            classifier_file=self.file,
            reload_check_interval_s=0.0,
        )
        # No watchdog threads in these tests; one test below arms a real observer.
        self.mirror._arm = lambda _resolver, _handler: None

    def start(self):
        assert self.mirror._start_publisher()
        result = self.mirror.full_scan()
        assert result.succeeded, result.failures
        self.state.mark_initial_reconcile(True)
        return self

    def write(self, doc):
        text = doc if isinstance(doc, str) else yaml.safe_dump(doc)
        self.path.write_text(text)

    def reload(self, doc):
        self.write(doc)
        return self.mirror.check_classifier()

    def files(self, export):
        manifest = read_manifest(self.store, UFM, export)
        return None if manifest is None else sorted(manifest.files)

    def ready(self):
        return handle_request("/ready", self.state)[0]

    def metric(self, name):
        for line in render_metrics(self.state).splitlines():
            if line.startswith(name + " "):
                return int(line.split()[1])
        raise AssertionError(f"{name} is not in /metrics")


@pytest.fixture
def tree(tmp_path):
    (tmp_path / "conf" / "tree").mkdir(parents=True)
    (tmp_path / "conf" / "a.conf").write_bytes(b"one")
    (tmp_path / "conf" / "b.conf").write_bytes(b"two")
    (tmp_path / "conf" / "tree" / "x").write_bytes(b"xx")
    (tmp_path / "certs").mkdir()
    (tmp_path / "certs" / "web.crt").write_bytes(b"cert")
    return tmp_path


CERT = {"path": "web.crt", "handler": "blob"}


class TestAdd:
    def test_new_member_is_published_without_a_restart(self, any_store, tree):
        sidecar = Sidecar(tree, any_store, _doc(tree, [_export(tree, "conf", [BLOB_A])])).start()
        epoch = sidecar.publisher.epoch
        assert sidecar.files("conf") == ["a.conf"]

        assert sidecar.reload(_doc(tree, [_export(tree, "conf", [BLOB_A, BLOB_B, TREE])]))

        assert sidecar.files("conf") == ["a.conf", "b.conf", "tree/x"]
        body, meta = any_store.get(PREFIX + "conf:b.conf")
        assert body == b"two"
        assert meta.epoch == epoch
        # Same publisher, same epoch: nothing was restarted.
        assert sidecar.publisher.epoch == epoch
        assert sidecar.ready() == 200
        assert sidecar.metric("state_mirror_classifier_reloads_total") == 1
        assert sidecar.metric("state_mirror_classifier_reload_failed") == 0

    def test_new_export_gets_a_manifest_with_the_current_epoch(self, any_store, tree):
        sidecar = Sidecar(tree, any_store, _doc(tree, [_export(tree, "conf", [BLOB_A])])).start()

        assert sidecar.reload(
            _doc(tree, [_export(tree, "conf", [BLOB_A]), _export(tree, "certs", [CERT])])
        )

        manifest = read_manifest(any_store, UFM, "certs")
        assert sorted(manifest.files) == ["web.crt"]
        assert manifest.epoch == sidecar.publisher.epoch
        assert any_store.get(PREFIX + "certs:web.crt")[0] == b"cert"
        assert 'state_mirror_export_revision{export="certs"}' in render_metrics(sidecar.state)

    def test_later_change_of_an_added_file_is_published(self, any_store, tree):
        sidecar = Sidecar(tree, any_store, _doc(tree, [_export(tree, "conf", [BLOB_A])])).start()
        sidecar.reload(_doc(tree, [_export(tree, "conf", [BLOB_A, BLOB_B])]))

        (tree / "conf" / "b.conf").write_bytes(b"two, changed")
        entry = sidecar.mirror._resolver.resolve(str(tree / "conf" / "b.conf"))
        sidecar.mirror._mark_dirty(entry)
        sidecar.mirror.drain_once(now=0.0, rate_limited=False)

        assert any_store.get(PREFIX + "conf:b.conf")[0] == b"two, changed"

    def _delete(self, sidecar, path):
        """Remove a local file as the watcher would report it."""
        path.unlink()
        sidecar.mirror._mark_delete(sidecar.mirror._resolver.resolve(str(path)), str(path))
        sidecar.mirror.drain_once(now=0.0, rate_limited=False)

    def test_delete_of_a_member_added_by_a_reload_is_recorded(self, any_store, tree):
        sidecar = Sidecar(tree, any_store, _doc(tree, [_export(tree, "conf", [BLOB_A])])).start()
        added = dict(BLOB_B, baseline="empty")
        doc = _doc(tree, [_export(tree, "conf", [BLOB_A, added])])
        assert sidecar.reload(doc)

        self._delete(sidecar, tree / "conf" / "b.conf")

        assert read_manifest(any_store, UFM, "conf").deleted == ("b.conf",)
        assert restore.run(Classifier.from_dict(doc), any_store, UFM_VERSION) == 0
        assert not (tree / "conf" / "b.conf").exists()

    def test_delete_in_an_export_added_by_a_reload_is_recorded(self, any_store, tree):
        sidecar = Sidecar(tree, any_store, _doc(tree, [_export(tree, "conf", [BLOB_A])])).start()
        cert = dict(CERT, baseline="empty")
        doc = _doc(tree, [_export(tree, "conf", [BLOB_A]), _export(tree, "certs", [cert])])
        assert sidecar.reload(doc)

        self._delete(sidecar, tree / "certs" / "web.crt")

        assert read_manifest(any_store, UFM, "certs").deleted == ("web.crt",)
        assert restore.run(Classifier.from_dict(doc), any_store, UFM_VERSION) == 0
        assert not (tree / "certs" / "web.crt").exists()

    def test_export_added_again_keeps_its_recorded_deletes(self, any_store, tree):
        cert = dict(CERT, baseline="empty")
        both = _doc(tree, [_export(tree, "conf", [BLOB_A]), _export(tree, "certs", [cert])])
        first = Sidecar(tree, any_store, both).start()
        self._delete(first, tree / "certs" / "web.crt")

        # Explicitly retire the live export, even though its current file list
        # is empty; a reload then adds it back with its recorded deletes.
        second = Sidecar(
            tree,
            any_store,
            _doc(tree, [_export(tree, "conf", [BLOB_A])], retiredExports=["certs"]),
        ).start()
        assert second.reload(both)

        assert read_manifest(any_store, UFM, "certs").deleted == ("web.crt",)

    def test_record_of_a_removed_member_leaves_the_manifest(self, any_store, tree):
        added = dict(BLOB_B, baseline="empty")
        doc = _doc(tree, [_export(tree, "conf", [BLOB_A, added])])
        sidecar = Sidecar(tree, any_store, doc).start()
        self._delete(sidecar, tree / "conf" / "b.conf")
        assert read_manifest(any_store, UFM, "conf").deleted == ("b.conf",)

        assert sidecar.reload(_doc(tree, [_export(tree, "conf", [BLOB_A])]))

        assert read_manifest(any_store, UFM, "conf").deleted == ()

    def test_unchanged_entry_keeps_its_handler(self, any_store, tree):
        sidecar = Sidecar(tree, any_store, _doc(tree, [_export(tree, "conf", [BLOB_A])])).start()
        before = sidecar.mirror._handlers[0]

        sidecar.reload(_doc(tree, [_export(tree, "conf", [BLOB_A, BLOB_B])]))

        assert sidecar.mirror._handlers[0] is before
        assert len(sidecar.mirror._handlers) == 2


IMPORT = {
    "name": "pdr",
    "from": "plugin:pdr/pdr",
    "destination": "/opt/ufm/shared/pdr",
    "required": False,
}
RECORD_KEY = keys.publisher_key("fabric-a", "ufm")


def _epoch(store, export):
    return read_manifest(store, UFM, export).epoch


class TestRemovedTogetherWithAPodRestart:
    """The classifier changed while no sidecar was running to see it."""

    @pytest.fixture(autouse=True)
    def _view_roots(self, monkeypatch):
        monkeypatch.setenv(VIEW_ROOTS_ENV, "/opt/ufm/shared")

    def test_removed_member_leaves_the_manifest_and_keeps_its_body(self, any_store, tree):
        Sidecar(
            tree, any_store, _doc(tree, [_export(tree, "conf", [BLOB_A, BLOB_B, TREE])])
        ).start()
        revision = read_manifest(any_store, UFM, "conf").revision

        new = Sidecar(tree, any_store, _doc(tree, [_export(tree, "conf", [BLOB_A])])).start()

        manifest = read_manifest(any_store, UFM, "conf")
        assert sorted(manifest.files) == ["a.conf"]
        assert manifest.revision == revision + 1
        new.clock.now += 3600
        new.mirror.full_scan()
        assert any_store.get(PREFIX + "conf:b.conf")[0] == b"two"
        assert any_store.get(PREFIX + "conf:tree/x")[0] == b"xx"

    def test_unchanged_members_cause_no_manifest_write(self, any_store, tree):
        doc = _doc(tree, [_export(tree, "conf", [BLOB_A, TREE])])
        Sidecar(tree, any_store, doc).start()
        revision = read_manifest(any_store, UFM, "conf").revision

        Sidecar(tree, any_store, doc).start()

        assert read_manifest(any_store, UFM, "conf").revision == revision

    def test_removed_export_is_written_with_an_epoch_above_its_own(self, any_store, tree):
        """The publisher record is lost, and the removed export has the highest epoch."""
        both = _doc(tree, [_export(tree, "conf", [BLOB_A]), _export(tree, "certs", [CERT])])
        for _pod in range(3):
            Sidecar(tree, any_store, both).start()
        assert _epoch(any_store, "certs") == 3
        # ``conf`` is left behind at a lower epoch, as after a restore of old data.
        key = keys.manifest_key("fabric-a", "ufm", "conf")
        body, meta = any_store.get(key)
        old = json.loads(body)
        old["epoch"] = 1
        again = json.dumps(old, sort_keys=True, separators=(",", ":")).encode()
        any_store.put(
            key, again, wire.build_meta(again, meta.handler, UFM_VERSION, "t", identity=UFM)
        )
        any_store.delete(RECORD_KEY)

        Sidecar(
            tree, any_store, _doc(tree, [_export(tree, "conf", [BLOB_A])], retiredExports=["certs"])
        ).start()

        assert read_manifest(any_store, UFM, "certs").files == {}
        assert _epoch(any_store, "certs") > 3

    def test_last_export_removed_is_emptied_by_a_sidecar_that_only_imports(self, any_store, tree):
        Sidecar(tree, any_store, _doc(tree, [_export(tree, "conf", [BLOB_A, TREE])])).start()

        new = Sidecar(
            tree, any_store, _doc(tree, [], imports=[IMPORT], retiredExports=["conf"])
        ).start()

        assert read_manifest(any_store, UFM, "conf").files == {}
        assert any_store.get(PREFIX + "conf:a.conf")[0] == b"one"
        assert new.ready() == 200
        # It does not keep the publisher record alive after that.
        beat = any_store.get(RECORD_KEY)[0]
        new.mirror.full_scan()
        assert any_store.get(RECORD_KEY)[0] == beat

    def test_sidecar_that_only_imports_takes_no_epoch_when_nothing_is_left(self, any_store, tree):
        first = Sidecar(tree, any_store, _doc(tree, [], imports=[IMPORT])).start()
        second = Sidecar(tree, any_store, _doc(tree, [], imports=[IMPORT])).start()

        assert any_store.get(RECORD_KEY) is None
        first.mirror.full_scan()
        second.mirror.full_scan()
        assert (first.ready(), second.ready()) == (200, 200)
        assert not first.publisher.fenced
        assert not second.publisher.fenced

    def test_two_sidecars_that_only_import_do_not_fence_each_other(self, any_store, tree):
        """Both start while the manifest of the removed export still lists files."""
        Sidecar(
            tree, any_store, _doc(tree, [_export(tree, "conf", [BLOB_A])], retiredExports=["certs"])
        ).start()
        doc = _doc(tree, [], imports=[IMPORT], retiredExports=["conf"])
        first = Sidecar(tree, any_store, doc)
        second = Sidecar(tree, any_store, doc)
        assert first.mirror._start_publisher()
        assert second.mirror._start_publisher()

        first.mirror.full_scan()
        second.mirror.full_scan()
        first.mirror.full_scan()

        assert read_manifest(any_store, UFM, "conf").files == {}
        assert not first.publisher.fenced
        assert not second.publisher.fenced

    def test_pod_being_replaced_cannot_fill_an_empty_manifest_of_a_removed_export(
        self, any_store, tree
    ):
        """Its manifest lists nothing yet, so there is nothing to take out of it."""
        both = _doc(tree, [_export(tree, "conf", [BLOB_A]), _export(tree, "certs", [CERT])])
        old = Sidecar(tree, any_store, both)
        assert old.mirror._start_publisher()
        assert read_manifest(any_store, UFM, "certs").files == {}

        Sidecar(
            tree, any_store, _doc(tree, [_export(tree, "conf", [BLOB_A])], retiredExports=["certs"])
        ).start()
        old.mirror.full_scan()

        assert old.publisher.fenced
        assert read_manifest(any_store, UFM, "certs").files == {}
        assert _epoch(any_store, "certs") == _epoch(any_store, "conf")

    def test_pod_being_replaced_cannot_fill_an_empty_manifest_after_the_last_export_went(
        self, any_store, tree
    ):
        old = Sidecar(
            tree, any_store, _doc(tree, [_export(tree, "conf", [BLOB_A])], retiredExports=["certs"])
        )
        assert old.mirror._start_publisher()
        assert read_manifest(any_store, UFM, "conf").files == {}

        new = Sidecar(
            tree, any_store, _doc(tree, [], imports=[IMPORT], retiredExports=["conf"])
        ).start()
        old.mirror.full_scan()

        assert old.publisher.fenced
        assert read_manifest(any_store, UFM, "conf").files == {}
        assert new.ready() == 200

    def test_sidecar_that_only_imports_still_needs_a_restart_to_publish(self, any_store, tree):
        sidecar = Sidecar(tree, any_store, _doc(tree, [], imports=[IMPORT])).start()

        assert not sidecar.reload(_doc(tree, [_export(tree, "conf", [BLOB_A])], imports=[IMPORT]))

        assert read_manifest(any_store, UFM, "conf") is None


class TestExportAddedWhileThePodIsReplaced:
    """A replacement pod holds the publisher record and does not have the new export."""

    def test_export_is_not_added_by_the_old_pod(self, any_store, tree):
        doc = _doc(tree, [_export(tree, "conf", [BLOB_A])])
        old = Sidecar(tree, any_store, doc).start()
        Sidecar(tree, any_store, doc).start()

        old.reload(_doc(tree, [_export(tree, "conf", [BLOB_A]), _export(tree, "certs", [CERT])]))
        old.mirror.full_scan()

        assert old.publisher.fenced
        assert read_manifest(any_store, UFM, "certs") is None
        assert any_store.get(PREFIX + "certs:web.crt") is None

    def test_export_added_just_before_the_replacement_is_not_committed(self, any_store, tree):
        doc = _doc(tree, [_export(tree, "conf", [BLOB_A])], retiredExports=["certs"])
        old = Sidecar(tree, any_store, dict(doc, retiredExports=["certs"])).start()
        with_certs = Classifier.from_dict(
            _doc(tree, [_export(tree, "conf", [BLOB_A]), _export(tree, "certs", [CERT])])
        )
        old.mirror.reload(with_certs)
        Sidecar(tree, any_store, dict(doc, retiredExports=["certs"])).start()

        old.mirror.full_scan()

        assert old.publisher.fenced
        assert read_manifest(any_store, UFM, "certs").files == {}


class TestChangedMember:
    """A reload changes a member that stays in the export."""

    def test_listing_stays_while_the_member_cannot_be_published_again(
        self, any_store, tree, monkeypatch
    ):
        """Only ``rateLimitMs`` changes, and the scan after the reload fails."""
        sidecar = Sidecar(tree, any_store, _doc(tree, [_export(tree, "conf", [BLOB_A, TREE])]))
        sidecar.start()
        slower = dict(BLOB_A, rateLimitMs=500)
        write = sidecar.mirror._mirror_handler

        def fail_blob(handler):
            if not handler.entry.is_directory:
                return MirrorResult(failures=(ConnectionError("backend down"),))
            return write(handler)

        monkeypatch.setattr(sidecar.mirror, "_mirror_handler", fail_blob)
        sidecar.reload(_doc(tree, [_export(tree, "conf", [slower, TREE])]))
        assert not sidecar.mirror.full_scan().succeeded

        assert sidecar.files("conf") == ["a.conf", "tree/x"]
        # A pod that restarts now still gets the saved file.
        (tree / "conf" / "a.conf").unlink()
        classifier = Classifier.from_dict(_doc(tree, [_export(tree, "conf", [slower, TREE])]))
        assert restore.run(classifier, any_store, UFM_VERSION) == 0
        assert (tree / "conf" / "a.conf").read_bytes() == b"one"

        monkeypatch.setattr(sidecar.mirror, "_mirror_handler", write)
        assert sidecar.mirror.full_scan().succeeded
        assert sidecar.files("conf") == ["a.conf", "tree/x"]

    def test_files_a_changed_member_no_longer_has_leave_after_it_is_published(
        self, any_store, tree
    ):
        """The tree stops being recursive: its children in subdirectories go."""
        (tree / "conf" / "tree" / "sub").mkdir()
        (tree / "conf" / "tree" / "sub" / "y").write_bytes(b"yy")
        sidecar = Sidecar(tree, any_store, _doc(tree, [_export(tree, "conf", [TREE])])).start()
        assert sidecar.files("conf") == ["tree/sub/y", "tree/x"]

        flat = {"path": "tree", "handler": "directory"}
        assert sidecar.reload(_doc(tree, [_export(tree, "conf", [flat])]))

        assert sidecar.files("conf") == ["tree/x"]
        assert any_store.get(PREFIX + "conf:tree/sub/y")[0] == b"yy"

    def test_member_that_moves_and_keeps_its_key_needs_a_pod_restart(self, any_store, tree):
        """The new path already holds an image default."""
        keyed = {"path": "a.conf", "handler": "blob", "key": "a.conf"}
        moved = {"path": "b.conf", "handler": "blob", "key": "a.conf"}
        sidecar = Sidecar(tree, any_store, _doc(tree, [_export(tree, "conf", [keyed])])).start()
        (tree / "conf" / "b.conf").write_bytes(b"image default")

        assert not sidecar.reload(_doc(tree, [_export(tree, "conf", [moved])]))
        sidecar.mirror.full_scan()

        assert any_store.get(PREFIX + "conf:a.conf")[0] == b"one"
        assert sidecar.files("conf") == ["a.conf"]
        assert sidecar.metric("state_mirror_classifier_reload_failed") == 1

    def test_directory_that_moves_and_keeps_its_key_needs_a_pod_restart(self, any_store, tree):
        keyed = {"path": "tree", "handler": "directory", "key": "tree/"}
        moved = {"path": "other", "handler": "directory", "key": "tree/"}
        sidecar = Sidecar(tree, any_store, _doc(tree, [_export(tree, "conf", [keyed])])).start()
        (tree / "conf" / "other").mkdir()

        assert not sidecar.reload(_doc(tree, [_export(tree, "conf", [moved])]))

        assert sidecar.files("conf") == ["tree/x"]


class TestRemove:
    def test_removed_member_leaves_the_manifest_and_keeps_its_body(self, any_store, tree):
        sidecar = Sidecar(
            tree, any_store, _doc(tree, [_export(tree, "conf", [BLOB_A, BLOB_B, TREE])])
        ).start()
        revision = read_manifest(any_store, UFM, "conf").revision

        assert sidecar.reload(_doc(tree, [_export(tree, "conf", [BLOB_A])]))

        manifest = read_manifest(any_store, UFM, "conf")
        assert sorted(manifest.files) == ["a.conf"]
        assert manifest.revision == revision + 1
        # A classifier change never deletes stored state.
        sidecar.clock.now += 3600
        sidecar.mirror.full_scan()
        assert any_store.get(PREFIX + "conf:b.conf")[0] == b"two"
        assert any_store.get(PREFIX + "conf:tree/x")[0] == b"xx"

    def test_removed_member_is_not_published_any_more(self, any_store, tree):
        sidecar = Sidecar(tree, any_store, _doc(tree, [_export(tree, "conf", [BLOB_A, BLOB_B])]))
        sidecar.start()
        sidecar.reload(_doc(tree, [_export(tree, "conf", [BLOB_A])]))

        (tree / "conf" / "b.conf").write_bytes(b"written after the removal")
        assert sidecar.mirror._resolver.resolve(str(tree / "conf" / "b.conf")) is None
        sidecar.mirror.full_scan()

        assert any_store.get(PREFIX + "conf:b.conf")[0] == b"two"
        assert sidecar.files("conf") == ["a.conf"]

    def test_removed_export_gets_an_empty_manifest(self, any_store, tree):
        sidecar = Sidecar(
            tree,
            any_store,
            _doc(tree, [_export(tree, "conf", [BLOB_A]), _export(tree, "certs", [CERT])]),
        ).start()

        assert sidecar.reload(
            _doc(tree, [_export(tree, "conf", [BLOB_A])], retiredExports=["certs"])
        )

        assert sidecar.files("certs") == []
        assert sidecar.files("conf") == ["a.conf"]
        assert any_store.get(PREFIX + "certs:web.crt")[0] == b"cert"
        assert 'export="certs"' not in render_metrics(sidecar.state)
        assert sidecar.publisher._retired == {}

    def test_shutdown_fails_if_removed_export_still_lists_files(self, any_store, tree, monkeypatch):
        conf = _export(tree, "conf", [BLOB_A])
        certs = _export(tree, "certs", [CERT])
        sidecar = Sidecar(tree, any_store, _doc(tree, [conf, certs])).start()
        write = any_store.put_if_unchanged

        def refuse_retirement(key, *args, **kwargs):
            if key == keys.manifest_key("fabric-a", "ufm", "certs"):
                return False
            return write(key, *args, **kwargs)

        monkeypatch.setattr(any_store, "put_if_unchanged", refuse_retirement)
        assert sidecar.reload(_doc(tree, [conf], retiredExports=["certs"]))
        assert not sidecar.mirror._final_scan()
        assert sidecar.files("certs") == ["web.crt"]

    def test_export_added_again_is_published_again(self, any_store, tree):
        both = _doc(tree, [_export(tree, "conf", [BLOB_A]), _export(tree, "certs", [CERT])])
        sidecar = Sidecar(tree, any_store, both).start()
        sidecar.reload(_doc(tree, [_export(tree, "conf", [BLOB_A])], retiredExports=["certs"]))

        assert sidecar.reload(both)

        assert sidecar.files("certs") == ["web.crt"]

    def test_export_removed_with_a_restart_gets_an_empty_manifest(self, any_store, tree):
        Sidecar(
            tree,
            any_store,
            _doc(tree, [_export(tree, "conf", [BLOB_A]), _export(tree, "certs", [CERT])]),
        ).start()

        restarted = Sidecar(
            tree, any_store, _doc(tree, [_export(tree, "conf", [BLOB_A])], retiredExports=["certs"])
        ).start()

        manifest = read_manifest(any_store, UFM, "certs")
        assert manifest.files == {}
        assert manifest.epoch == restarted.publisher.epoch
        assert any_store.get(PREFIX + "certs:web.crt")[0] == b"cert"
        assert restarted.files("conf") == ["a.conf"]

    def test_changed_member_is_listed_again_in_the_same_manifest_write(self, any_store, tree):
        sidecar = Sidecar(tree, any_store, _doc(tree, [_export(tree, "conf", [BLOB_A])])).start()
        revision = read_manifest(any_store, UFM, "conf").revision
        changed = dict(BLOB_A, key="renamed")

        assert sidecar.reload(_doc(tree, [_export(tree, "conf", [changed])]))

        manifest = read_manifest(any_store, UFM, "conf")
        assert manifest.revision == revision + 1
        assert manifest.files["a.conf"].key == PREFIX + "conf:renamed"
        assert any_store.get(PREFIX + "conf:renamed")[0] == b"one"


class TestRefused:
    def _running(self, store, tree):
        return Sidecar(tree, store, _doc(tree, [_export(tree, "conf", [BLOB_A])])).start()

    def _assert_previous_classifier_in_use(self, sidecar, tree):
        assert sidecar.ready() == 200
        assert sidecar.metric("state_mirror_ready") == 1
        assert sidecar.metric("state_mirror_classifier_reload_failed") == 1
        assert sidecar.metric("state_mirror_classifier_reloads_total") == 0
        (tree / "conf" / "a.conf").write_bytes(b"one, changed")
        sidecar.mirror.full_scan()
        assert sidecar.store.get(PREFIX + "conf:a.conf")[0] == b"one, changed"
        assert sidecar.files("conf") == ["a.conf"]

    @pytest.mark.parametrize(
        "bad",
        [
            "exports: [unclosed",
            yaml.safe_dump({"schemaVersion": 2, "exports": []}),
            yaml.safe_dump(
                {"schemaVersion": 2, "deploymentId": "fabric-a", "owner": {"type": "x"}}
            ),
            "",
        ],
        ids=["not-yaml", "no-deployment", "bad-owner", "empty"],
    )
    def test_invalid_classifier_keeps_the_previous_one(self, any_store, tree, bad, caplog):
        sidecar = self._running(any_store, tree)

        assert not sidecar.reload(bad)

        assert "classifier change refused" in caplog.text
        assert sidecar.metric("state_mirror_classifier_reload_failures_total") == 1
        self._assert_previous_classifier_in_use(sidecar, tree)

    def test_one_bad_file_is_counted_and_logged_once(self, any_store, tree, caplog):
        sidecar = self._running(any_store, tree)
        sidecar.reload("exports: [unclosed")
        caplog.clear()

        for _ in range(5):
            assert not sidecar.mirror.check_classifier()

        assert sidecar.metric("state_mirror_classifier_reload_failures_total") == 1
        assert "refused" not in caplog.text

    def test_a_second_bad_file_is_counted_again(self, any_store, tree):
        sidecar = self._running(any_store, tree)
        sidecar.reload("exports: [unclosed")
        sidecar.reload("exports: [still unclosed")
        assert sidecar.metric("state_mirror_classifier_reload_failures_total") == 2

    def test_fixed_file_is_applied_and_clears_the_failure(self, any_store, tree):
        sidecar = self._running(any_store, tree)
        sidecar.reload("exports: [unclosed")

        assert sidecar.reload(_doc(tree, [_export(tree, "conf", [BLOB_A, BLOB_B])]))

        assert sidecar.metric("state_mirror_classifier_reload_failed") == 0
        assert sidecar.files("conf") == ["a.conf", "b.conf"]

    def test_file_put_back_clears_the_failure_without_a_reload(self, any_store, tree):
        sidecar = self._running(any_store, tree)
        good = sidecar.path.read_text()
        sidecar.reload("exports: [unclosed")

        assert not sidecar.reload(good)

        assert sidecar.metric("state_mirror_classifier_reload_failed") == 0
        assert sidecar.metric("state_mirror_classifier_reloads_total") == 0

    def test_unreadable_file_keeps_the_previous_one(self, any_store, tree):
        sidecar = self._running(any_store, tree)
        sidecar.path.unlink()

        assert not sidecar.mirror.check_classifier()
        assert not sidecar.mirror.check_classifier()

        assert sidecar.metric("state_mirror_classifier_reload_failures_total") == 1
        self._assert_previous_classifier_in_use(sidecar, tree)

    @pytest.mark.parametrize(
        "overrides",
        [{"deploymentId": "fabric-b"}, {"owner": "plugin:pdr"}],
        ids=["deployment", "owner"],
    )
    def test_identity_change_needs_a_restart(self, any_store, tree, overrides, caplog):
        sidecar = self._running(any_store, tree)
        exports = [_export(tree, "conf", [BLOB_A])]
        if "owner" in overrides:
            exports[0]["sharedRoot"] = "/opt/ufm/files/plugins/pdr"

        assert not sidecar.reload(_doc(tree, exports, **overrides))

        assert "restart the pod" in caplog.text
        self._assert_previous_classifier_in_use(sidecar, tree)

    def test_health_shows_progress_while_exports_are_added(self, any_store, tree):
        sidecar = self._running(any_store, tree)
        (tree / "more").mkdir()
        (tree / "more" / "m.conf").write_bytes(b"m")
        beats = []
        sidecar.state.heartbeat = lambda: beats.append(1)
        wanted = _doc(
            tree,
            [
                _export(tree, "conf", [BLOB_A]),
                _export(tree, "certs", [CERT]),
                _export(tree, "more", [{"path": "m.conf", "handler": "blob"}]),
            ],
        )

        sidecar.write(wanted)
        _, classifier = ClassifierFile.load(str(sidecar.path))
        sidecar.mirror.reload(classifier)  # no scan follows: only the reload beats

        # One beat for each export that was read and stamped, so a slow backend
        # cannot make the liveness probe fail while the reload moves on.
        assert len(beats) == 2

    def test_backend_failure_while_adding_an_export_is_retried(self, any_store, tree):
        sidecar = self._running(any_store, tree)
        real = any_store.put_if_unchanged
        down = {"on": True}

        def flaky(key, *args, **kwargs):
            if down["on"] and key == keys.manifest_key("fabric-a", "ufm", "certs"):
                raise wire.WireError("backend down", reason="timeout")
            return real(key, *args, **kwargs)

        any_store.put_if_unchanged = flaky
        wanted = _doc(tree, [_export(tree, "conf", [BLOB_A]), _export(tree, "certs", [CERT])])

        assert not sidecar.reload(wanted)
        assert not sidecar.mirror.check_classifier()
        assert sidecar.metric("state_mirror_classifier_reload_failures_total") == 1
        assert sidecar.files("certs") is None
        assert [h.entry.export for h in sidecar.mirror._handlers] == ["conf"]
        assert sidecar.ready() == 200

        down["on"] = False
        assert sidecar.mirror.check_classifier()
        assert sidecar.files("certs") == ["web.crt"]
        assert sidecar.metric("state_mirror_classifier_reload_failed") == 0

    def test_fenced_publisher_does_not_reload(self, any_store, tree):
        sidecar = self._running(any_store, tree)
        Sidecar(tree, any_store, _doc(tree, [_export(tree, "conf", [BLOB_A])])).start()
        (tree / "conf" / "a.conf").write_bytes(b"from the old pod")
        sidecar.mirror.full_scan()
        assert sidecar.publisher.fenced

        assert not sidecar.reload(_doc(tree, [_export(tree, "conf", [BLOB_A, BLOB_B])]))
        assert sidecar.files("conf") == ["a.conf"]


class TestDetection:
    def test_same_content_is_not_a_change(self, any_store, tree):
        sidecar = Sidecar(tree, any_store, _doc(tree, [_export(tree, "conf", [BLOB_A])])).start()
        sidecar.path.write_text(sidecar.path.read_text())

        assert not sidecar.mirror.check_classifier()
        assert sidecar.metric("state_mirror_classifier_reloads_total") == 0

    def test_file_is_read_once_per_check_interval(self, any_store, tree):
        sidecar = Sidecar(tree, any_store, _doc(tree, [_export(tree, "conf", [BLOB_A])])).start()
        sidecar.mirror._reload_check_interval_s = 5.0
        assert not sidecar.mirror.check_classifier(now=100.0)
        sidecar.write(_doc(tree, [_export(tree, "conf", [BLOB_A, BLOB_B])]))

        assert not sidecar.mirror.check_classifier(now=104.0)
        assert sidecar.mirror.check_classifier(now=105.0)

    def test_mirror_without_a_classifier_file_never_reloads(self, any_store, tree):
        classifier = Classifier.from_dict(_doc(tree, [_export(tree, "conf", [BLOB_A])]))
        mirror = Mirror(classifier, any_store, UFM_VERSION, WRITTEN_BY)
        assert not mirror.check_classifier()

    def test_load_reports_an_unreadable_or_invalid_file(self, tmp_path):
        with pytest.raises(ClassifierError, match="cannot read classifier"):
            ClassifierFile.load(str(tmp_path / "missing.yaml"))
        bad = tmp_path / "bad.yaml"
        bad.write_text("entries: [unclosed")
        with pytest.raises(ClassifierError, match="not valid YAML"):
            ClassifierFile.load(str(bad))


class TestEntriesClassifier:
    """A classifier with ``entries`` (no state sharing) reloads the same way."""

    def _entry(self, tree, name):
        return {
            "path": str(tree / "conf" / name),
            "handler": "blob",
            "redis_key": f"ufm:conf:{name}",
        }

    def test_add_and_remove_an_entry(self, any_store, tree):
        sidecar = Sidecar(tree, any_store, {"entries": [self._entry(tree, "a.conf")]}).start()
        assert sidecar.publisher is None
        assert any_store.get("ufm:conf:b.conf") is None

        assert sidecar.reload(
            {"entries": [self._entry(tree, "a.conf"), self._entry(tree, "b.conf")]}
        )
        assert any_store.get("ufm:conf:b.conf")[0] == b"two"

        assert sidecar.reload({"entries": [self._entry(tree, "b.conf")]})
        (tree / "conf" / "a.conf").write_bytes(b"written after the removal")
        sidecar.mirror.full_scan()
        assert any_store.get("ufm:conf:a.conf")[0] == b"one"

    def _queue_delete(self, sidecar, tree, name):
        """Delete the file and let the mirror observe it, without flushing the queue."""
        path = tree / "conf" / name
        path.unlink()
        handler = sidecar.mirror._by_path[str(path)]
        sidecar.mirror._mark_delete(handler.entry, str(path))
        assert sidecar.mirror._pending_deletes

    def test_queued_delete_is_not_applied_to_the_new_key_of_a_changed_entry(self, any_store, tree):
        a_old = {**self._entry(tree, "a.conf"), "redis_key": "ufm:conf:a-old"}
        sidecar = Sidecar(tree, any_store, {"entries": [a_old, self._entry(tree, "b.conf")]})
        sidecar.start()
        self._queue_delete(sidecar, tree, "a.conf")

        # The same path now writes to the key that b.conf used, which holds state.
        moved = {**self._entry(tree, "a.conf"), "redis_key": "ufm:conf:b.conf"}
        assert sidecar.reload({"entries": [moved]})
        sidecar.mirror.flush_pending_deletes()

        assert not sidecar.mirror._pending_deletes
        assert any_store.get("ufm:conf:b.conf")[0] == b"two"
        assert any_store.get("ufm:conf:a-old")[0] == b"one"

    def test_queued_delete_of_an_unchanged_entry_survives_a_reload(self, any_store, tree):
        sidecar = Sidecar(tree, any_store, {"entries": [self._entry(tree, "a.conf")]}).start()
        self._queue_delete(sidecar, tree, "a.conf")

        assert sidecar.reload(
            {"entries": [self._entry(tree, "a.conf"), self._entry(tree, "b.conf")]}
        )
        sidecar.mirror.flush_pending_deletes()

        assert any_store.get("ufm:conf:a.conf") is None

    def test_queued_delete_of_a_removed_entry_is_dropped(self, any_store, tree):
        sidecar = Sidecar(
            tree,
            any_store,
            {"entries": [self._entry(tree, "a.conf"), self._entry(tree, "b.conf")]},
        ).start()
        self._queue_delete(sidecar, tree, "a.conf")

        assert sidecar.reload({"entries": [self._entry(tree, "b.conf")]})

        assert not sidecar.mirror._pending_deletes
        assert any_store.get("ufm:conf:a.conf")[0] == b"one"

    def test_switch_to_state_sharing_needs_a_restart(self, any_store, tree):
        sidecar = Sidecar(tree, any_store, {"entries": [self._entry(tree, "a.conf")]}).start()

        assert not sidecar.reload(_doc(tree, [_export(tree, "conf", [BLOB_A])]))

        assert sidecar.metric("state_mirror_classifier_reload_failed") == 1
        assert sidecar.ready() == 200


class _Observer:
    def __init__(self):
        self.alive = False
        self.scheduled = []

    def schedule(self, _handler, directory, recursive=False):
        self.scheduled.append(directory)

    def start(self):
        self.alive = True

    def stop(self):
        self.alive = False

    def join(self, timeout=None):
        pass

    def is_alive(self):
        return self.alive


class TestObserver:
    def test_reload_replaces_the_observer(self, any_store, tree, monkeypatch):
        def build(resolver, handler):
            observer = _Observer()
            for directory, recursive in resolver.watch_dirs():
                observer.schedule(handler, directory, recursive)
            count = len(observer.scheduled)
            return ObserverSetup(observer=observer, required=count, scheduled=count)

        monkeypatch.setattr(mirror_mod, "build_observer", build)
        sidecar = Sidecar(tree, any_store, _doc(tree, [_export(tree, "conf", [BLOB_A])]))
        del sidecar.mirror._arm
        sidecar.start()
        assert sidecar.mirror.start_watching()
        old = sidecar.mirror._observer

        assert sidecar.reload(
            _doc(tree, [_export(tree, "conf", [BLOB_A]), _export(tree, "certs", [CERT])])
        )

        new = sidecar.mirror._observer
        assert new is not old
        assert new.is_alive()
        assert not old.is_alive()
        assert str(tree / "certs") in new.scheduled
        assert sidecar.state.watchdog_active

    def test_reload_is_refused_when_a_new_path_cannot_be_watched(self, any_store, tree):
        sidecar = Sidecar(tree, any_store, _doc(tree, [_export(tree, "conf", [BLOB_A])])).start()
        watching = object()
        sidecar.mirror._observer = watching
        sidecar.mirror._cleanup_observer = lambda _observer: None

        with pytest.raises(WatchUnavailable, match="cannot watch"):
            sidecar.mirror.reload(
                Classifier.from_dict(_doc(tree, [_export(tree, "conf", [BLOB_A, BLOB_B])]))
            )

        assert sidecar.mirror._observer is watching
        assert len(sidecar.mirror._handlers) == 1

    def test_watch_failure_is_retried_with_the_same_file(self, any_store, tree, caplog):
        """A watch that cannot be set up now is not a reason to refuse the file for good."""
        sidecar = Sidecar(tree, any_store, _doc(tree, [_export(tree, "conf", [BLOB_A])])).start()
        sidecar.mirror._observer = object()
        sidecar.mirror._cleanup_observer = lambda _observer: None
        attempts = []
        sidecar.mirror._arm = lambda _resolver, _handler: attempts.append(1)

        assert not sidecar.reload(_doc(tree, [_export(tree, "conf", [BLOB_A, BLOB_B])]))
        assert not sidecar.mirror.check_classifier()
        assert not sidecar.mirror.check_classifier()

        # Tried on every check, counted and shown once, and the backend is not blamed.
        assert len(attempts) == 3
        assert sidecar.metric("state_mirror_classifier_reload_failed") == 1
        assert sidecar.metric("state_mirror_classifier_reload_failures_total") == 1
        assert sidecar.state.backend_reachable
        assert sidecar.files("conf") == ["a.conf"]

        # The watch problem clears: the same file is applied, with no edit and no restart.
        sidecar.mirror._arm = lambda _resolver, _handler: object()
        assert sidecar.mirror.check_classifier()

        assert sidecar.files("conf") == ["a.conf", "b.conf"]
        assert sidecar.metric("state_mirror_classifier_reload_failed") == 0


class TestExplicitRetirement:
    def test_smaller_pod_cannot_take_epoch_or_empty_views(self, any_store, tree):
        both = _doc(tree, [_export(tree, "conf", [BLOB_A]), _export(tree, "certs", [CERT])])
        original = Sidecar(tree, any_store, both).start()
        before = any_store.get(RECORD_KEY)
        manifest = read_manifest(any_store, UFM, "certs")
        smaller = Sidecar(
            tree,
            any_store,
            {
                "schemaVersion": 2,
                "deploymentId": "fabric-a",
                "owner": "ufm",
                "exports": [_export(tree, "conf", [BLOB_A])],
            },
        )
        assert not smaller.mirror._start_publisher()
        assert any_store.get(RECORD_KEY) == before
        assert read_manifest(any_store, UFM, "certs") == manifest
        assert not original.publisher.fenced
        assert original.files("certs") == ["web.crt"]

    def test_reload_without_retirement_keeps_classifier_and_manifest(self, any_store, tree):
        both = _doc(tree, [_export(tree, "conf", [BLOB_A]), _export(tree, "certs", [CERT])])
        sidecar = Sidecar(tree, any_store, both).start()
        before = read_manifest(any_store, UFM, "certs")
        assert not sidecar.reload(
            {
                "schemaVersion": 2,
                "deploymentId": "fabric-a",
                "owner": "ufm",
                "exports": [_export(tree, "conf", [BLOB_A])],
            }
        )
        assert read_manifest(any_store, UFM, "certs") == before
        assert {export.name for export in sidecar.mirror._classifier.exports} == {"conf", "certs"}

    def test_last_export_can_be_explicitly_retired_without_imports(self, any_store, tree):
        original = Sidecar(tree, any_store, _doc(tree, [_export(tree, "conf", [BLOB_A])])).start()
        assert original.reload(
            {
                "schemaVersion": 2,
                "deploymentId": "fabric-a",
                "owner": "ufm",
                "retiredExports": ["conf"],
            }
        )
        assert original.files("conf") == []
        assert any_store.get(PREFIX + "conf:a.conf")[0] == b"one"

    def test_imports_only_pod_cannot_retire_existing_exports_implicitly(
        self, any_store, tree, monkeypatch
    ):
        monkeypatch.setenv(VIEW_ROOTS_ENV, "/opt/ufm/shared")
        original = Sidecar(tree, any_store, _doc(tree, [_export(tree, "conf", [BLOB_A])])).start()
        before = any_store.get(RECORD_KEY)
        importing = Sidecar(
            tree,
            any_store,
            {
                "schemaVersion": 2,
                "deploymentId": "fabric-a",
                "owner": "ufm",
                "imports": [IMPORT],
            },
        )
        assert not importing.mirror._start_publisher()
        assert any_store.get(RECORD_KEY) == before
        assert original.files("conf") == ["a.conf"]

    def test_retirement_only_pod_can_retire_last_export_on_start(self, any_store, tree):
        Sidecar(tree, any_store, _doc(tree, [_export(tree, "conf", [BLOB_A])])).start()
        retiring = Sidecar(
            tree,
            any_store,
            {
                "schemaVersion": 2,
                "deploymentId": "fabric-a",
                "owner": "ufm",
                "retiredExports": ["conf"],
            },
        ).start()
        assert retiring.files("conf") == []
        assert any_store.get(PREFIX + "conf:a.conf")[0] == b"one"
