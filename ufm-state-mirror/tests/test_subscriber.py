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

"""One-shot import of another owner's export into a local view.

A real publisher (UFM) writes the export; the subscriber is a plugin that
imports it. Every test that takes ``any_store`` runs on both backends.
"""

import dataclasses
import errno
import hashlib
import json
import logging
import os
import shutil
import stat
from contextlib import contextmanager

import pytest

from state_mirror import keys, subscriber, wire
from state_mirror.classifier import Classifier, ClassifierError
from state_mirror.health import HealthState
from state_mirror.mirror import Mirror
from state_mirror.publisher import Manifest, Publisher, read_manifest
from state_mirror.subscriber import ImportFailed, import_once

UFM = wire.Identity("fabric-a", "ufm")
MANIFEST_KEY = keys.manifest_key("fabric-a", "ufm", "conf")
PREFIX = keys.export_prefix("fabric-a", "ufm", "conf")


class Owner:
    """The UFM pod that publishes the export ``conf`` from ``root``."""

    def __init__(self, root, store):
        self.root = root
        self.store = store
        classifier = Classifier.from_dict(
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
                            {"path": "a.conf", "handler": "blob"},
                            {"path": "tree", "handler": "directory", "recursive": True},
                        ],
                    }
                ],
            }
        )
        publisher = Publisher(
            classifier,
            store,
            ufm_version="7.0.1",
            written_by="state-mirror:test",
            claimant="ns/release/ufm",
            pod_uid="pod-1",
            delete_grace_s=0.0,
        )
        self.mirror = Mirror(
            classifier,
            store,
            "7.0.1",
            "state-mirror:test",
            state=HealthState(allow_poll_only=True),
            publisher=publisher,
        )
        # These tests deliver observed deletes explicitly. A real watcher
        # started by reload would also report the deletions we mean to miss.
        self.mirror._arm = lambda _resolver, _handler: None
        assert self.mirror._start_publisher()

    def publish(self):
        result = self.mirror.full_scan()
        assert result.succeeded, result.failures
        return read_manifest(self.store, UFM, "conf")

    def delete(self, relpath):
        path = self.root / relpath
        path.unlink()
        entry = self.mirror._resolver.resolve(str(path))
        self.mirror._mark_delete(entry, str(path))
        return self.publish()


@pytest.fixture
def owner(any_store, tmp_path):
    root = tmp_path / "ufm"
    (root / "tree" / "sub").mkdir(parents=True)
    (root / "a.conf").write_bytes(b"one")
    os.chmod(root / "a.conf", 0o640)
    (root / "tree" / "x").write_bytes(b"xx")
    (root / "tree" / "sub" / "y").write_bytes(b"yyy")
    os.chmod(root / "tree" / "sub" / "y", 0o600)
    owner = Owner(root, any_store)
    owner.publish()
    return owner


@pytest.fixture
def views(tmp_path):
    root = tmp_path / "views"
    root.mkdir()
    return root


def _plugin(views, **fields):
    """Classifier of a plugin that imports UFM's ``conf`` into ``<views>/conf``."""
    imported = {
        "name": "ufm-conf",
        "from": "ufm/conf",
        "destination": str(views / "conf"),
    }
    imported.update(fields)
    classifier = Classifier.from_dict(
        {
            "schemaVersion": 2,
            "deploymentId": "fabric-a",
            "owner": "plugin:warden",
            "imports": [imported],
        },
        view_roots=[str(views)],
    )
    return classifier, classifier.imports[0]


def _run(store, views, **fields):
    classifier, imported = _plugin(views, **fields)
    return import_once(store, classifier, imported)


