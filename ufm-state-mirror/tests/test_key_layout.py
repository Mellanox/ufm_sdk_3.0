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

"""Deployment and owner in backend keys, and in ConfigMap labels."""

import shutil

import pytest

from state_mirror import keys, restore, wire
from state_mirror.classifier import Classifier, Entry, Handler
from state_mirror.handlers import make_handler
from state_mirror.store import (
    DEPLOYMENT_LABEL,
    KIND_LABEL,
    MANAGED_BY_LABEL,
    OWNER_LABEL,
    ConfigMapStore,
    configmap_labels,
    configmap_name,
    list_selector,
)

UFM_VERSION = "7.0.1"
WRITTEN_BY = "state-mirror:test"


class _Publication:
    def __init__(self, identity):
        self.identity = identity

    def stamp(self, export):
        return 1, 1

    def published(self, file):
        pass


def _classifier(root, deployment_id, owner=None):
    return Classifier.from_dict(
        {
            "schemaVersion": 2,
            "deploymentId": deployment_id,
            "owner": owner or "ufm",
            "exports": [
                {
                    "name": "opensm",
                    "root": str(root),
                    "sharedRoot": "/opt/ufm/files/conf/opensm",
                    "members": [
                        {"path": "opensm.conf", "handler": "blob"},
                        {"path": "cache", "handler": "directory", "recursive": True},
                    ],
                }
            ],
        }
    )


def _mirror(classifier, store):
    publication = _Publication(classifier.identity)
    for entry in classifier.entries:
        handler = make_handler(entry, store, UFM_VERSION, WRITTEN_BY, publication=publication)
        assert handler.mirror().succeeded


def _seed(root, text):
    root.mkdir()
    (root / "opensm.conf").write_text(text)
    (root / "cache").mkdir()
    (root / "cache" / "guid2lid").write_text(text + "-cache")


class TestKeyLayout:
    def test_keys_follow_the_hld_form(self):
        assert keys.owner_prefix("fabric-a", "ufm") == "ufm:fabric-a:owner:ufm:"
        assert keys.owner_prefix("fabric-a", "plugin:ndt") == "ufm:fabric-a:owner:plugin:ndt:"
        assert keys.export_prefix("fabric-a", "ufm", "opensm") == "ufm:fabric-a:owner:ufm:opensm:"
        assert (
            keys.manifest_key("fabric-a", "plugin:ndt", "config")
            == "ufm:fabric-a:owner:plugin:ndt:state-mirror:manifest:config"
        )
        assert (
            keys.publisher_key("fabric-a", "ufm") == "ufm:fabric-a:owner:ufm:state-mirror:publisher"
        )
        assert (
            keys.events_channel("fabric-a", "ufm") == "ufm:fabric-a:owner:ufm:state-mirror:events"
        )
        assert keys.index_key("fabric-a") == "ufm:fabric-a:state-mirror:index"

    @pytest.mark.parametrize(
        ("key", "scope"),
        [
            ("ufm:fabric-a:owner:ufm:opensm:opensm.conf", keys.KeyScope("fabric-a", "ufm")),
            ("ufm:fabric-a:owner:ufm:", keys.KeyScope("fabric-a", "ufm")),
            ("ufm:fabric-a:owner:plugin:ndt:config:", keys.KeyScope("fabric-a", "plugin:ndt")),
            (
                "ufm:fabric-a:owner:ufm:state-mirror:manifest:opensm",
                keys.KeyScope("fabric-a", "ufm", keys.KIND_MANIFEST),
            ),
            (
                "ufm:fabric-a:owner:plugin:ndt:state-mirror:publisher",
                keys.KeyScope("fabric-a", "plugin:ndt", keys.KIND_PUBLISHER),
            ),
            (
                keys.upgrade_key("fabric-a"),
                keys.KeyScope("fabric-a", "ufm", kind=keys.KIND_UPGRADE),
            ),
            (
                "ufm:fabric-a:owner:ufm:state-mirror:upgrade-manifest:meta",
                keys.KeyScope("fabric-a", "ufm", kind=keys.KIND_UPGRADE),
            ),
            ("ufm:fabric-a:state-mirror:index", keys.KeyScope("fabric-a", kind=keys.KIND_INDEX)),
        ],
    )
    def test_scope_of_a_state_sharing_key(self, key, scope):
        assert keys.scope_of(key) == scope

    @pytest.mark.parametrize(
        "key",
        [
            "ufm:state:health_policy",
            "ufm:opensm:opensm.conf",
            "ufm:cfg:plugins:",
            "ufm:cfg:plugins:ndt/ndt.conf",
            "ufm:sqlite:gv.db",
            "state-mirror:upgrade-manifest",
            "ufm:fabric-a:owner:plugin:nd",
        ],
    )
    def test_todays_keys_have_no_scope(self, key):
        assert keys.scope_of(key) is None

    def test_every_key_of_a_version_2_classifier_is_under_the_owner_prefix(self, tmp_path):
        classifier = _classifier(tmp_path, "fabric-a", "plugin:ndt")
        for entry in classifier.entries:
            key = entry.redis_key or entry.redis_key_prefix
            assert key.startswith("ufm:fabric-a:owner:plugin:ndt:opensm:")

    def test_without_a_deployment_id_keys_are_todays(self, tmp_path, fake_redis, cm_api):
        target = tmp_path / "a.json"
        target.write_text("{}")
        entry = Entry.from_dict(
            {"path": str(target), "handler": "blob", "redis_key": "ufm:state:a"}
        )
        store = ConfigMapStore(cm_api)
        make_handler(entry, store, UFM_VERSION, WRITTEN_BY).mirror()
        (name,) = cm_api.objs
        assert name == configmap_name("ufm:state:a")
        assert cm_api.objs[name]["labels"] == {MANAGED_BY_LABEL: "state-mirror"}
        assert store.list_keys("ufm:state:") == ["ufm:state:a"]
        assert cm_api.list_selectors[-1] == f"{MANAGED_BY_LABEL}=state-mirror"


