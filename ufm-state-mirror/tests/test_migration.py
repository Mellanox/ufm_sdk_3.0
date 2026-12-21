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

"""Moving an install from an ``entries`` classifier to a version 2 classifier.

The old release stored every file under the key its classifier named. The new
classifier names that key as ``legacyKey``; restore reads it until the export
was published completely under its own keys. The old keys are never written or
deleted, so a rolled-back release still finds its state.

Every test that takes ``any_store`` runs against the Redis store (with the fake
Redis) and against the ConfigMap store (with the fake API).
"""

import contextlib
import hashlib
import shutil
import sqlite3

import pytest

from state_mirror import keys, restore, upgrade, wire
from state_mirror.classifier import Classifier, ClassifierError
from state_mirror.handlers import make_handler
from state_mirror.health import HealthState, render_metrics
from state_mirror.mirror import Mirror
from state_mirror.publisher import Manifest, Publisher, read_manifest, record_restored
from state_mirror.subscriber import REASON_NOT_PUBLISHED, ImportFailed, import_once

OLD_VERSION = "6.9.0"
NEW_VERSION = "7.0.1"
WRITTEN_BY = "state-mirror:test"
UFM = wire.Identity("fabric-a", "ufm")
NEW = "ufm:fabric-a:owner:ufm:"
OLD_KEYS = ("ufm:cfg:a.conf", "ufm:cfg:b.conf", "ufm:tree:x", "ufm:tree:sub/y")


def old_doc(root):
    return {
        "entries": [
            {"path": f"{root}/conf/a.conf", "handler": "blob", "redis_key": "ufm:cfg:a.conf"},
            {"path": f"{root}/conf/b.conf", "handler": "blob", "redis_key": "ufm:cfg:b.conf"},
            {
                "path": f"{root}/tree",
                "handler": "directory",
                "redis_key_prefix": "ufm:tree:",
                "recursive": True,
            },
        ]
    }


def new_doc(root, legacy=True):
    def old(key):
        return {"legacyKey": key} if legacy else {}

    return {
        "schemaVersion": 2,
        "deploymentId": "fabric-a",
        "owner": "ufm",
        "exports": [
            {
                "name": "conf",
                "root": f"{root}/conf",
                "sharedRoot": "/opt/ufm/files/conf",
                "members": [
                    {"path": "a.conf", "handler": "blob", **old("ufm:cfg:a.conf")},
                    {"path": "b.conf", "handler": "blob", **old("ufm:cfg:b.conf")},
                ],
            },
            {
                "name": "tree",
                "source": f"{root}/tree",
                "sharedRoot": "/opt/ufm/files/tree",
                "handler": "directory",
                "recursive": True,
                **old("ufm:tree:"),
            },
        ],
    }


def write_state(root, files):
    for name, body in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body)