@pytest.mark.parametrize("mixed", [True, False])
def test_sqlite_member_refuses_entire_export_even_when_excluded(any_store, views, tmp_path, mixed):
    import sqlite3

    root = tmp_path / "source"
    root.mkdir()
    db = sqlite3.connect(root / "private")
    db.execute("CREATE TABLE t (v TEXT)")
    db.close()
    members = [{"path": "private", "handler": "sqlite"}]
    if mixed:
        (root / "sample.db").write_bytes(b"plain")
        members.append({"path": "sample.db", "handler": "blob"})
    config = Classifier.from_dict(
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
    pub = Publisher(
        config,
        any_store,
        ufm_version="7.0.1",
        written_by="test",
        claimant="ns/release/ufm",
        pod_uid="p1",
    )
    mirror = Mirror(config, any_store, "7.0.1", "test", publisher=pub)
    assert mirror._start_publisher()
    assert mirror.full_scan().succeeded
    with pytest.raises(ImportFailed) as error:
        _run(any_store, views, include=["sample.db"] if mixed else ["private"])
    assert error.value.reason == subscriber.REASON_CONFIG
    assert not (views / "conf").exists()
    if mixed:
        # Removing SQLite lets the ordinary blob through despite its extension.
        members.pop(0)
        config = Classifier.from_dict(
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
        mirror._arm = lambda _resolver, _handler: None
        mirror.reload(config)
        assert mirror.full_scan().succeeded
        _run(any_store, views)
        assert (views / "conf/sample.db").read_bytes() == b"plain"


def _run_at(store, views, destination):
    """Run the import with a destination that classifier validation refuses."""
    classifier, imported = _plugin(views)
    return import_once(store, classifier, dataclasses.replace(imported, destination=destination))


def _snapshot(root):
    """``{relative path: (sha256, mode)}`` of every file below ``root``, links included."""
    out = {}
    for base, _dirs, names in os.walk(root):
        for name in names:
            full = os.path.join(base, name)
            info = os.lstat(full)
            if stat.S_ISLNK(info.st_mode):
                out[os.path.relpath(full, root)] = ("link", os.readlink(full))
                continue
            with open(full, "rb") as handle:
                digest = hashlib.sha256(handle.read()).hexdigest()
            out[os.path.relpath(full, root)] = (digest, stat.S_IMODE(info.st_mode))
    return out


def _rewrite_manifest(store, change):
    """Store the manifest again after ``change(manifest)``, as its owner would."""
    body, meta = store.get(MANIFEST_KEY)
    manifest = Manifest.from_body(body, MANIFEST_KEY)
    change(manifest)
    new_body = manifest.to_body()
    meta.content_hash = wire.content_hash(new_body)
    meta.size_bytes = len(new_body)
    store.put(MANIFEST_KEY, new_body, meta)


def _rewrite_body(store, stored_path, body=None, **meta_fields):
    """Overwrite one stored body or its metadata, keeping the pair consistent."""
    key = PREFIX + stored_path
    old_body, meta = store.get(key)
    body = old_body if body is None else body
    meta.content_hash = wire.content_hash(body)
    meta.size_bytes = len(body)
    for name, value in meta_fields.items():
        setattr(meta, name, value)
    store.put(key, body, meta)


def _staging(views):
    return views / subscriber.PRIVATE_DIR / subscriber.STAGING_DIR / "ufm-conf"


class TestImport:
    def test_view_matches_the_export_byte_for_byte(self, owner, views):
        result = _run(owner.store, views)

        assert _snapshot(views / "conf") == _snapshot(owner.root)
        assert sorted(result.created) == ["a.conf", "tree/sub/y", "tree/x"]
        assert (result.updated, result.removed, result.unchanged) == ((), (), 0)
        manifest = read_manifest(owner.store, UFM, "conf")
        assert (result.epoch, result.revision) == (manifest.epoch, manifest.revision)

    def test_modes_are_applied_as_the_owner_recorded_them(self, owner, views):
        _run(owner.store, views)

        assert stat.S_IMODE(os.stat(views / "conf" / "a.conf").st_mode) == 0o640
        assert stat.S_IMODE(os.stat(views / "conf" / "tree" / "sub" / "y").st_mode) == 0o600

    def test_file_mode_of_the_import_overrides_the_owner_mode(self, owner, views):
        _run(owner.store, views, fileMode="0444")

        modes = {mode for _digest, mode in _snapshot(views / "conf").values()}
        assert modes == {0o444}

    @pytest.mark.parametrize("special", [0o4000, 0o2000, 0o1000])
    def test_setuid_setgid_and_sticky_bits_never_reach_the_view(self, owner, views, special):
        """A rewritten manifest asks for them; the root sidecar must not apply them."""

        def add_bit(manifest):
            for name, entry in list(manifest.files.items()):
                manifest.files[name] = dataclasses.replace(entry, mode=entry.mode | special)

        _rewrite_manifest(owner.store, add_bit)
        _run(owner.store, views)

        modes = {mode for _digest, mode in _snapshot(views / "conf").values()}
        assert modes
        assert all(mode & 0o7000 == 0 for mode in modes)
        assert stat.S_IMODE(os.stat(views / "conf" / "a.conf").st_mode) == 0o640

    def test_setuid_file_mode_of_the_import_is_not_applied(self, owner, views):
        _run(owner.store, views, fileMode="4755")

        modes = {mode for _digest, mode in _snapshot(views / "conf").values()}
        assert modes == {0o755}

    def test_second_pass_changes_nothing(self, owner, views):
        _run(owner.store, views)
        before = {p: os.stat(views / "conf" / p).st_ino for p in _snapshot(views / "conf")}

        result = _run(owner.store, views)

        assert not result.changed
        assert result.unchanged == 3
        after = {p: os.stat(views / "conf" / p).st_ino for p in _snapshot(views / "conf")}
        assert after == before

    def test_changed_file_is_updated_and_the_others_are_left(self, owner, views):
        _run(owner.store, views)
        untouched = os.stat(views / "conf" / "tree" / "x").st_ino
        (owner.root / "a.conf").write_bytes(b"two, longer")
        owner.publish()

        result = _run(owner.store, views)

        assert result.updated == ("a.conf",)
        assert result.created == ()
        assert (views / "conf" / "a.conf").read_bytes() == b"two, longer"
        assert os.stat(views / "conf" / "tree" / "x").st_ino == untouched

    def test_mode_change_alone_does_not_rewrite_the_file(self, owner, views):
        _run(owner.store, views, fileMode="0644")
        inode = os.stat(views / "conf" / "a.conf").st_ino

        result = _run(owner.store, views, fileMode="0400")

        assert not result.changed
        info = os.stat(views / "conf" / "a.conf")
        assert (info.st_ino, stat.S_IMODE(info.st_mode)) == (inode, 0o400)

    def test_file_the_owner_deleted_is_removed_after_the_new_files_are_in_place(self, owner, views):
        _run(owner.store, views)
        (owner.root / "tree" / "new").write_bytes(b"new")
        owner.delete("tree/x")

        result = _run(owner.store, views)

        assert result.created == ("tree/new",)
        assert result.removed == ("tree/x",)
        assert _snapshot(views / "conf") == _snapshot(owner.root)

    def test_file_changed_by_hand_in_the_view_is_repaired(self, owner, views):
        _run(owner.store, views)
        os.chmod(views / "conf" / "a.conf", 0o600)
        (views / "conf" / "a.conf").write_bytes(b"edited")
        (views / "conf" / "stray").write_bytes(b"not from the owner")

        result = _run(owner.store, views)

        assert result.updated == ("a.conf",)
        assert result.removed == ("stray",)
        assert _snapshot(views / "conf") == _snapshot(owner.root)

    def test_include_selects_the_files_to_copy(self, owner, views):
        result = _run(owner.store, views, include=["tree/sub", "*.conf"])

        assert sorted(result.created) == ["a.conf", "tree/sub/y"]
        assert sorted(_snapshot(views / "conf")) == ["a.conf", "tree/sub/y"]

    @pytest.mark.parametrize(
        ("pattern", "path", "selected"),
        [
            ("a.conf", "a.conf", True),
            ("a.conf", "b.conf", False),
            ("a.conf", "sub/a.conf", False),
            # "*" also matches "/": a pattern is not anchored to one directory.
            ("*.conf", "a.conf", True),
            ("*.conf", "sub/a.conf", True),
            ("tree/*", "tree/x", True),
            ("tree/*", "tree/sub/a.conf", True),
            ("tree/*.conf", "tree/sub/a.conf", True),
            # A pattern that names a directory selects everything below it.
            ("tree", "tree/sub/a.conf", True),
            ("tree/", "tree/x", True),
            ("tree", "tree2/x", False),
            ("tree/sub", "tree/x", False),
            # Matching is case sensitive.
            ("*.conf", "A.CONF", False),
        ],
    )
    def test_include_patterns(self, pattern, path, selected):
        assert subscriber._selected(path, (pattern,)) is selected

    def test_no_include_selects_every_file(self):
        assert subscriber._selected("any/path", ())

    def test_file_that_include_no_longer_selects_is_removed(self, owner, views):
        _run(owner.store, views)

        result = _run(owner.store, views, include=["a.conf"])

        assert sorted(result.removed) == ["tree/sub/y", "tree/x"]
        assert sorted(_snapshot(views / "conf")) == ["a.conf"]

    def test_directory_that_became_a_file_and_back(self, any_store, tmp_path, views):
        root = tmp_path / "ufm"
        (root / "tree").mkdir(parents=True)
        (root / "a.conf").write_bytes(b"one")
        (root / "tree" / "x").write_bytes(b"xx")
        owner = Owner(root, any_store)
        owner.publish()
        _run(any_store, views)

        # The owner now lists "tree/x/deep" where "tree/x" was a file.
        def nest(manifest):
            manifest.files["tree/x/deep"] = manifest.files.pop("tree/x")
            manifest.files["tree/x/deep"].key = PREFIX + "tree/x"
            manifest.revision += 1

        _rewrite_manifest(any_store, nest)
        _rewrite_body(any_store, "tree/x", path="tree/x/deep")
        result = _run(any_store, views)
        assert result.created == ("tree/x/deep",)
        # The file that was in the way is removed, and counted as such.
        assert result.removed == ("tree/x",)
        assert (views / "conf" / "tree" / "x" / "deep").read_bytes() == b"xx"

        # And back: "tree/x" is a file again.
        def flatten(manifest):
            manifest.files["tree/x"] = manifest.files.pop("tree/x/deep")
            manifest.files["tree/x"].key = None
            manifest.revision += 1

        _rewrite_manifest(any_store, flatten)
        _rewrite_body(any_store, "tree/x", path="tree/x")
        result = _run(any_store, views)
        assert result.created == ("tree/x",)
        # The files below the directory that the file replaces are counted too.
        assert result.removed == ("tree/x/deep",)
        assert (views / "conf" / "tree" / "x").read_bytes() == b"xx"


class TestNothingIsAppliedOnFailure:
    """One bad file fails the whole import and leaves the view as it was."""

    @pytest.fixture
    def applied(self, owner, views):
        """A view of the first revision, and an owner that has since moved on."""
        _run(owner.store, views)
        before = _snapshot(views / "conf")
        (owner.root / "a.conf").write_bytes(b"two")
        (owner.root / "tree" / "new").write_bytes(b"new")
        owner.delete("tree/x")
        return before

    def _assert_unchanged(self, owner, views, before, reason):
        with pytest.raises(ImportFailed) as failure:
            _run(owner.store, views)
        assert failure.value.reason == reason
        assert failure.value.name == "ufm-conf"
        assert _snapshot(views / "conf") == before
        assert os.listdir(_staging(views)) == []

    def test_hash_mismatch(self, owner, views, applied):
        _rewrite_body(owner.store, "tree/new", body=b"NEW")

        self._assert_unchanged(owner, views, applied, subscriber.REASON_BODY_MISMATCH)

    def test_size_mismatch(self, owner, views, applied):
        def lie(manifest):
            manifest.files["tree/new"].size += 1

        _rewrite_manifest(owner.store, lie)

        self._assert_unchanged(owner, views, applied, subscriber.REASON_BODY_MISMATCH)

    def test_body_missing(self, owner, views, applied):
        owner.store.delete(PREFIX + "tree/new")

        self._assert_unchanged(owner, views, applied, subscriber.REASON_BODY_MISSING)

    def test_body_without_owner_fields(self, owner, views, applied):
        _rewrite_body(owner.store, "a.conf", schema_version=1)

        self._assert_unchanged(owner, views, applied, subscriber.REASON_BODY_MISMATCH)

    def test_body_that_disagrees_with_its_own_metadata(self, owner, views, applied):
        # Stored with a put that does not check the pair, as a damaged object is.
        key = PREFIX + "tree/new"
        _body, meta = owner.store.get(key)
        meta.revision += 1  # even when it claims to be newer than the manifest
        real_get = owner.store.get
        owner.store.get = lambda k: (b"damaged", meta) if k == key else real_get(k)

        self._assert_unchanged(owner, views, applied, subscriber.REASON_BODY_MISMATCH)

    @pytest.mark.parametrize("ahead", [(0, 1), (1, 0), (1, -1)])
    def test_body_newer_than_the_manifest_is_a_publication_in_flight(
        self, owner, views, applied, ahead, caplog
    ):
        """The owner wrote the next body and has not written its manifest yet."""
        manifest = read_manifest(owner.store, UFM, "conf")
        _rewrite_body(
            owner.store,
            "tree/new",
            body=b"the next content",
            epoch=manifest.epoch + ahead[0],
            revision=manifest.revision + ahead[1],
        )

        with caplog.at_level(logging.INFO, logger="state_mirror.subscriber"):
            self._assert_unchanged(owner, views, applied, subscriber.REASON_PUBLISH_IN_FLIGHT)
        # Not an error: it ends with the owner's next manifest write.
        assert [record.levelno for record in caplog.records] == [logging.INFO]

    @pytest.mark.parametrize("behind", [(0, 0), (0, -1), (-1, 5)])
    def test_other_content_that_is_not_newer_is_a_mismatch(self, owner, views, applied, behind):
        """Also a body of an earlier epoch: its publisher has been replaced."""
        manifest = read_manifest(owner.store, UFM, "conf")
        _rewrite_body(
            owner.store,
            "tree/new",
            body=b"other content",
            epoch=manifest.epoch + behind[0],
            revision=manifest.revision + behind[1],
        )

        self._assert_unchanged(owner, views, applied, subscriber.REASON_BODY_MISMATCH)

    def test_newer_body_of_another_file_is_a_mismatch(self, owner, views, applied):
        manifest = read_manifest(owner.store, UFM, "conf")
        _rewrite_body(
            owner.store, "tree/new", body=b"x", path="a.conf", revision=manifest.revision + 1
        )

        self._assert_unchanged(owner, views, applied, subscriber.REASON_BODY_MISMATCH)

    def test_manifest_of_a_newer_schema(self, owner, views, applied):
        body, meta = owner.store.get(MANIFEST_KEY)
        data = json.loads(body)
        data["schema_version"] += 1
        body = json.dumps(data).encode()
        meta.content_hash = wire.content_hash(body)
        meta.size_bytes = len(body)
        owner.store.put(MANIFEST_KEY, body, meta)

        self._assert_unchanged(owner, views, applied, subscriber.REASON_MANIFEST)

    def test_manifest_back_at_revision_zero_does_not_empty_the_view(self, owner, views, applied):
        """What a publisher writes at its first start, before it scanned its files."""

        def reset(manifest):
            manifest.files.clear()
            manifest.revision = 0

        _rewrite_manifest(owner.store, reset)

        self._assert_unchanged(owner, views, applied, subscriber.REASON_NOT_PUBLISHED)

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("deployment_id", "fabric-b"),
            ("owner", "plugin:other"),
            ("export", "opensm"),
            ("path", "tree/x"),
        ],
    )
    def test_body_of_another_file(self, owner, views, applied, field, value):
        _rewrite_body(owner.store, "a.conf", **{field: value})

        self._assert_unchanged(owner, views, applied, subscriber.REASON_BODY_MISMATCH)

    def test_backend_failure_while_reading_a_body(self, owner, views, applied, monkeypatch):
        real_get = owner.store.get

        def get(key):
            if key == PREFIX + "tree/new":
                raise wire.WireError(f"{key}: read failed", reason="timeout")
            return real_get(key)

        monkeypatch.setattr(owner.store, "get", get)

        self._assert_unchanged(owner, views, applied, subscriber.REASON_BACKEND)

    def test_backend_failure_while_reading_the_manifest(self, owner, views, applied, monkeypatch):
        def get(key):
            raise wire.WireError(f"{key}: read failed", reason="connection")

        monkeypatch.setattr(owner.store, "get", get)

        self._assert_unchanged(owner, views, applied, subscriber.REASON_BACKEND)

    def test_corrupt_manifest(self, owner, views, applied):
        _body, meta = owner.store.get(MANIFEST_KEY)
        body = b"{not json"
        meta.content_hash = wire.content_hash(body)
        meta.size_bytes = len(body)
        owner.store.put(MANIFEST_KEY, body, meta)

        self._assert_unchanged(owner, views, applied, subscriber.REASON_MANIFEST)

    def test_export_that_is_withheld(self, owner, views, applied):
        """The ownership claim is rejected: the owner keeps its list for restore only."""

        def withhold(manifest):
            manifest.withheld = True
            manifest.revision += 1

        _rewrite_manifest(owner.store, withhold)

        self._assert_unchanged(owner, views, applied, subscriber.REASON_NOT_PUBLISHED)

    def test_manifest_missing(self, owner, views, applied):
        owner.store.delete(MANIFEST_KEY)

        self._assert_unchanged(owner, views, applied, subscriber.REASON_NOT_PUBLISHED)

    def test_first_import_of_an_export_nobody_published(self, any_store, views):
        with pytest.raises(ImportFailed) as failure:
            _run(any_store, views)

        assert failure.value.reason == subscriber.REASON_NOT_PUBLISHED
        assert not (views / "conf").exists()