class TestTwoDeploymentsOneBackend:
    def test_neither_sees_nor_overwrites_the_other(self, any_store, tmp_path):
        _seed(tmp_path / "a", "from-a")
        _seed(tmp_path / "b", "from-b")
        a = _classifier(tmp_path / "a", "fabric-a")
        b = _classifier(tmp_path / "b", "fabric-b")
        _mirror(a, any_store)
        _mirror(b, any_store)

        keys_a = set(any_store.list_keys(a.owner_prefix))
        keys_b = set(any_store.list_keys(b.owner_prefix))
        assert keys_a
        assert all(k.startswith("ufm:fabric-a:owner:ufm:") for k in keys_a)
        assert all(k.startswith("ufm:fabric-b:owner:ufm:") for k in keys_b)
        assert not keys_a & keys_b

        # B publishing again changes nothing of A's.
        before = {k: any_store.get(k) for k in keys_a if not k.endswith(wire.META_SUFFIX)}
        (tmp_path / "b" / "opensm.conf").write_text("from-b-again")
        _mirror(b, any_store)
        after = {k: any_store.get(k) for k in keys_a if not k.endswith(wire.META_SUFFIX)}
        assert [body for body, _meta in after.values()] == [body for body, _meta in before.values()]

        # Each restores its own content into an empty tree.
        for root, classifier, text in ((tmp_path / "a", a, "from-a"), (tmp_path / "b", b, None)):
            (root / "opensm.conf").unlink()
            (root / "cache" / "guid2lid").unlink()
            assert restore.run(classifier, any_store, UFM_VERSION) == 0
            expected = text or "from-b-again"
            assert (root / "opensm.conf").read_text() == expected
        assert (tmp_path / "a" / "cache" / "guid2lid").read_text() == "from-a-cache"
        assert (tmp_path / "b" / "cache" / "guid2lid").read_text() == "from-b-cache"

    def test_ufm_and_a_plugin_of_one_deployment_do_not_collide(self, any_store, tmp_path):
        _seed(tmp_path / "ufm", "ufm")
        _seed(tmp_path / "ndt", "ndt")
        ufm = _classifier(tmp_path / "ufm", "fabric-a")
        ndt = _classifier(tmp_path / "ndt", "fabric-a", "plugin:ndt")
        _mirror(ufm, any_store)
        _mirror(ndt, any_store)
        assert not set(any_store.list_keys(ufm.owner_prefix)) & set(
            any_store.list_keys(ndt.owner_prefix)
        )
        body, meta = any_store.get("ufm:fabric-a:owner:plugin:ndt:opensm:opensm.conf")
        assert body == b"ndt"
        assert meta.owner == "plugin:ndt"