def checksums(root):
    """Checksum of every file below ``root``, by relative path."""
    return {
        str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def lose_pod(root):
    """The pod is gone and its emptyDir with it."""
    for name in ("conf", "tree"):
        shutil.rmtree(root / name, ignore_errors=True)


def run_old_release(store, root):
    """What the old sidecar left in the backend."""
    for entry in Classifier.from_dict(old_doc(root)).entries:
        assert make_handler(entry, store, OLD_VERSION, WRITTEN_BY).mirror().succeeded


def old_objects(store):
    return {key: store.get(key) for key in OLD_KEYS}


class FailingStore:
    """A store on which every write of the keys in ``broken`` fails."""

    def __init__(self, store, broken):
        self._store = store
        self.broken = set(broken)

    def __getattr__(self, name):
        return getattr(self._store, name)

    def put(self, key, body, meta, *args, **kwargs):
        if key in self.broken:
            raise ConnectionError(f"backend refused {key}")
        return self._store.put(key, body, meta, *args, **kwargs)


class Pod:
    """One start of the new release: restore, then the sidecar."""

    def __init__(self, store, root, doc=None):
        self.store = store
        self.classifier = Classifier.from_dict(doc or new_doc(root))
        self.state = HealthState(allow_poll_only=True)
        self.publisher = None
        self.mirror = None

    def restore(self):
        assert restore.run(self.classifier, self.store, NEW_VERSION) == 0
        return self

    def start_sidecar(self):
        self.publisher = Publisher(
            self.classifier,
            self.store,
            ufm_version=NEW_VERSION,
            written_by=WRITTEN_BY,
            delete_grace_s=0.0,
        )
        self.mirror = Mirror(
            self.classifier,
            self.store,
            NEW_VERSION,
            WRITTEN_BY,
            state=self.state,
            publisher=self.publisher,
        )
        assert self.mirror._start_publisher()
        return self

    def scan(self):
        return self.mirror.full_scan()

    def run(self):
        self.restore().start_sidecar()
        result = self.scan()
        assert result.succeeded, result.failures
        return self

    def manifest(self, export):
        return read_manifest(self.store, UFM, export)

    def pending(self):
        for line in render_metrics(self.state).splitlines():
            if line.startswith("state_mirror_legacy_migration_pending "):
                return int(line.split()[1])
        raise AssertionError("state_mirror_legacy_migration_pending is not in /metrics")


STATE = {
    "conf/a.conf": b"alpha",
    "conf/b.conf": b"beta",
    "tree/x": b"xx",
    "tree/sub/y": b"yy",
}


@pytest.fixture
def installed(any_store, tmp_path):
    """An install of the old release with state in the backend and no pod."""
    write_state(tmp_path, STATE)
    run_old_release(any_store, tmp_path)
    before = checksums(tmp_path)
    lose_pod(tmp_path)
    return any_store, tmp_path, before


def import_all(store, views):
    """A plugin imports the UFM exports ``conf`` and ``tree`` into ``views``."""
    views.mkdir(exist_ok=True)
    classifier = Classifier.from_dict(
        {
            "schemaVersion": 2,
            "deploymentId": "fabric-a",
            "owner": "plugin:warden",
            "imports": [
                {"name": name, "from": f"ufm/{name}", "destination": str(views / name)}
                for name in ("conf", "tree")
            ],
        },
        view_roots=[str(views)],
    )
    return [import_once(store, classifier, imported) for imported in classifier.imports]


class TestImportAfterMigration:
    """A subscriber of the new release reads what the migration republished."""

    def test_migrated_exports_are_imported_byte_for_byte(self, installed, tmp_path_factory):
        store, root, before = installed
        Pod(store, root).run()
        views = tmp_path_factory.mktemp("plugin") / "views"

        results = import_all(store, views)

        assert [sorted(r.created) for r in results] == [["a.conf", "b.conf"], ["sub/y", "x"]]
        assert checksums(views) == before

    def test_nothing_is_imported_before_the_migration_has_published(
        self, installed, tmp_path_factory
    ):
        """The sidecar has started and has not republished the old state yet."""
        store, root, _before = installed
        Pod(store, root).restore().start_sidecar()
        views = tmp_path_factory.mktemp("plugin") / "views"

        with pytest.raises(ImportFailed) as failure:
            import_all(store, views)

        assert failure.value.reason == REASON_NOT_PUBLISHED
        assert checksums(views) == {}

    def test_first_scan_with_a_failed_write_is_imported_as_incomplete(
        self, installed, tmp_path_factory
    ):
        """The manifest lists what was written and says that it is not everything."""
        store, root, before = installed
        broken = FailingStore(store, {NEW + "conf:b.conf", NEW + "tree:sub/y"})
        pod = Pod(broken, root).restore().start_sidecar()
        assert not pod.scan().succeeded
        assert [pod.manifest(name).complete for name in ("conf", "tree")] == [False, False]
        views = tmp_path_factory.mktemp("plugin") / "views"

        results = import_all(store, views)

        assert [r.complete for r in results] == [False, False]
        assert sorted(checksums(views)) == ["conf/a.conf", "tree/x"]

        broken.broken.clear()
        assert pod.scan().succeeded
        results = import_all(store, views)

        assert [r.complete for r in results] == [True, True]
        assert checksums(views) == before

    def test_objects_of_the_old_release_are_never_imported(self, installed, tmp_path_factory):
        """Only bodies under the owner's own keys, with owner metadata, are read."""
        store, root, _before = installed
        Pod(store, root).run()
        read = []
        real_get = store.get
        store.get = lambda key: read.append(key) or real_get(key)
        try:
            import_all(store, tmp_path_factory.mktemp("plugin") / "views")
        finally:
            store.get = real_get

        assert read
        assert all(key.startswith(NEW) for key in read)
        assert not set(read) & set(OLD_KEYS)


class TestCleanMigration:
    def test_files_are_identical_after_the_upgrade(self, installed):
        store, root, before = installed
        Pod(store, root).run()
        assert checksums(root) == before

    def test_state_is_republished_under_the_new_keys(self, installed):
        store, root, _before = installed
        pod = Pod(store, root).run()
        assert store.get(NEW + "conf:a.conf")[0] == b"alpha"
        assert store.get(NEW + "conf:b.conf")[0] == b"beta"
        assert store.get(NEW + "tree:x")[0] == b"xx"
        assert store.get(NEW + "tree:sub/y")[0] == b"yy"
        assert sorted(pod.manifest("conf").files) == ["a.conf", "b.conf"]
        assert sorted(pod.manifest("tree").files) == ["sub/y", "x"]

    def test_republished_bodies_carry_the_owner(self, installed):
        store, root, _before = installed
        Pod(store, root).run()
        old_meta = store.get("ufm:cfg:a.conf")[1]
        new_meta = store.get(NEW + "conf:a.conf")[1]
        assert (old_meta.deployment_id, old_meta.owner) == (None, None)
        assert (new_meta.deployment_id, new_meta.owner) == ("fabric-a", "ufm")
        assert new_meta.ufm_version == NEW_VERSION

    def test_old_keys_are_kept_untouched(self, installed):
        store, root, _before = installed
        kept = old_objects(store)
        pod = Pod(store, root).run()
        pod.scan()
        assert old_objects(store) == kept

    def test_exports_are_marked_migrated_after_the_first_complete_scan(self, installed):
        store, root, _before = installed
        pod = Pod(store, root).restore().start_sidecar()
        assert pod.manifest("conf").legacy_migrated is False
        assert pod.scan().succeeded
        assert pod.manifest("conf").legacy_migrated is True
        assert pod.manifest("tree").legacy_migrated is True
        assert pod.pending() == 0

    def test_second_start_ends_in_the_same_state(self, installed):
        store, root, before = installed
        Pod(store, root).run()
        lose_pod(root)
        Pod(store, root).run()
        assert checksums(root) == before


class TestInterruptedMigration:
    def test_stopped_after_restore_and_run_again(self, installed):
        store, root, before = installed
        Pod(store, root).restore()
        lose_pod(root)
        Pod(store, root).run()
        assert checksums(root) == before

    def test_stopped_after_the_epoch_was_taken_and_run_again(self, installed):
        """The first start writes empty manifests before any body."""
        store, root, before = installed
        pod = Pod(store, root).restore().start_sidecar()
        assert pod.manifest("conf").files == {}
        lose_pod(root)
        Pod(store, root).run()
        assert checksums(root) == before

    def test_a_scan_with_a_failed_write_does_not_end_the_migration(self, installed):
        store, root, _before = installed
        broken = FailingStore(store, {NEW + "conf:b.conf", NEW + "tree:sub/y"})
        pod = Pod(broken, root).restore().start_sidecar()
        assert not pod.scan().succeeded
        assert pod.manifest("conf").legacy_migrated is False
        assert pod.manifest("tree").legacy_migrated is False
        assert pod.pending() == 2

    def test_stopped_halfway_through_the_republish_and_run_again(self, installed):
        store, root, before = installed
        broken = FailingStore(store, {NEW + "conf:b.conf", NEW + "tree:sub/y"})
        Pod(broken, root).restore().start_sidecar().scan()
        assert store.get(NEW + "conf:a.conf") is not None
        assert store.get(NEW + "conf:b.conf") is None
        lose_pod(root)

        pod = Pod(store, root).run()
        assert checksums(root) == before
        assert pod.manifest("conf").legacy_migrated is True
        assert sorted(pod.manifest("tree").files) == ["sub/y", "x"]

    def test_a_change_made_before_the_stop_is_not_lost(self, installed):
        """A body already written under the new key is newer than the old one."""
        store, root, _before = installed
        broken = FailingStore(store, {NEW + "conf:b.conf", NEW + "tree:sub/y"})
        pod = Pod(broken, root).restore().start_sidecar()
        pod.scan()
        write_state(root, {"conf/a.conf": b"alpha-2", "tree/x": b"xx-2"})
        pod.scan()
        lose_pod(root)

        Pod(store, root).run()
        assert (root / "conf" / "a.conf").read_bytes() == b"alpha-2"
        assert (root / "conf" / "b.conf").read_bytes() == b"beta"
        assert (root / "tree" / "x").read_bytes() == b"xx-2"
        assert (root / "tree" / "sub" / "y").read_bytes() == b"yy"

    def test_a_body_stored_before_the_first_manifest_write_is_not_lost(self, installed):
        """The pod stops after a body write and before the manifest that lists it."""
        store, root, _before = installed
        pod = Pod(store, root).restore().start_sidecar()
        write_state(root, {"conf/a.conf": b"alpha-2", "tree/x": b"xx-2"})
        for path in (f"{root}/conf/a.conf", f"{root}/tree"):
            assert pod.mirror._by_path[path].mirror().succeeded
        assert pod.manifest("conf").files == {}
        assert pod.manifest("tree").files == {}
        lose_pod(root)

        Pod(store, root).restore()

        assert (root / "conf" / "a.conf").read_bytes() == b"alpha-2"
        assert (root / "conf" / "b.conf").read_bytes() == b"beta"
        assert (root / "tree" / "x").read_bytes() == b"xx-2"
        assert (root / "tree" / "sub" / "y").read_bytes() == b"yy"

    def test_export_added_by_a_reload_is_migrated_at_the_next_pod_start(self, installed):
        """Its old keys were not restored into the running pod, so nothing was copied."""
        store, root, before = installed
        full = new_doc(root)
        without_tree = dict(full, exports=[full["exports"][0]])
        pod = Pod(store, root, without_tree).run()
        assert not (root / "tree").exists()
        (root / "tree").mkdir()

        pod.mirror.reload(Classifier.from_dict(full))
        assert pod.scan().succeeded

        assert pod.manifest("tree").legacy_migrated is False
        assert pod.pending() == 1
        lose_pod(root)

        pod = Pod(store, root, full).run()
        assert checksums(root) == before
        assert pod.manifest("tree").legacy_migrated is True
        assert pod.pending() == 0

    def test_export_waiting_for_the_next_pod_start_is_not_published_as_complete(self, installed):
        """An empty, complete list would tell a reader that every file is gone."""
        store, root, _before = installed
        full = new_doc(root)
        without_tree = dict(full, exports=[full["exports"][0]])
        pod = Pod(store, root, without_tree).run()
        (root / "tree").mkdir()

        pod.mirror.reload(Classifier.from_dict(full))
        assert pod.scan().succeeded

        manifest = pod.manifest("tree")
        assert (manifest.revision, manifest.complete, manifest.files) == (0, False, {})

    def test_old_key_added_to_an_export_by_a_reload_is_migrated_at_the_next_pod_start(
        self, installed
    ):
        """The export was there at the start, its old keys were not."""
        store, root, before = installed
        full = new_doc(root)
        conf = full["exports"][0]
        started_with = dict(
            full, exports=[dict(conf, members=[{"path": "a.conf", "handler": "blob"}])]
        )
        with_old_keys = dict(full, exports=[conf])
        pod = Pod(store, root, started_with).run()
        assert not (root / "conf" / "b.conf").exists()

        pod.mirror.reload(Classifier.from_dict(with_old_keys))
        assert pod.scan().succeeded

        assert pod.manifest("conf").legacy_migrated is False
        assert pod.pending() == 1
        lose_pod(root)

        pod = Pod(store, root, with_old_keys).run()
        assert checksums(root / "conf") == {
            name[len("conf/") :]: digest
            for name, digest in before.items()
            if name.startswith("conf/")
        }
        assert pod.manifest("conf").legacy_migrated is True
        assert pod.pending() == 0

    def test_default_on_disk_is_not_published_over_an_old_key_added_by_a_reload(self, installed):
        """An image default at the path of a member that a reload adds with ``legacyKey``."""
        store, root, _before = installed
        full = new_doc(root)
        conf = full["exports"][0]
        started_with = dict(full, exports=[dict(conf, members=[conf["members"][0]])])
        with_old_key = dict(full, exports=[conf])
        pod = Pod(store, root, started_with).run()
        (root / "conf" / "b.conf").write_bytes(b"image default")

        pod.mirror.reload(Classifier.from_dict(with_old_key))
        assert pod.scan().succeeded

        assert store.get(NEW + "conf:b.conf") is None
        assert "b.conf" not in pod.manifest("conf").files
        assert pod.pending() == 1
        lose_pod(root)
        write_state(root, {"conf/b.conf": b"image default"})

        pod = Pod(store, root, with_old_key).run()
        assert (root / "conf" / "b.conf").read_bytes() == STATE["conf/b.conf"]
        assert store.get(NEW + "conf:b.conf")[0] == STATE["conf/b.conf"]
        assert pod.pending() == 0

    def test_reload_that_cannot_read_an_old_key_changes_nothing(self, installed, monkeypatch):
        """The publisher and the handlers stay on the previous classifier."""
        store, root, _before = installed
        full = new_doc(root)
        conf = full["exports"][0]
        started_with = dict(
            full, exports=[dict(conf, members=[conf["members"][0]]), full["exports"][1]]
        )
        with_old_key = dict(full, exports=[conf])
        pod = Pod(store, root, started_with).run()
        mirror = pod.mirror
        before = mirror._classifier
        read_meta = store.get_meta

        def refuse(key, *args, **kwargs):
            if key == "ufm:cfg:b.conf":
                raise ConnectionError("backend down")
            return read_meta(key, *args, **kwargs)

        class Watcher:
            stopped = False

            def stop(self):
                self.stopped = True

            def join(self, timeout=None):
                pass

        watcher = Watcher()
        monkeypatch.setattr(store, "get_meta", refuse)
        monkeypatch.setattr(mirror, "_arm", lambda *_args: watcher)

        with pytest.raises(ConnectionError):
            mirror.reload(Classifier.from_dict(with_old_key))

        assert watcher.stopped
        assert mirror._classifier is before
        assert sorted(mirror._publisher._exports) == ["conf", "tree"]
        # The export that the refused classifier removes is still published.
        (root / "tree" / "added").write_bytes(b"new")
        assert pod.scan().succeeded
        assert "added" in pod.manifest("tree").files

    def test_sidecar_that_starts_again_without_a_restore_keeps_the_member_unpublished(
        self, installed
    ):
        """Only the sidecar container restarts: the init container does not run again."""
        store, root, _before = installed
        full = new_doc(root)
        conf = full["exports"][0]
        started_with = dict(full, exports=[dict(conf, members=[conf["members"][0]])])
        with_old_key = dict(full, exports=[conf])
        pod = Pod(store, root, started_with).run()
        (root / "conf" / "b.conf").write_bytes(b"image default")
        pod.mirror.reload(Classifier.from_dict(with_old_key))
        assert pod.scan().succeeded
        assert pod.manifest("conf").restored_keys == ("ufm:cfg:a.conf",)

        again = Pod(store, root, with_old_key).start_sidecar()
        assert again.scan().succeeded

        assert store.get(NEW + "conf:b.conf") is None
        assert "b.conf" not in again.manifest("conf").files
        assert again.manifest("conf").migrated("ufm:cfg:b.conf") is False
        assert again.pending() == 1
        lose_pod(root)
        write_state(root, {"conf/b.conf": b"image default"})

        # A pod start restores the old key, and the member is published.
        pod = Pod(store, root, with_old_key).run()
        assert pod.manifest("conf").restored_keys == ("ufm:cfg:a.conf", "ufm:cfg:b.conf")
        assert (root / "conf" / "b.conf").read_bytes() == STATE["conf/b.conf"]
        assert store.get(NEW + "conf:b.conf")[0] == STATE["conf/b.conf"]
        assert pod.pending() == 0

    def test_sidecar_restart_after_a_reload_whose_manifest_write_failed(
        self, installed, monkeypatch
    ):
        """No manifest write succeeds between the reload and the sidecar restart."""
        store, root, _before = installed
        full = new_doc(root)
        conf = full["exports"][0]
        started_with = dict(full, exports=[dict(conf, members=[conf["members"][0]])])
        with_old_key = dict(full, exports=[conf])
        pod = Pod(store, root, started_with).run()
        (root / "conf" / "b.conf").write_bytes(b"image default")
        write = store.put_if_unchanged

        def refuse(*_args, **_kwargs):
            raise ConnectionError("backend down")

        monkeypatch.setattr(store, "put_if_unchanged", refuse)
        pod.mirror.reload(Classifier.from_dict(with_old_key))
        assert not pod.scan().succeeded
        monkeypatch.setattr(store, "put_if_unchanged", write)

        again = Pod(store, root, with_old_key).start_sidecar()
        assert again.scan().succeeded

        assert store.get(NEW + "conf:b.conf") is None
        assert "b.conf" not in again.manifest("conf").files
        assert again.pending() == 1

    def test_replaced_pod_does_not_shorten_the_record_of_what_the_new_pod_restored(self, installed):
        """The new pod's restore wrote the record; the old publisher is not fenced yet."""
        store, root, _before = installed
        full = new_doc(root)
        conf = full["exports"][0]
        started_with = dict(full, exports=[dict(conf, members=[conf["members"][0]])])
        old = Pod(store, root, started_with).run()
        assert old.manifest("conf").restored_keys == ("ufm:cfg:a.conf",)

        assert record_restored(
            store, UFM, "conf", {"ufm:cfg:a.conf", "ufm:cfg:b.conf"}, NEW_VERSION, WRITTEN_BY
        )
        (root / "conf" / "a.conf").write_bytes(b"changed")
        old.scan()  # refused: the manifest changed under it
        old.scan()  # the next cycle writes its file list

        assert old.manifest("conf").restored_keys == ("ufm:cfg:a.conf", "ufm:cfg:b.conf")
        new = Pod(store, root, full).start_sidecar()
        assert new.scan().succeeded
        (root / "conf" / "b.conf").write_bytes(b"edited after the restore")
        assert new.scan().succeeded
        assert store.get(NEW + "conf:b.conf")[0] == b"edited after the restore"

    def test_export_added_by_a_reload_is_not_taken_for_restored_after_a_sidecar_restart(
        self, installed
    ):
        store, root, _before = installed
        full = new_doc(root)
        started_with = dict(full, exports=[full["exports"][0]])
        pod = Pod(store, root, started_with).run()
        (root / "tree").mkdir()
        (root / "tree" / "x").write_bytes(b"image default")

        pod.mirror.reload(Classifier.from_dict(full))
        assert pod.scan().succeeded
        again = Pod(store, root, full).start_sidecar()
        assert again.scan().succeeded

        assert store.get(NEW + "tree:x") is None
        assert again.manifest("tree").files == {}
        lose_pod(root)

        pod = Pod(store, root, full).run()
        assert (root / "tree" / "x").read_bytes() == STATE["tree/x"]
        assert pod.pending() == 0

    def test_old_children_that_a_directory_without_recursive_cannot_publish_are_named(
        self, installed, caplog
    ):
        """The old classifier stored the tree recursively; the new member does not."""
        store, root, _before = installed
        doc = new_doc(root)
        del doc["exports"][1]["recursive"]

        for _start in range(2):
            pod = Pod(store, root, doc).run()
            assert pod.scan().succeeded
            assert pod.pending() == 1
            lose_pod(root)

        assert "x" in pod.manifest("tree").files
        warnings = [r.getMessage() for r in caplog.records if "is not recursive" in r.getMessage()]
        # Once per sidecar start, not once per scan.
        assert len(warnings) == 2
        assert "sub/y" in warnings[0]
        assert "recursive: true" in warnings[0]

    def test_member_added_by_a_reload_is_published_when_its_old_key_is_empty(self, installed):
        store, root, _before = installed
        full = new_doc(root)
        conf = full["exports"][0]
        started_with = dict(full, exports=[dict(conf, members=[conf["members"][0]])])
        new_member = {"path": "c.conf", "handler": "blob", "legacyKey": "ufm:cfg:c.conf"}
        with_new = dict(full, exports=[dict(conf, members=[conf["members"][0], new_member])])
        pod = Pod(store, root, started_with).run()
        (root / "conf" / "c.conf").write_bytes(b"new file")

        pod.mirror.reload(Classifier.from_dict(with_new))
        assert pod.scan().succeeded

        assert store.get(NEW + "conf:c.conf")[0] == b"new file"

    def test_pending_count_stays_until_the_mark_is_stored(self, installed, monkeypatch):
        store, root, _before = installed
        pod = Pod(store, root).restore().start_sidecar()
        write = store.put_if_unchanged

        def refuse(*_args, **_kwargs):
            raise ConnectionError("backend down")

        monkeypatch.setattr(store, "put_if_unchanged", refuse)
        assert not pod.scan().succeeded
        assert pod.manifest("conf").legacy_migrated is False
        assert pod.pending() == 2

        monkeypatch.setattr(store, "put_if_unchanged", write)
        assert pod.scan().succeeded
        assert pod.manifest("conf").legacy_migrated is True
        assert pod.pending() == 0

    def test_migration_completes_when_the_backend_recovers(self, installed):
        store, root, _before = installed
        broken = FailingStore(store, {NEW + "conf:b.conf"})
        pod = Pod(broken, root).restore().start_sidecar()
        pod.scan()
        broken.broken.clear()
        assert pod.scan().succeeded
        assert pod.manifest("conf").legacy_migrated is True
        assert pod.pending() == 0


class TestOldKeysNeverReadWhatAnOwnerPublished:
    FOREIGN = wire.Identity("fabric-a", "plugin:ndt")

    def _publish_as_plugin(self, store, key, body=b"of plugin:ndt"):
        meta = wire.build_meta(
            body,
            "blob",
            NEW_VERSION,
            WRITTEN_BY,
            identity=self.FOREIGN,
            export="conf",
            path="secret",
            mode=0o600,
            epoch=1,
            revision=1,
        )
        store.put(key, body, meta)

    def test_old_prefix_that_begins_an_owner_prefix_restores_nothing_of_that_owner(
        self, any_store, tmp_path, caplog
    ):
        self._publish_as_plugin(any_store, "ufm:fabric-a:owner:plugin:ndt:conf:secret")
        doc = new_doc(tmp_path)
        doc["exports"] = [dict(doc["exports"][1], legacyKey="ufm:fabric-a:owner:plugin:nd")]

        assert restore.run(Classifier.from_dict(doc), any_store, NEW_VERSION) == 0

        assert not (tmp_path / "tree").exists() or checksums(tmp_path / "tree") == {}
        assert "key(s) that an owner published; they are not restored" in caplog.text

    def test_old_key_that_holds_a_published_body_fails_restore_closed(
        self, any_store, tmp_path, caplog
    ):
        self._publish_as_plugin(any_store, "ufm:cfg:a.conf")

        assert restore.run(Classifier.from_dict(new_doc(tmp_path)), any_store, NEW_VERSION) == 1

        assert "its body was published by plugin:ndt of deployment fabric-a" in caplog.text
        assert not (tmp_path / "conf" / "a.conf").exists()


class TestAlreadyMigrated:
    def test_restore_reads_the_new_keys_only(self, installed):
        store, root, _before = installed
        pod = Pod(store, root).run()
        write_state(root, {"conf/a.conf": b"alpha-2"})
        assert pod.scan().succeeded
        lose_pod(root)

        Pod(store, root).restore()
        assert (root / "conf" / "a.conf").read_bytes() == b"alpha-2"
        assert store.get("ufm:cfg:a.conf")[0] == b"alpha"

    def test_a_deleted_file_does_not_come_back_from_its_old_key(self, installed):
        store, root, _before = installed
        pod = Pod(store, root).run()
        (root / "conf" / "b.conf").unlink()
        pod.mirror._apply_delete(str(root / "conf" / "b.conf"), str(root / "conf" / "b.conf"))
        (root / "tree" / "x").unlink()
        pod.mirror._apply_delete(str(root / "tree"), str(root / "tree" / "x"))
        assert pod.scan().succeeded
        assert sorted(pod.manifest("conf").files) == ["a.conf"]
        lose_pod(root)

        Pod(store, root).restore()
        assert sorted(checksums(root)) == ["conf/a.conf", "tree/sub/y"]
        assert store.get("ufm:cfg:b.conf") is not None

    def test_the_mark_survives_a_restart(self, installed):
        store, root, _before = installed
        Pod(store, root).run()
        lose_pod(root)
        pod = Pod(store, root).restore().start_sidecar()
        assert pod.manifest("conf").legacy_migrated is True
        assert pod.publisher.migration_pending() == []

    def test_the_mark_survives_a_classifier_without_legacy_keys(self, installed):
        """A later release drops ``legacyKey``; nothing is read from the old keys."""
        store, root, before = installed
        Pod(store, root).run()
        lose_pod(root)
        pod = Pod(store, root, new_doc(root, legacy=False)).run()
        assert checksums(root) == before
        assert pod.manifest("conf").legacy_migrated is True


class TestFileMissingBeforeItsFirstPublication:
    """The old key is the only copy; it must stay readable until a new one exists."""

    @staticmethod
    def _doc(root, handler):
        return {
            "schemaVersion": 2,
            "deploymentId": "fabric-a",
            "owner": "ufm",
            "exports": [
                {
                    "name": "db",
                    "root": f"{root}/db",
                    "sharedRoot": "/opt/ufm/files/db",
                    "members": [
                        {"path": "gateway.db", "handler": handler, "legacyKey": "ufm:db:gateway"},
                        {"path": "note", "handler": "blob", "legacyKey": "ufm:db:note"},
                    ],
                }
            ],
        }

    @staticmethod
    def _write_db(path):
        path.parent.mkdir(parents=True, exist_ok=True)
        with contextlib.closing(sqlite3.connect(path)) as db:
            db.execute("CREATE TABLE t (v TEXT)")
            db.execute("INSERT INTO t VALUES ('kept')")
            db.commit()

    def _installed(self, store, root, handler):
        if handler == "sqlite":
            self._write_db(root / "db" / "gateway.db")
        else:
            write_state(root, {"db/gateway.db": b"kept"})
        write_state(root, {"db/note": b"note"})
        old = {
            "entries": [
                {
                    "path": f"{root}/db/gateway.db",
                    "handler": handler,
                    "redis_key": "ufm:db:gateway",
                },
                {"path": f"{root}/db/note", "handler": "blob", "redis_key": "ufm:db:note"},
            ]
        }
        for entry in Classifier.from_dict(old).entries:
            assert make_handler(entry, store, OLD_VERSION, WRITTEN_BY).mirror().succeeded
        before = checksums(root)
        shutil.rmtree(root / "db")
        return before

    @pytest.mark.parametrize("handler", ["sqlite", "blob"])
    def test_old_key_is_read_again_at_the_next_start(self, any_store, tmp_path, handler):
        before = self._installed(any_store, tmp_path, handler)
        doc = self._doc(tmp_path, handler)
        pod = Pod(any_store, tmp_path, doc).restore()
        # Gone between the restore and the first scan; nobody saw a delete.
        (tmp_path / "db" / "gateway.db").unlink()
        pod.start_sidecar()
        assert pod.scan().succeeded

        manifest = pod.manifest("db")
        assert (manifest.migrated("ufm:db:note"), manifest.migrated("ufm:db:gateway")) == (
            True,
            False,
        )
        assert pod.pending() == 1
        shutil.rmtree(tmp_path / "db")

        pod = Pod(any_store, tmp_path, doc).run()
        if handler == "sqlite":
            # A snapshot is not byte-identical to the file it was taken from.
            with contextlib.closing(sqlite3.connect(tmp_path / "db" / "gateway.db")) as db:
                assert db.execute("SELECT v FROM t").fetchall() == [("kept",)]
        else:
            assert checksums(tmp_path) == before
        assert pod.manifest("db").migrated("ufm:db:gateway") is True
        assert pod.pending() == 0


class TestDirectoryChildMissingBeforeItsFirstPublication:
    """The old prefix stays readable while it holds the only copy of a child."""

    def test_child_that_vanished_unobserved_comes_back_at_the_next_start(self, installed):
        store, root, before = installed
        pod = Pod(store, root).restore()
        (root / "tree" / "sub" / "y").unlink()
        pod.start_sidecar()
        assert pod.scan().succeeded

        assert pod.manifest("tree").migrated("ufm:tree:") is False
        assert pod.manifest("conf").legacy_migrated is True
        assert pod.pending() == 1
        lose_pod(root)

        pod = Pod(store, root).run()
        assert checksums(root) == before
        assert pod.manifest("tree").migrated("ufm:tree:") is True
        assert pod.pending() == 0

    def test_child_whose_delete_was_observed_does_not_hold_the_migration(self, installed):
        store, root, _before = installed
        pod = Pod(store, root).run()
        path = str(root / "tree" / "sub" / "y")
        (root / "tree" / "sub" / "y").unlink()
        pod.mirror._mark_delete(pod.mirror._resolver.resolve(path), path)
        pod.mirror.drain_once(now=0.0, rate_limited=False)
        assert pod.scan().succeeded

        assert pod.manifest("tree").migrated("ufm:tree:") is True
        lose_pod(root)

        Pod(store, root).run()
        assert not (root / "tree" / "sub" / "y").exists()
        assert (root / "tree" / "x").read_bytes() == STATE["tree/x"]


class TestOldKeyAddedAfterTheMigration:
    """The mark covers the old keys it was written for, not ones named later."""

    @staticmethod
    def _docs(root):
        full = new_doc(root)
        conf = full["exports"][0]
        first = dict(full, exports=[dict(conf, members=[conf["members"][0]])])
        return first, dict(full, exports=[conf])

    @staticmethod
    def _conf(before):
        return {
            name[len("conf/") :]: digest
            for name, digest in before.items()
            if name.startswith("conf/")
        }

    def test_restart_restores_the_new_old_key(self, installed):
        store, root, before = installed
        first, second = self._docs(root)
        pod = Pod(store, root, first).run()
        assert pod.manifest("conf").legacy_keys == ("ufm:cfg:a.conf",)
        lose_pod(root)

        pod = Pod(store, root, second).run()

        assert checksums(root / "conf") == self._conf(before)
        assert pod.manifest("conf").legacy_keys == ("ufm:cfg:a.conf", "ufm:cfg:b.conf")
        assert pod.pending() == 0

    def test_reload_leaves_it_pending_for_the_next_pod_start(self, installed):
        store, root, before = installed
        first, second = self._docs(root)
        pod = Pod(store, root, first).run()

        pod.mirror.reload(Classifier.from_dict(second))
        assert pod.scan().succeeded

        manifest = pod.manifest("conf")
        assert (manifest.migrated("ufm:cfg:a.conf"), manifest.migrated("ufm:cfg:b.conf")) == (
            True,
            False,
        )
        assert pod.pending() == 1
        lose_pod(root)

        pod = Pod(store, root, second).run()
        assert checksums(root / "conf") == self._conf(before)
        assert pod.pending() == 0

    def test_a_file_deleted_after_the_migration_stays_deleted_beside_a_new_old_key(self, installed):
        store, root, _before = installed
        first, second = self._docs(root)
        Pod(store, root, first).run()
        store.delete(NEW + "conf:a.conf")
        manifest = read_manifest(store, UFM, "conf")
        manifest.files.pop("a.conf")
        body = manifest.to_body()
        store.put(
            keys.manifest_key("fabric-a", "ufm", "conf"),
            body,
            wire.build_meta(body, "export_manifest", NEW_VERSION, WRITTEN_BY, identity=UFM),
        )
        lose_pod(root)

        assert restore.run(Classifier.from_dict(second), store, NEW_VERSION) == 0

        assert not (root / "conf" / "a.conf").exists()
        assert (root / "conf" / "b.conf").read_bytes() == STATE["conf/b.conf"]

    def test_mark_without_recorded_keys_covers_every_old_key(self):
        manifest = Manifest(
            "fabric-a", "ufm", "conf", 1, 1, NEW + "conf:", "t", legacy_migrated=True
        )
        body = manifest.to_body()
        assert b"legacy_keys" not in body
        assert Manifest.from_body(body, "key").migrated("ufm:cfg:anything") is True


class TestPathChangedBetweenFileAndDirectory:
    """Old keys and new keys of one directory disagree on what a path is."""

    def _publish(self, store, relpath, body):
        meta = wire.build_meta(
            body,
            "directory",
            NEW_VERSION,
            WRITTEN_BY,
            identity=UFM,
            export="tree",
            path=relpath,
            mode=0o644,
            epoch=1,
            revision=1,
        )
        store.put(NEW + "tree:" + relpath, body, meta)

    def test_old_file_where_the_new_state_has_a_directory(self, installed):
        store, root, _before = installed
        self._publish(store, "x/inner", b"new")

        assert restore.run(Classifier.from_dict(new_doc(root)), store, NEW_VERSION) == 0

        assert (root / "tree" / "x" / "inner").read_bytes() == b"new"
        assert (root / "tree" / "sub" / "y").read_bytes() == STATE["tree/sub/y"]

    def test_old_directory_where_the_new_state_has_a_file(self, installed):
        store, root, _before = installed
        self._publish(store, "sub", b"new")

        assert restore.run(Classifier.from_dict(new_doc(root)), store, NEW_VERSION) == 0

        assert (root / "tree" / "sub").read_bytes() == b"new"
        assert (root / "tree" / "x").read_bytes() == STATE["tree/x"]


class TestRollback:
    def test_the_old_release_restores_the_state_it_left(self, installed):
        store, root, before = installed
        pod = Pod(store, root).run()
        write_state(root, {"conf/a.conf": b"written by the new release"})
        pod.scan()
        lose_pod(root)

        assert restore.run(Classifier.from_dict(old_doc(root)), store, OLD_VERSION) == 0
        assert checksums(root) == before


class TestNothingToMigrate:
    def test_new_install_with_legacy_keys_in_the_classifier(self, any_store, tmp_path):
        pod = Pod(any_store, tmp_path).restore()
        assert checksums(tmp_path) == {}
        pod.start_sidecar()
        write_state(tmp_path, STATE)
        assert pod.scan().succeeded
        assert pod.manifest("conf").legacy_migrated is True
        assert any_store.get("ufm:cfg:a.conf") is None
        expected = checksums(tmp_path)
        lose_pod(tmp_path)
        Pod(any_store, tmp_path).restore()
        assert checksums(tmp_path) == expected

    def test_classifier_without_legacy_keys_ignores_old_objects(self, installed):
        store, root, _before = installed
        pod = Pod(store, root, new_doc(root, legacy=False)).run()
        assert checksums(root) == {}
        assert pod.manifest("conf").legacy_migrated is False
        assert pod.pending() == 0

    def test_manifest_without_the_mark_reads_as_not_migrated(self):
        body = Manifest("fabric-a", "ufm", "conf", 1, 1, NEW + "conf:", WRITTEN_BY).to_body()
        assert b"legacy_migrated" not in body
        assert Manifest.from_body(body, "key").legacy_migrated is False


class TestClassifier:
    def _load(self, tmp_path, member):
        doc = new_doc(tmp_path, legacy=False)
        doc["exports"][0]["members"][0].update(member)
        return Classifier.from_dict(doc)

    def test_legacy_key_reaches_the_entry(self, tmp_path):
        entries = {e.export_path: e for e in Classifier.from_dict(new_doc(tmp_path)).entries}
        assert entries["a.conf"].legacy_key == "ufm:cfg:a.conf"
        assert entries["."].legacy_key == "ufm:tree:"

    @pytest.mark.parametrize("value", ["", 7, ["ufm:cfg:a.conf"]])
    def test_legacy_key_must_be_a_string(self, tmp_path, value):
        with pytest.raises(ClassifierError, match="legacyKey"):
            self._load(tmp_path, {"legacyKey": value})

    def test_legacy_key_cannot_be_a_state_sharing_key(self, tmp_path):
        with pytest.raises(ClassifierError, match="state-sharing key"):
            self._load(tmp_path, {"legacyKey": "ufm:fabric-b:owner:ufm:conf:a.conf"})

    def test_two_members_cannot_share_a_legacy_key(self, tmp_path):
        doc = new_doc(tmp_path)
        doc["exports"][0]["members"][1]["legacyKey"] = "ufm:cfg:a.conf"
        with pytest.raises(ClassifierError, match="legacyKey 'ufm:cfg:a.conf'"):
            Classifier.from_dict(doc)

    def test_a_legacy_key_cannot_lie_under_a_legacy_directory_prefix(self, tmp_path):
        doc = new_doc(tmp_path)
        doc["exports"][0]["members"][1]["legacyKey"] = "ufm:tree:x"
        with pytest.raises(ClassifierError, match="collides"):
            Classifier.from_dict(doc)


class TestUpgradeTransaction:
    def test_source_version_is_read_from_the_old_keys(self, installed):
        store, root, _before = installed
        classifier = Classifier.from_dict(new_doc(root))
        assert upgrade.resolve_legacy_source_version(store, classifier) == OLD_VERSION

    def test_source_version_after_the_migration(self, installed):
        store, root, _before = installed
        pod = Pod(store, root).run()
        assert upgrade.resolve_legacy_source_version(store, pod.classifier) == NEW_VERSION

    def test_source_version_ignores_what_an_owner_published_under_an_old_prefix(self, installed):
        store, root, _before = installed
        TestOldKeysNeverReadWhatAnOwnerPublished()._publish_as_plugin(
            store, "ufm:fabric-a:owner:plugin:ndt:conf:secret"
        )
        doc = new_doc(root)
        doc["exports"][1]["legacyKey"] = "ufm:fabric-a:owner:plugin:nd"

        resolved = upgrade.resolve_legacy_source_version(store, Classifier.from_dict(doc))

        assert resolved == OLD_VERSION

    def test_legacy_key_cannot_overlap_the_upgrade_manifest(self, tmp_path):
        doc = new_doc(tmp_path)
        doc["exports"][1]["legacyKey"] = "state-mirror:"
        with pytest.raises(upgrade.UpgradeError, match="upgrade manifest"):
            upgrade.validate_path_ownership(Classifier.from_dict(doc))