class TestBodyRevision:
    def test_same_content_written_again_at_a_later_revision_is_accepted(self, owner, views):
        """A rescan writes an unchanged file again; the manifest keeps its entry."""
        manifest = read_manifest(owner.store, UFM, "conf")
        _rewrite_body(owner.store, "a.conf", revision=manifest.revision + 7)

        result = _run(owner.store, views)

        assert "a.conf" in result.created
        assert _snapshot(views / "conf") == _snapshot(owner.root)


class TestFirstPublication:
    """Revision 0 is "not scanned yet"; an empty export is published as revision 1."""

    @pytest.fixture
    def started(self, any_store, tmp_path):
        """An owner whose sidecar has started and has not scanned its files."""
        root = tmp_path / "ufm"
        (root / "tree").mkdir(parents=True)
        return Owner(root, any_store)

    def test_manifest_written_at_the_owner_start_is_not_applied(self, started, views):
        manifest = read_manifest(started.store, UFM, "conf")
        assert (manifest.revision, manifest.files) == (0, {})

        with pytest.raises(ImportFailed) as failure:
            _run(started.store, views)

        assert failure.value.reason == subscriber.REASON_NOT_PUBLISHED
        assert os.listdir(views) == []

    def test_export_without_files_is_published_by_the_first_scan(self, started, views):
        manifest = started.publish()
        assert (manifest.revision, manifest.files) == (1, {})

        result = _run(started.store, views)

        assert not result.changed
        assert (result.epoch, result.revision) == (manifest.epoch, 1)
        assert os.listdir(views / "conf") == []

    def test_scan_after_the_first_does_not_write_an_unchanged_manifest(self, started):
        started.publish()

        assert started.publish().revision == 1

    def test_export_the_owner_emptied_empties_the_view(self, owner, views):
        _run(owner.store, views)
        for path in ("a.conf", "tree/x", "tree/sub/y"):
            manifest = owner.delete(path)
        assert manifest.files == {}

        result = _run(owner.store, views)

        assert sorted(result.removed) == ["a.conf", "tree/sub/y", "tree/x"]
        assert _snapshot(views / "conf") == {}