class TestConfigMapLabels:
    def test_file_body_carries_deployment_and_owner(self):
        assert configmap_labels("ufm:fabric-a:owner:plugin:ndt:config:ndt.conf") == {
            MANAGED_BY_LABEL: "state-mirror",
            DEPLOYMENT_LABEL: "fabric-a",
            OWNER_LABEL: "plugin.ndt",
        }

    def test_control_objects_carry_their_kind(self):
        manifest = configmap_labels(keys.manifest_key("fabric-a", "ufm", "opensm"))
        assert manifest[KIND_LABEL] == "manifest"
        assert manifest[OWNER_LABEL] == "ufm"
        assert configmap_labels(keys.publisher_key("fabric-a", "ufm"))[KIND_LABEL] == "publisher"
        index = configmap_labels(keys.index_key("fabric-a"))
        assert index[KIND_LABEL] == "index"
        assert index[DEPLOYMENT_LABEL] == "fabric-a"
        assert OWNER_LABEL not in index

    def test_objects_are_written_with_the_labels(self, cm_api, tmp_path):
        _seed(tmp_path / "a", "x")
        _mirror(_classifier(tmp_path / "a", "fabric-a"), ConfigMapStore(cm_api))
        assert cm_api.objs
        for obj in cm_api.objs.values():
            assert obj["labels"][DEPLOYMENT_LABEL] == "fabric-a"
            assert obj["labels"][OWNER_LABEL] == "ufm"

    def test_listing_selects_by_deployment_and_owner(self, cm_api, tmp_path):
        store = ConfigMapStore(cm_api)
        _seed(tmp_path / "a", "x")
        _seed(tmp_path / "b", "y")
        _mirror(_classifier(tmp_path / "a", "fabric-a"), store)
        _mirror(_classifier(tmp_path / "b", "fabric-b"), store)

        prefix = "ufm:fabric-a:owner:ufm:opensm:cache/"
        assert store.list_keys(prefix) == [prefix + "guid2lid"]
        assert cm_api.list_selectors[-1] == (
            f"{MANAGED_BY_LABEL}=state-mirror,{DEPLOYMENT_LABEL}=fabric-a,{OWNER_LABEL}=ufm"
        )

    def test_file_name_with_a_newline_is_listed_and_restored(self, any_store, tmp_path):
        """The key of such a file must still be recognized as the owner's."""
        root = tmp_path / "a"
        _seed(root, "x")
        (root / "cache" / "odd\nname").write_text("odd")
        classifier = _classifier(root, "fabric-a")
        _mirror(classifier, any_store)
        prefix = "ufm:fabric-a:owner:ufm:opensm:cache/"
        assert keys.scope_of(prefix + "odd\nname") == keys.KeyScope("fabric-a", "ufm")
        listed = [k for k in any_store.list_keys(prefix) if not k.endswith(wire.META_SUFFIX)]
        assert sorted(listed) == [prefix + "guid2lid", prefix + "odd\nname"]

        for name in ("guid2lid", "odd\nname"):
            (root / "cache" / name).unlink()
        (directory,) = [e for e in classifier.entries if e.is_directory]
        handler = make_handler(
            directory, any_store, UFM_VERSION, WRITTEN_BY, identity=classifier.identity
        )
        assert handler.restore()
        assert (root / "cache" / "odd\nname").read_text() == "odd"

    def test_index_key_with_a_trailing_newline_has_no_scope(self):
        assert keys.scope_of("ufm:fabric-a:state-mirror:index\n") is None

    def test_selector_for_a_prefix_without_an_owner(self):
        assert list_selector("ufm:cfg:plugins:") == f"{MANAGED_BY_LABEL}=state-mirror"