class _RefusingStore:
    """A store on which every write of the keys in ``refused`` fails."""

    def __init__(self, store):
        self._store = store
        self.refused = set()

    def __getattr__(self, name):
        return getattr(self._store, name)

    def put(self, key, body, meta, *args, **kwargs):
        if key in self.refused:
            raise wire.WireError(f"{key}: encoded object exceeds the limit", reason="toolarge")
        return self._store.put(key, body, meta, *args, **kwargs)


class TestIncompleteManifest:
    """The owner could not publish a file: its manifest lists the others and says so."""

    @pytest.fixture
    def store(self, any_store):
        return _RefusingStore(any_store)

    @pytest.fixture
    def owner(self, store, tmp_path):
        root = tmp_path / "ufm"
        (root / "tree" / "sub").mkdir(parents=True)
        (root / "a.conf").write_bytes(b"one")
        (root / "tree" / "x").write_bytes(b"xx")
        (root / "tree" / "sub" / "y").write_bytes(b"yyy")
        owner = Owner(root, store)
        owner.publish()
        return owner

    def _scan(self, owner):
        owner.mirror.full_scan()
        return read_manifest(owner.store, UFM, "conf")

    def test_scan_without_a_failure_marks_the_manifest_complete(self, owner):
        assert read_manifest(owner.store, UFM, "conf").complete is True

    def test_file_that_cannot_be_published_marks_the_manifest_incomplete(self, owner, store):
        before = read_manifest(owner.store, UFM, "conf")
        (owner.root / "tree" / "new").write_bytes(b"new")
        store.refused = {PREFIX + "tree/new"}

        manifest = self._scan(owner)

        assert manifest.complete is False
        assert "tree/new" not in manifest.files
        assert manifest.revision == before.revision + 1

        # The same failure again changes nothing: no manifest write per scan.
        assert self._scan(owner).revision == manifest.revision

        store.refused = set()
        manifest = self._scan(owner)
        assert manifest.complete is True
        assert "tree/new" in manifest.files

    def test_file_that_cannot_be_read_marks_the_manifest_incomplete(self, owner):
        if os.geteuid() == 0:
            pytest.skip("root reads a file of any mode")
        (owner.root / "tree" / "secret").write_bytes(b"s")
        os.chmod(owner.root / "tree" / "secret", 0)
        try:
            manifest = self._scan(owner)
        finally:
            os.chmod(owner.root / "tree" / "secret", 0o600)

        assert manifest.complete is False
        assert "tree/secret" not in manifest.files
        assert self._scan(owner).complete is True

    def test_incomplete_manifest_adds_and_updates_and_removes_nothing(self, owner, store, views):
        _run(owner.store, views)
        (views / "conf" / "stray").write_bytes(b"stray")
        (owner.root / "a.conf").write_bytes(b"two")
        (owner.root / "tree" / "added").write_bytes(b"added")
        (owner.root / "tree" / "new").write_bytes(b"new")
        store.refused = {PREFIX + "tree/new"}
        owner.mirror._mark_delete(
            owner.mirror._resolver.resolve(str(owner.root / "tree" / "x")),
            str(owner.root / "tree" / "x"),
        )
        (owner.root / "tree" / "x").unlink()
        manifest = self._scan(owner)
        assert manifest.complete is False
        # The deletion of tree/x waits while a write of its export is owed.
        assert sorted(manifest.files) == ["a.conf", "tree/added", "tree/sub/y", "tree/x"]

        result = _run(owner.store, views)

        assert result.complete is False
        assert (result.created, result.updated, result.removed) == (
            ("tree/added",),
            ("a.conf",),
            (),
        )
        conf = views / "conf"
        assert (conf / "a.conf").read_bytes() == b"two"
        # Neither the file the owner deleted nor a stray one is removed yet.
        assert (conf / "tree" / "x").read_bytes() == b"xx"
        assert (conf / "stray").read_bytes() == b"stray"

        store.refused = set()
        assert self._scan(owner).complete is True
        result = _run(owner.store, views)

        assert result.complete is True
        assert result.created == ("tree/new",)
        assert sorted(result.removed) == ["stray", "tree/x"]
        assert _snapshot(conf) == _snapshot(owner.root)

    def _incomplete_with(self, owner, store, change):
        """Publish ``change`` together with a file that cannot be published."""
        change(owner)
        (owner.root / "tree" / "new").write_bytes(b"new")
        store.refused = {PREFIX + "tree/new"}
        manifest = self._scan(owner)
        assert manifest.complete is False
        return manifest

    def _refused_then_applied(self, owner, store, views, before):
        with pytest.raises(ImportFailed) as failed:
            _run(owner.store, views)
        assert failed.value.reason == subscriber.REASON_INCOMPLETE
        assert _snapshot(views / "conf") == before
        assert os.listdir(_staging(views)) == []

        store.refused = set()
        # The first scan may find that the manifest was changed under it, and
        # reads it again; the next one writes the complete one.
        self._scan(owner)
        assert self._scan(owner).complete is True
        _run(owner.store, views)
        assert _snapshot(views / "conf") == _snapshot(owner.root)

    def test_incomplete_manifest_does_not_replace_a_directory_by_a_file(self, owner, store, views):
        """It would remove the directory and the files below it."""
        _run(owner.store, views)
        before = _snapshot(views / "conf")

        self._incomplete_with(owner, store, _directory_becomes_a_file)
        manifest = read_manifest(owner.store, UFM, "conf")
        assert "tree/sub" in manifest.files
        assert "tree/sub/y" not in manifest.files

        self._refused_then_applied(owner, store, views, before)
        assert (views / "conf" / "tree" / "sub").read_bytes() == b"a file now"

    def test_incomplete_manifest_does_not_replace_a_file_by_a_directory(self, owner, store, views):
        """It would remove the file that is where the directory must be."""
        _run(owner.store, views)
        before = _snapshot(views / "conf")

        self._incomplete_with(owner, store, _file_becomes_a_directory)
        manifest = read_manifest(owner.store, UFM, "conf")
        assert "tree/x/z" in manifest.files
        assert "tree/x" not in manifest.files

        self._refused_then_applied(owner, store, views, before)
        assert (views / "conf" / "tree" / "x" / "z").read_bytes() == b"below"

    def test_manifest_that_lists_a_file_and_a_path_below_it_changes_nothing(
        self, owner, store, views
    ):
        """A list that holds a path and one below it, however it came to be."""
        _run(owner.store, views)
        before = _snapshot(views / "conf")

        listed = read_manifest(owner.store, UFM, "conf").files["tree/sub/y"]
        self._incomplete_with(owner, store, _directory_becomes_a_file)
        # The owner no longer writes both names; another writer (or an older
        # release) might, and the subscriber must still refuse the list.
        _rewrite_manifest(owner.store, lambda m: m.files.update({"tree/sub/y": listed}))
        manifest = read_manifest(owner.store, UFM, "conf")
        assert {"tree/sub", "tree/sub/y"} <= set(manifest.files)

        with pytest.raises(ImportFailed) as failed:
            _run(owner.store, views)
        assert failed.value.reason == subscriber.REASON_PATH
        assert _snapshot(views / "conf") == before
        assert os.listdir(_staging(views)) == []

        store.refused = set()
        self._scan(owner)  # reads the changed manifest again
        assert self._scan(owner).complete is True
        _run(owner.store, views)
        assert (views / "conf" / "tree" / "sub").read_bytes() == b"a file now"

    def test_incomplete_manifest_leaves_an_empty_directory(self, owner, store, views):
        _run(owner.store, views)

        self._incomplete_with(owner, store, lambda owner: _mark_deleted(owner, "tree/sub/y"))
        _run(owner.store, views)
        assert (views / "conf" / "tree" / "sub" / "y").read_bytes() == b"yyy"

        store.refused = set()
        self._scan(owner)
        _run(owner.store, views)
        assert not (views / "conf" / "tree" / "sub").exists()

    def test_first_import_from_an_incomplete_manifest_says_so(self, owner, store, views):
        (owner.root / "tree" / "new").write_bytes(b"new")
        store.refused = {PREFIX + "tree/new"}
        self._scan(owner)

        result = _run(owner.store, views)

        assert result.complete is False
        assert sorted(result.created) == ["a.conf", "tree/sub/y", "tree/x"]

    def test_manifest_without_the_mark_is_not_complete(self, owner):
        """As a manifest written before the mark existed."""
        body, _meta = owner.store.get(MANIFEST_KEY)
        data = json.loads(body)
        del data["complete"]

        assert Manifest.from_body(json.dumps(data).encode(), MANIFEST_KEY).complete is False

    def test_restarted_publisher_keeps_the_mark_until_its_scan(self, owner, store):
        restarted = Owner(owner.root, store)
        manifest = read_manifest(store, UFM, "conf")
        assert (manifest.epoch, manifest.complete) == (2, True)

        (owner.root / "tree" / "new").write_bytes(b"new")
        store.refused = {PREFIX + "tree/new"}
        restarted.mirror.full_scan()
        Owner(owner.root, store)  # and the next start keeps "incomplete"

        assert read_manifest(store, UFM, "conf").complete is False

    def test_export_that_left_the_classifier_empties_the_view(self, owner, views):
        """Its empty manifest is complete: the files are gone on purpose."""
        _run(owner.store, views)
        other = Classifier.from_dict(
            {
                "schemaVersion": 2,
                "deploymentId": "fabric-a",
                "owner": "ufm",
                "retiredExports": ["conf"],
                "exports": [
                    {
                        "name": "other",
                        "root": str(owner.root / "tree"),
                        "sharedRoot": "/opt/ufm/files/other",
                        "members": [{"path": "x", "handler": "blob"}],
                    }
                ],
            }
        )
        owner.mirror.reload(other)
        owner.mirror.full_scan()
        manifest = read_manifest(owner.store, UFM, "conf")
        assert (manifest.files, manifest.complete) == ({}, True)

        result = _run(owner.store, views)

        assert sorted(result.removed) == ["a.conf", "tree/sub/y", "tree/x"]

    def _other_export(self, owner):
        return Classifier.from_dict(
            {
                "schemaVersion": 2,
                "deploymentId": "fabric-a",
                "owner": "ufm",
                "retiredExports": ["conf"],
                "exports": [
                    {
                        "name": "other",
                        "root": str(owner.root / "tree"),
                        "sharedRoot": "/opt/ufm/files/other",
                        "members": [{"path": "x", "handler": "blob"}],
                    }
                ],
            }
        )

    def _empty_incomplete(self, owner):
        """The manifest of ``conf`` is empty and not complete: a reader removes nothing."""
        publisher = owner.mirror._publisher
        state = publisher._exports["conf"]
        state.files = {}
        state.complete = False
        state.dirty = True
        publisher.commit()
        manifest = read_manifest(owner.store, UFM, "conf")
        assert (manifest.files, manifest.complete) == ({}, False)

    def test_empty_incomplete_export_removed_by_a_reload_is_published_as_complete(
        self, owner, views
    ):
        _run(owner.store, views)
        self._empty_incomplete(owner)

        owner.mirror.reload(self._other_export(owner))
        owner.mirror._publisher.commit()

        manifest = read_manifest(owner.store, UFM, "conf")
        assert (manifest.files, manifest.complete) == ({}, True)
        assert sorted(_run(owner.store, views).removed) == ["a.conf", "tree/sub/y", "tree/x"]

    def test_empty_incomplete_export_missing_from_the_classifier_at_start_becomes_complete(
        self, owner, views
    ):
        _run(owner.store, views)
        self._empty_incomplete(owner)

        publisher = Publisher(
            self._other_export(owner),
            owner.store,
            ufm_version="7.0.1",
            written_by="state-mirror:test",
            claimant="ns/release/ufm",
            pod_uid="pod-2",
            delete_grace_s=0.0,
        )
        mirror = Mirror(
            self._other_export(owner),
            owner.store,
            "7.0.1",
            "state-mirror:test",
            state=HealthState(allow_poll_only=True),
            publisher=publisher,
        )
        assert mirror._start_publisher()
        publisher.commit()

        manifest = read_manifest(owner.store, UFM, "conf")
        assert (manifest.files, manifest.complete) == ({}, True)

    def test_member_changed_by_a_reload_keeps_its_files_listed_until_it_is_scanned(
        self, owner, views
    ):
        _run(owner.store, views)
        changed = Classifier.from_dict(
            {
                "schemaVersion": 2,
                "deploymentId": "fabric-a",
                "owner": "ufm",
                "exports": [
                    {
                        "name": "conf",
                        "root": str(owner.root),
                        "sharedRoot": "/opt/ufm/files/conf",
                        "members": [
                            {"path": "a.conf", "handler": "blob"},
                            {"path": "tree", "handler": "directory", "recursive": False},
                        ],
                    }
                ],
            }
        )
        owner.mirror.reload(changed)
        owner.mirror._publisher.commit()
        # The files of the changed member stay listed (with their old content)
        # until the scan has published them again, so nothing looks gone.
        manifest = read_manifest(owner.store, UFM, "conf")
        assert sorted(manifest.files) == ["a.conf", "tree/sub/y", "tree/x"]
        result = _run(owner.store, views)
        assert result.removed == ()
        assert (views / "conf" / "tree" / "x").read_bytes() == b"xx"

        owner.mirror.full_scan()
        manifest = read_manifest(owner.store, UFM, "conf")
        assert (sorted(manifest.files), manifest.complete) == (["a.conf", "tree/x"], True)
        assert _run(owner.store, views).removed == ("tree/sub/y",)

    def test_file_that_vanished_unobserved_after_a_reload_stays_listed(self, owner, views):
        """A listed file whose source is gone, with no delete seen, is not dropped."""
        _run(owner.store, views)
        changed = Classifier.from_dict(
            {
                "schemaVersion": 2,
                "deploymentId": "fabric-a",
                "owner": "ufm",
                "exports": [
                    {
                        "name": "conf",
                        "root": str(owner.root),
                        "sharedRoot": "/opt/ufm/files/conf",
                        "members": [
                            {"path": "a.conf", "handler": "blob"},
                            {"path": "tree", "handler": "directory", "recursive": False},
                        ],
                    }
                ],
            }
        )
        owner.mirror.reload(changed)
        (owner.root / "tree" / "x").unlink()  # no watcher event: nobody saw it
        owner.mirror.full_scan()

        manifest = read_manifest(owner.store, UFM, "conf")
        # tree/sub/y is out of the member's scope and leaves; tree/x is only
        # missing, so the next pod can still restore it from its stored body.
        assert sorted(manifest.files) == ["a.conf", "tree/x"]

    def test_file_replaced_by_a_directory_while_no_delete_was_seen(self, owner, views):
        """Both ``tree/x`` and ``tree/x/z`` would be listed: no reader can apply that."""
        _run(owner.store, views)
        (owner.root / "tree" / "x").unlink()  # no watcher event: nobody saw it
        (owner.root / "tree" / "x").mkdir()
        (owner.root / "tree" / "x" / "z").write_bytes(b"zz")
        owner.mirror.full_scan()

        manifest = read_manifest(owner.store, UFM, "conf")
        assert sorted(manifest.files) == ["a.conf", "tree/sub/y", "tree/x/z"]
        _run(owner.store, views)
        assert (views / "conf" / "tree" / "x" / "z").read_bytes() == b"zz"

    def test_directory_replaced_by_a_file_while_no_delete_was_seen(self, owner, views):
        _run(owner.store, views)
        shutil.rmtree(owner.root / "tree" / "sub")  # no watcher event
        (owner.root / "tree" / "sub").write_bytes(b"now a file")
        owner.mirror.full_scan()

        manifest = read_manifest(owner.store, UFM, "conf")
        assert sorted(manifest.files) == ["a.conf", "tree/sub", "tree/x"]
        assert (views / "conf" / "tree" / "sub" / "y").exists()
        _run(owner.store, views)
        assert (views / "conf" / "tree" / "sub").read_bytes() == b"now a file"

    def test_file_outside_the_new_scope_leaves_the_list_even_when_it_is_gone(self, owner, views):
        """``recursive`` turned off: no later scan reaches ``tree/sub/y``, so it goes now."""
        _run(owner.store, views)
        changed = Classifier.from_dict(
            {
                "schemaVersion": 2,
                "deploymentId": "fabric-a",
                "owner": "ufm",
                "exports": [
                    {
                        "name": "conf",
                        "root": str(owner.root),
                        "sharedRoot": "/opt/ufm/files/conf",
                        "members": [
                            {"path": "a.conf", "handler": "blob"},
                            {"path": "tree", "handler": "directory", "recursive": False},
                        ],
                    }
                ],
            }
        )
        owner.mirror.reload(changed)
        (owner.root / "tree" / "sub" / "y").unlink()  # no watcher event
        owner.mirror.full_scan()

        manifest = read_manifest(owner.store, UFM, "conf")
        assert sorted(manifest.files) == ["a.conf", "tree/x"]

    def test_path_of_another_member_stays_listed_when_the_directory_member_settles(
        self, owner, views
    ):
        """``tree`` is not recursive any more; ``tree/sub/y`` is a member of its own."""
        _run(owner.store, views)
        changed = Classifier.from_dict(
            {
                "schemaVersion": 2,
                "deploymentId": "fabric-a",
                "owner": "ufm",
                "exports": [
                    {
                        "name": "conf",
                        "root": str(owner.root),
                        "sharedRoot": "/opt/ufm/files/conf",
                        "members": [
                            {"path": "a.conf", "handler": "blob"},
                            {"path": "tree", "handler": "directory", "recursive": False},
                            {"path": "tree/sub/y", "handler": "blob", "key": "own-y"},
                        ],
                    }
                ],
            }
        )
        owner.mirror.reload(changed)
        (owner.root / "tree" / "sub" / "y").unlink()  # no watcher event
        owner.mirror.full_scan()

        manifest = read_manifest(owner.store, UFM, "conf")
        assert "tree/sub/y" in manifest.files

    def test_path_that_no_member_scans_any_more_leaves_the_manifest(self, owner, views):
        """``tree`` and ``tree/sub`` are not recursive: neither reaches ``tree/sub/deep/z``."""
        (owner.root / "tree" / "sub" / "deep").mkdir()
        (owner.root / "tree" / "sub" / "deep" / "z").write_bytes(b"z")
        owner.publish()
        assert "tree/sub/deep/z" in read_manifest(owner.store, UFM, "conf").files
        changed = Classifier.from_dict(
            {
                "schemaVersion": 2,
                "deploymentId": "fabric-a",
                "owner": "ufm",
                "exports": [
                    {
                        "name": "conf",
                        "root": str(owner.root),
                        "sharedRoot": "/opt/ufm/files/conf",
                        "members": [
                            {"path": "a.conf", "handler": "blob"},
                            {"path": "tree", "handler": "directory", "recursive": False},
                            {
                                "path": "tree/sub",
                                "handler": "directory",
                                "recursive": False,
                                "key": "own-sub/",
                            },
                        ],
                    }
                ],
            }
        )
        owner.mirror.reload(changed)
        owner.mirror.full_scan()

        manifest = read_manifest(owner.store, UFM, "conf")
        assert "tree/sub/deep/z" not in manifest.files
        assert "tree/sub/y" in manifest.files

    def test_member_removed_by_a_reload_leaves_the_manifest_at_once(self, owner, views):
        _run(owner.store, views)
        changed = Classifier.from_dict(
            {
                "schemaVersion": 2,
                "deploymentId": "fabric-a",
                "owner": "ufm",
                "exports": [
                    {
                        "name": "conf",
                        "root": str(owner.root),
                        "sharedRoot": "/opt/ufm/files/conf",
                        "members": [
                            {"path": "a.conf", "handler": "blob"},
                        ],
                    }
                ],
            }
        )
        owner.mirror.reload(changed)
        owner.mirror._publisher.commit()
        # Nothing is left to publish for it: its files are gone from the export
        # and the list is the whole truth.
        manifest = read_manifest(owner.store, UFM, "conf")
        assert (sorted(manifest.files), manifest.complete) == (["a.conf"], True)

        result = _run(owner.store, views)
        assert sorted(result.removed) == ["tree/sub/y", "tree/x"]


def _mark_deleted(owner, relpath):
    """Delete a file at the owner, seen by its watcher, without publishing yet."""
    path = owner.root / relpath
    owner.mirror._mark_delete(owner.mirror._resolver.resolve(str(path)), str(path))
    path.unlink()


def _without(*paths):
    """A change of a manifest that takes ``paths`` out of its list."""

    def drop(manifest):
        for path in paths:
            del manifest.files[path]

    return drop


def _directory_becomes_a_file(owner):
    _mark_deleted(owner, "tree/sub/y")
    (owner.root / "tree" / "sub").rmdir()
    (owner.root / "tree" / "sub").write_bytes(b"a file now")


def _file_becomes_a_directory(owner):
    _mark_deleted(owner, "tree/x")
    (owner.root / "tree" / "x").mkdir()
    (owner.root / "tree" / "x" / "z").write_bytes(b"below")


def _directories(root):
    return sorted(
        os.path.relpath(os.path.join(base, name), root)
        for base, dirs, _names in os.walk(root)
        for name in dirs
    )


class TestPathChangesKind:
    """With a complete manifest the view follows a path that changed its kind."""

    def test_directory_that_became_a_file(self, owner, views):
        _run(owner.store, views)
        _directory_becomes_a_file(owner)
        owner.publish()

        result = _run(owner.store, views)

        assert result.complete is True
        assert _snapshot(views / "conf") == _snapshot(owner.root)
        assert (views / "conf" / "tree" / "sub").read_bytes() == b"a file now"

    def test_file_that_became_a_directory(self, owner, views):
        _run(owner.store, views)
        _file_becomes_a_directory(owner)
        owner.publish()

        _run(owner.store, views)

        assert _snapshot(views / "conf") == _snapshot(owner.root)
        assert _directories(views / "conf") == _directories(owner.root)