def _directory_classifier(root, members):
    return Classifier.from_dict(
        {
            "schemaVersion": 2,
            "deploymentId": "fabric-a",
            "owner": "plugin:ndt",
            "exports": [
                {
                    "name": "config",
                    "root": str(root),
                    "sharedRoot": "/opt/ufm/files/conf/plugins/ndt",
                    "members": members,
                }
            ],
        }
    )


def _tree(root):
    return {
        str(path.relative_to(root)): path.read_text()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


class TestDirectoryRoundTrip:
    """What a directory member mirrors is what restore brings back."""

    def _round_trip(self, classifier, store, root, files):
        for name, text in files.items():
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_text(text)
        _mirror(classifier, store)
        shutil.rmtree(root)
        root.mkdir()
        assert restore.run(classifier, store, UFM_VERSION) == 0
        assert _tree(root) == files

    def test_file_named_meta_right_under_the_export_root(self, any_store, tmp_path):
        """Its body key ends with ':meta', like every metadata key."""
        root = tmp_path / "config"
        classifier = _directory_classifier(
            root, [{"path": ".", "handler": "directory", "recursive": True}]
        )
        files = {"meta": "body of meta", "normal.txt": "normal", "sub/meta": "nested"}
        self._round_trip(classifier, any_store, root, files)

    @pytest.mark.parametrize(
        "member",
        [
            {"path": "cfg[1]", "handler": "directory", "recursive": True},
            {"path": "cfg", "handler": "directory", "recursive": True, "key": "k[1]*?/"},
        ],
        ids=["prefix-from-the-path", "prefix-from-an-explicit-key"],
    )
    def test_prefix_with_glob_characters(self, any_store, tmp_path, member):
        """Redis must read the prefix as text, not as a MATCH pattern."""
        root = tmp_path / "config"
        classifier = _directory_classifier(root, [member])
        files = {f"{member['path']}/a.conf": "a", f"{member['path']}/sub/b.conf": "b"}
        self._round_trip(classifier, any_store, root, files)

    def test_file_name_that_ends_like_a_metadata_key_is_not_mirrored(
        self, any_store, tmp_path, caplog
    ):
        root = tmp_path / "config"
        classifier = _directory_classifier(
            root, [{"path": ".", "handler": "directory", "recursive": True}]
        )
        root.mkdir()
        (root / "a.conf").write_text("a")
        (root / "a.conf:meta").write_text("not metadata")
        _mirror(classifier, any_store)
        assert "a file name cannot end with ':meta'" in caplog.text
        shutil.rmtree(root)
        root.mkdir()
        assert restore.run(classifier, any_store, UFM_VERSION) == 0
        assert _tree(root) == {"a.conf": "a"}


class TestExportRootBoundary:
    """A member is read and written inside its export root only."""

    def _classifier(self, root, baseline="skip"):
        return _directory_classifier(
            root,
            [
                {"path": "opensm.conf", "handler": "blob"},
                {"path": "sub/seed.conf", "handler": "blob", "baseline": baseline},
            ],
        )

    def test_member_replaced_by_a_symlink_after_load_is_not_published(self, any_store, tmp_path):
        root = tmp_path / "config"
        outside = tmp_path / "outside.conf"
        outside.write_text("secret")
        root.mkdir()
        (root / "opensm.conf").write_text("first")
        classifier = self._classifier(root)
        entry = classifier.entries[0]
        handler = make_handler(
            entry, any_store, UFM_VERSION, WRITTEN_BY, publication=_Publication(classifier.identity)
        )
        assert handler.mirror().succeeded

        (root / "opensm.conf").unlink()
        (root / "opensm.conf").symlink_to(outside)
        with pytest.raises(OSError, match="outside the root"):
            handler.mirror()
        body, _meta = any_store.get(entry.redis_key)
        assert body == b"first"

    def test_symlink_that_stays_inside_the_root_is_followed(self, any_store, tmp_path):
        root = tmp_path / "config"
        root.mkdir()
        (root / "real.conf").write_text("inside")
        (root / "opensm.conf").symlink_to(root / "real.conf")
        classifier = self._classifier(root)
        entry = classifier.entries[0]
        handler = make_handler(
            entry, any_store, UFM_VERSION, WRITTEN_BY, publication=_Publication(classifier.identity)
        )
        assert handler.mirror().succeeded
        assert any_store.get(entry.redis_key)[0] == b"inside"

    @pytest.mark.parametrize("member", ["file", "whole-root"])
    def test_root_replaced_by_a_symlink_after_start_is_not_published(
        self, any_store, tmp_path, member
    ):
        """The root's parent is writable: the root is renamed and a symlink takes its place."""
        root = tmp_path / "config"
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "opensm.conf").write_text("secret")
        root.mkdir()
        (root / "opensm.conf").write_text("first")
        if member == "file":
            classifier = self._classifier(root)
        else:
            classifier = _directory_classifier(root, [{"path": ".", "handler": "directory"}])
        entry = classifier.entries[0]
        handler = make_handler(
            entry, any_store, UFM_VERSION, WRITTEN_BY, publication=_Publication(classifier.identity)
        )
        assert handler.mirror().succeeded
        key = entry.redis_key or entry.redis_key_prefix + "opensm.conf"

        root.rename(tmp_path / "config.moved")
        root.symlink_to(outside, target_is_directory=True)

        if member == "file":
            with pytest.raises(OSError, match="resolves to .*outside now"):
                handler.mirror()
        else:
            # A directory reports the failure in its result.
            failures = handler.mirror().failures
            assert len(failures) == 1
            assert "outside now" in str(failures[0])
        assert any_store.get(key)[0] == b"first"

    def test_restore_does_not_seed_a_baseline_through_a_symlinked_parent(self, any_store, tmp_path):
        root = tmp_path / "config"
        outside = tmp_path / "outside"
        outside.mkdir()
        root.mkdir()
        (root / "sub").symlink_to(outside, target_is_directory=True)
        assert restore.run(self._classifier(root, baseline="empty"), any_store, UFM_VERSION) == 1
        assert list(outside.iterdir()) == []

    def test_restore_does_not_write_a_stored_body_through_a_symlinked_parent(
        self, any_store, tmp_path
    ):
        root = tmp_path / "config"
        outside = tmp_path / "outside"
        outside.mkdir()
        (root / "sub").mkdir(parents=True)
        (root / "sub" / "seed.conf").write_text("stored")
        (root / "opensm.conf").write_text("first")
        classifier = self._classifier(root)
        _mirror(classifier, any_store)

        shutil.rmtree(root / "sub")
        (root / "sub").symlink_to(outside, target_is_directory=True)
        assert restore.run(classifier, any_store, UFM_VERSION) == 1
        assert list(outside.iterdir()) == []

    def test_restore_does_not_follow_a_planted_temporary_file(self, any_store, tmp_path):
        root = tmp_path / "config"
        outside = tmp_path / "outside.conf"
        outside.write_text("keep me")
        (root / "sub").mkdir(parents=True)
        (root / "sub" / "seed.conf").write_text("stored")
        (root / "opensm.conf").write_text("first")
        classifier = self._classifier(root)
        _mirror(classifier, any_store)

        shutil.rmtree(root)
        (root / "sub").mkdir(parents=True)
        for name in ("opensm.conf", "sub/seed.conf"):
            (root / f"{name}.statemirror.tmp").symlink_to(outside)
        assert restore.run(classifier, any_store, UFM_VERSION) == 0

        assert outside.read_text() == "keep me"
        for name, text in (("opensm.conf", "first"), ("sub/seed.conf", "stored")):
            assert not (root / name).is_symlink()
            assert (root / name).read_text() == text

    def test_baseline_does_not_truncate_a_file_behind_a_planted_temporary_file(
        self, any_store, tmp_path
    ):
        root = tmp_path / "config"
        outside = tmp_path / "outside.conf"
        outside.write_text("keep me")
        (root / "sub").mkdir(parents=True)
        for name in ("opensm.conf", "sub/seed.conf"):
            (root / f"{name}.statemirror.tmp").symlink_to(outside)

        assert restore.run(self._classifier(root, baseline="empty"), any_store, UFM_VERSION) == 0

        assert outside.read_text() == "keep me"
        assert not (root / "sub" / "seed.conf").is_symlink()
        assert (root / "sub" / "seed.conf").read_bytes() == b""

    def test_file_with_a_name_near_the_filesystem_limit_is_restored(self, any_store, tmp_path):
        """The temporary name must not be the file's name plus a suffix."""
        name = "n" * 240 + ".conf"
        root = tmp_path / "config"
        root.mkdir()
        (root / name).write_text("long")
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
                        "members": [{"path": name, "handler": "blob"}],
                    }
                ],
            }
        )
        _mirror(classifier, any_store)
        (root / name).unlink()

        assert restore.run(classifier, any_store, UFM_VERSION) == 0

        assert (root / name).read_text() == "long"
        assert [path.name for path in root.iterdir()] == [name]

    def test_no_temporary_file_is_left_behind(self, any_store, tmp_path):
        root = tmp_path / "config"
        (root / "sub").mkdir(parents=True)
        (root / "sub" / "seed.conf").write_text("stored")
        (root / "opensm.conf").write_text("first")
        classifier = self._classifier(root)
        _mirror(classifier, any_store)
        shutil.rmtree(root)
        (root / "sub").mkdir(parents=True)

        assert restore.run(classifier, any_store, UFM_VERSION) == 0

        assert not list(root.rglob("*.statemirror.tmp"))

    @pytest.mark.parametrize("cwd", ["root", "elsewhere"])
    def test_a_file_directly_under_the_filesystem_root_does_not_depend_on_the_cwd(
        self, any_store, tmp_path, monkeypatch, cwd
    ):
        """The root of ``/config.json`` is ``/``, not the working directory."""
        monkeypatch.chdir("/" if cwd == "root" else tmp_path)
        entry = Entry(
            path="/config.json",
            handler=Handler.BLOB,
            redis_key="k",
            export="conf",
            export_path="config.json",
        )
        handler = make_handler(entry, any_store, UFM_VERSION, WRITTEN_BY)

        handler.check_inside_export_root()  # does not raise

    def test_old_key_of_a_directory_is_restored_inside_the_export_only(self, any_store, tmp_path):
        root = tmp_path / "config"
        outside = tmp_path / "outside"
        outside.mkdir()
        (root / "sub" / "tree").mkdir(parents=True)
        (root / "sub" / "tree" / "one.conf").write_text("old")
        old = Classifier.from_dict(
            {
                "entries": [
                    {
                        "path": str(root / "sub" / "tree"),
                        "handler": "directory",
                        "redis_key_prefix": "old:tree:",
                        "recursive": True,
                    }
                ]
            }
        )
        for entry in old.entries:
            assert make_handler(entry, any_store, UFM_VERSION, WRITTEN_BY).mirror().succeeded
        classifier = _directory_classifier(
            root,
            [
                {
                    "path": "sub/tree",
                    "handler": "directory",
                    "recursive": True,
                    "legacyKey": "old:tree:",
                }
            ],
        )

        shutil.rmtree(root / "sub")
        (root / "sub").symlink_to(outside, target_is_directory=True)

        assert restore.run(classifier, any_store, UFM_VERSION) == 1
        assert list(outside.rglob("*")) == []

    def test_old_key_of_a_file_is_restored_inside_the_export_only(self, any_store, tmp_path):
        root = tmp_path / "config"
        outside = tmp_path / "outside"
        outside.mkdir()
        (root / "sub").mkdir(parents=True)
        (root / "sub" / "one.conf").write_text("old")
        old = Classifier.from_dict(
            {
                "entries": [
                    {
                        "path": str(root / "sub" / "one.conf"),
                        "handler": "blob",
                        "redis_key": "old:one",
                    }
                ]
            }
        )
        for entry in old.entries:
            assert make_handler(entry, any_store, UFM_VERSION, WRITTEN_BY).mirror().succeeded
        classifier = _directory_classifier(
            root, [{"path": "sub/one.conf", "handler": "blob", "legacyKey": "old:one"}]
        )

        shutil.rmtree(root / "sub")
        (root / "sub").symlink_to(outside, target_is_directory=True)

        assert restore.run(classifier, any_store, UFM_VERSION) == 1
        assert list(outside.rglob("*")) == []