class TestEmptyDirectories:
    """A manifest lists files only: a directory without one is not in the view."""

    def test_directory_whose_last_file_was_deleted_is_removed(self, owner, views):
        _run(owner.store, views)

        owner.delete("tree/sub/y")
        result = _run(owner.store, views)

        assert result.removed == ("tree/sub/y",)
        assert _directories(views / "conf") == ["tree"]

    def test_every_directory_that_became_empty_is_removed_and_no_other(self, owner, views):
        deep = owner.root / "tree" / "a" / "b" / "c"
        deep.mkdir(parents=True)
        (deep / "file").write_bytes(b"deep")
        (owner.root / "tree" / "a" / "keep").write_bytes(b"keep")
        owner.publish()
        _run(owner.store, views)
        assert "tree/a/b/c" in _directories(views / "conf")

        owner.delete("tree/a/b/c/file")
        _run(owner.store, views)

        assert _directories(views / "conf") == ["tree", "tree/a", "tree/sub"]
        assert (views / "conf" / "tree" / "a" / "keep").read_bytes() == b"keep"

    def test_export_without_files_leaves_the_destination_empty_and_in_place(self, owner, views):
        _run(owner.store, views)
        inode = os.stat(views / "conf").st_ino

        for path in ("a.conf", "tree/x", "tree/sub/y"):
            owner.delete(path)
        result = _run(owner.store, views)

        assert sorted(result.removed) == ["a.conf", "tree/sub/y", "tree/x"]
        assert os.listdir(views / "conf") == []
        assert os.stat(views / "conf").st_ino == inode

    def test_file_that_comes_back_gets_its_directory_again(self, owner, views):
        _run(owner.store, views)
        owner.delete("tree/sub/y")
        _run(owner.store, views)

        (owner.root / "tree" / "sub" / "y").write_bytes(b"back")
        owner.publish()
        _run(owner.store, views)

        assert (views / "conf" / "tree" / "sub" / "y").read_bytes() == b"back"

    def test_empty_directory_made_by_hand_is_removed(self, owner, views):
        _run(owner.store, views)
        (views / "conf" / "tree" / "by-hand" / "deeper").mkdir(parents=True)

        _run(owner.store, views)

        assert _directories(views / "conf") == _directories(owner.root)

    def test_directory_that_cannot_be_removed_fails_the_pass(self, owner, views, monkeypatch):
        _run(owner.store, views)
        owner.delete("tree/sub/y")

        def refuse(name, dir_fd=None):
            raise PermissionError(errno.EACCES, "Permission denied", name)

        monkeypatch.setattr(os, "rmdir", refuse)
        with pytest.raises(ImportFailed) as failed:
            _run(owner.store, views)

        assert failed.value.reason == subscriber.REASON_LOCAL


class TestPassChanges:
    def test_a50_removal_before_second_unlink_failure(self, owner, views, monkeypatch):
        _run(owner.store, views)
        unlink = os.unlink
        calls = []

        def fail_second(name, **kwargs):
            calls.append(name)
            if len(calls) == 2:
                raise PermissionError(name)
            unlink(name, **kwargs)

        starts = []
        monkeypatch.setattr(os, "unlink", fail_second)
        with pytest.raises(ImportFailed) as failure:
            import_once(
                owner.store,
                *_plugin(views, include=["a.conf"]),
                before_change=lambda: starts.append(len(calls)),
            )
        assert starts == [0]
        assert calls == ["y", "x"]
        changes = failure.value.changes
        assert changes.removed == ["tree/sub/y"]
        assert not changes.created
        assert not changes.updated

    def test_a52_subtree_removed_before_rename_failure(self, owner, views, monkeypatch):
        _run(owner.store, views)
        _directory_becomes_a_file(owner)
        owner.publish()
        (views / "conf/tree/sub/extra").write_bytes(b"old")

        def fail_replace(*args, **kwargs):
            raise PermissionError("rename")

        monkeypatch.setattr(os, "replace", fail_replace)
        with pytest.raises(ImportFailed) as failure:
            _run(owner.store, views)
        assert failure.value.changes.removed == ["tree/sub/extra", "tree/sub/y"]
        assert not failure.value.changes.created
        assert not (views / "conf/tree/sub").exists()

    def test_a53_file_removed_before_mkdir_failure(self, owner, views, monkeypatch):
        _run(owner.store, views)
        _file_becomes_a_directory(owner)
        owner.publish()

        def fail_mkdir(name, *args, **kwargs):
            assert name == "x"
            raise PermissionError(name)

        monkeypatch.setattr(os, "mkdir", fail_mkdir)
        with pytest.raises(ImportFailed) as failure:
            _run(owner.store, views)
        assert failure.value.changes.removed == ["tree/x"]
        assert not failure.value.changes.created
        assert not (views / "conf/tree/x").exists()

    @pytest.mark.parametrize(
        ("operation", "nth"),
        [
            ("unlink", 1),  # _open_dir replaces the file tree/sub
            ("mkdir", 1),
            ("replace", 1),  # tree/sub/y
            ("unlink", 2),  # _empty_dir removes tree/x/a
            ("unlink", 3),  # and tree/x/nested/b
            ("rmdir", 1),  # _remove_tree removes nested
            ("rmdir", 2),  # and x
            ("replace", 2),  # tree/x
            ("replace", 3),  # update a.conf
            ("unlink", 4),  # _remove_unlisted removes obsolete
        ],
    )
    def test_a53a_failure_records_only_committed_paths(
        self, owner, views, monkeypatch, operation, nth
    ):
        _run(owner.store, views)
        root = views / "conf"
        (root / "a.conf").write_bytes(b"outdated")
        (root / "obsolete").touch()
        shutil.rmtree(root / "tree/sub")
        (root / "tree/sub").touch()
        (root / "tree/x").unlink()
        (root / "tree/x/nested").mkdir(parents=True)
        (root / "tree/x/a").touch()
        (root / "tree/x/nested/b").touch()
        before = _snapshot(root)
        starts = []
        original = getattr(os, operation)
        attempts = 0

        def fail_nth(*args, **kwargs):
            nonlocal attempts
            attempts += 1
            if attempts == nth:
                raise PermissionError("injected failure")
            return original(*args, **kwargs)

        monkeypatch.setattr(os, operation, fail_nth)
        with pytest.raises(ImportFailed, match="injected failure") as failure:
            import_once(
                owner.store, *_plugin(views), before_change=lambda: starts.append(_snapshot(root))
            )

        assert starts == [before]
        after = _snapshot(root)
        changes = failure.value.changes
        assert sorted(changes.created) == sorted(after.keys() - before.keys())
        assert sorted(changes.updated) == sorted(
            path for path in before.keys() & after.keys() if before[path] != after[path]
        )
        assert sorted(changes.removed) == sorted(before.keys() - after.keys())

    def test_a59_before_change_skips_staging_cleanup_and_chmod(self, owner, views):
        _run(owner.store, views)
        os.chmod(views / "conf/a.conf", 0o600)
        with open(os.path.join(_staging(views), "leftover"), "wb") as handle:
            handle.write(b"interrupted pass")
        result = import_once(
            owner.store, *_plugin(views), before_change=lambda: pytest.fail("no content change")
        )
        assert not result.changed
        assert os.listdir(_staging(views)) == []
        assert _snapshot(views / "conf") == _snapshot(owner.root)

    def test_a59a_first_rename_fails_under_guard(self, owner, views, monkeypatch):
        events = []

        @contextmanager
        def guard():
            events.append("enter")
            yield
            events.append("exit")

        def fail_rename(*args, **kwargs):
            events.append("rename")
            raise PermissionError("rename")

        monkeypatch.setattr(os, "replace", fail_rename)
        with pytest.raises(ImportFailed) as failure:
            import_once(
                owner.store,
                *_plugin(views),
                guard=guard,
                before_change=lambda: events.append("begin"),
            )
        assert events == ["enter", "begin", "rename", "exit"]
        changes = failure.value.changes
        assert not changes.created
        assert not changes.updated
        assert not changes.removed


class TestInterruptedUpdate:
    def test_failed_rename_leaves_a_view_the_next_pass_repairs(self, owner, views, monkeypatch):
        _run(owner.store, views)
        (owner.root / "a.conf").write_bytes(b"two")
        (owner.root / "tree" / "new").write_bytes(b"new")
        owner.delete("tree/x")
        real_replace = os.replace
        calls = []

        def replace(src, dst, **kwargs):
            calls.append(dst)
            if len(calls) == 2:
                raise OSError(errno.ENOSPC, "No space left on device")
            real_replace(src, dst, **kwargs)

        monkeypatch.setattr(subscriber.os, "replace", replace)
        with pytest.raises(ImportFailed) as failure:
            _run(owner.store, views)

        assert failure.value.reason == subscriber.REASON_LOCAL
        assert calls == ["new", "a.conf"]
        # The first rename stays, the second file has its old content, and
        # nothing was removed: removal comes after every file is in place.
        conf = views / "conf"
        assert (conf / "tree" / "new").read_bytes() == b"new"
        assert (conf / "a.conf").read_bytes() == b"one"
        assert (conf / "tree" / "x").read_bytes() == b"xx"
        assert os.listdir(_staging(views)) == []

        monkeypatch.setattr(subscriber.os, "replace", real_replace)
        result = _run(owner.store, views)

        assert result.updated == ("a.conf",)
        assert result.removed == ("tree/x",)
        assert _snapshot(conf) == _snapshot(owner.root)


class TestPaths:
    @pytest.mark.parametrize(
        "path",
        ["../escape", "tree/../../escape", "/etc/passwd", "tree//x", "./a", "tree/.", ""],
    )
    def test_path_outside_the_destination_is_rejected_before_anything_is_written(
        self, owner, views, path
    ):
        def add(manifest):
            manifest.files[path] = manifest.files["a.conf"]

        _rewrite_manifest(owner.store, add)

        with pytest.raises(ImportFailed) as failure:
            _run(owner.store, views)

        assert failure.value.reason == subscriber.REASON_PATH
        # Not even the destination or the staging directory was created.
        assert os.listdir(views) == []

    def test_unsafe_path_is_rejected_even_when_include_leaves_it_out(self, owner, views):
        def add(manifest):
            manifest.files["../escape"] = manifest.files["a.conf"]

        _rewrite_manifest(owner.store, add)

        with pytest.raises(ImportFailed) as failure:
            _run(owner.store, views, include=["a.conf"])

        assert failure.value.reason == subscriber.REASON_PATH

    def test_path_listed_as_file_and_as_directory_is_rejected(self, owner, views):
        def add(manifest):
            manifest.files["a.conf/inner"] = manifest.files["a.conf"]

        _rewrite_manifest(owner.store, add)

        with pytest.raises(ImportFailed) as failure:
            _run(owner.store, views)

        assert failure.value.reason == subscriber.REASON_PATH
        assert os.listdir(views) == []

    def test_body_key_of_another_owner_is_rejected(self, owner, views):
        def point_elsewhere(manifest):
            manifest.files["a.conf"].key = "ufm:fabric-a:owner:plugin:other:conf:a.conf"

        _rewrite_manifest(owner.store, point_elsewhere)

        with pytest.raises(ImportFailed) as failure:
            _run(owner.store, views)

        assert failure.value.reason == subscriber.REASON_MANIFEST
        assert os.listdir(views) == []

    def test_link_in_the_view_is_replaced_and_never_followed(self, owner, views, tmp_path):
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "x").write_bytes(b"keep")
        victim = tmp_path / "victim"
        victim.write_bytes(b"keep")
        (views / "conf").mkdir()
        os.symlink(outside, views / "conf" / "tree")
        os.symlink(victim, views / "conf" / "a.conf")

        _run(owner.store, views)

        assert _snapshot(views / "conf") == _snapshot(owner.root)
        assert not os.path.islink(views / "conf" / "tree")
        assert not os.path.islink(views / "conf" / "a.conf")
        assert victim.read_bytes() == b"keep"
        assert os.listdir(outside) == ["x"]
        assert (outside / "x").read_bytes() == b"keep"

    def test_destination_that_is_a_link_is_not_followed_and_not_replaced(
        self, owner, views, tmp_path
    ):
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "x").write_bytes(b"keep")
        os.symlink(outside, views / "conf")

        with pytest.raises(ImportFailed) as failure:
            _run(owner.store, views)

        assert failure.value.reason == subscriber.REASON_LOCAL
        assert "is a link or a file" in str(failure.value)
        # A pass that fails leaves the view as it is: the link is still there.
        assert os.path.islink(views / "conf")
        assert os.readlink(views / "conf") == str(outside)
        assert os.listdir(outside) == ["x"]

    def test_destination_that_is_a_file_is_not_replaced(self, owner, views):
        (views / "conf").write_bytes(b"a file")

        with pytest.raises(ImportFailed) as failure:
            _run(owner.store, views)

        assert failure.value.reason == subscriber.REASON_LOCAL
        assert (views / "conf").read_bytes() == b"a file"


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read any file")
class TestUnreadableLocalFile:
    def test_file_the_sidecar_cannot_read_is_replaced_and_the_pass_goes_on(self, owner, views):
        _run(owner.store, views, fileMode="0200")
        assert (views / "conf" / "a.conf").stat().st_mode & 0o777 == 0o200
        (owner.root / "a.conf").write_bytes(b"two")
        owner.publish()

        result = _run(owner.store, views, fileMode="0200")

        assert "a.conf" in result.updated
        # Every file of the view is unreadable for the sidecar: all are replaced.
        assert result.unchanged == 0
        # A readable mode in the classifier repairs it, with the new content.
        _run(owner.store, views, fileMode="0644")
        assert (views / "conf" / "a.conf").read_bytes() == b"two"
        assert (views / "conf" / "a.conf").stat().st_mode & 0o777 == 0o644


class TestStaging:
    def test_staged_files_never_appear_in_the_destination(self, owner, views, monkeypatch):
        """Every file is written outside the destination and only renamed into it."""
        seen = []
        real_stage = subscriber._Pass._stage
        real_replace = os.replace

        def stage(self, staging_fd, path, body, mode):
            real_stage(self, staging_fd, path, body, mode)
            seen.append((sorted(os.listdir(_staging(views))), _snapshot(views / "conf")))

        def replace(src, dst, **kwargs):
            # The source is a complete file with its final content and mode.
            staged = os.stat(src, dir_fd=kwargs["src_dir_fd"])
            seen.append(("rename", dst, staged.st_size))
            real_replace(src, dst, **kwargs)

        monkeypatch.setattr(subscriber._Pass, "_stage", stage)
        monkeypatch.setattr(subscriber.os, "replace", replace)

        _run(owner.store, views)

        staged = [item for item in seen if item[0] != "rename"]
        assert [names for names, _view in staged] == [
            ["00000000"],
            ["00000000", "00000001"],
            ["00000000", "00000001", "00000002"],
        ]
        # While files were being staged the destination stayed empty.
        assert all(view == {} for _names, view in staged)
        assert [item[1:] for item in seen if item[0] == "rename"] == [
            ("a.conf", 3),
            ("y", 3),
            ("x", 2),
        ]
        assert os.listdir(_staging(views)) == []
        assert subscriber.PRIVATE_DIR not in os.listdir(views / "conf")

    def test_staging_directory_is_private_and_outside_the_destination(self, owner, views):
        _run(owner.store, views)

        private = views / subscriber.PRIVATE_DIR
        assert stat.S_IMODE(os.stat(private).st_mode) == 0o700
        assert _staging(views) == type(views)(subscriber.staging_path(str(views), "ufm-conf"))
        assert not str(_staging(views)).startswith(str(views / "conf") + os.sep)

    def test_leftovers_of_an_interrupted_pass_are_cleared(self, owner, views):
        _staging(views).mkdir(parents=True)
        (_staging(views) / "00000000").write_bytes(b"half")

        _run(owner.store, views)

        assert os.listdir(_staging(views)) == []
        assert _snapshot(views / "conf") == _snapshot(owner.root)

    def test_destination_equal_to_its_view_root_is_refused(self, owner, views):
        with pytest.raises(ImportFailed) as failure:
            _run_at(owner.store, views, str(views))

        assert failure.value.reason == subscriber.REASON_CONFIG
        assert os.listdir(views) == []

    def test_destination_inside_the_private_directory_is_refused(self, owner, views):
        destination = str(views / subscriber.PRIVATE_DIR / "conf")

        with pytest.raises(ImportFailed) as failure:
            _run_at(owner.store, views, destination)

        assert failure.value.reason == subscriber.REASON_CONFIG
        assert os.listdir(views) == []

    def test_the_classifier_refuses_both_layouts_when_it_is_loaded(self, views):
        for destination in (str(views), str(views / subscriber.PRIVATE_DIR / "conf")):
            with pytest.raises(ClassifierError):
                _plugin(views, destination=destination)
