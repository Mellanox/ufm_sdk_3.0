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

import pytest

from state_mirror import keys, restore, wire
from state_mirror.classifier import Classifier, Entry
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
            "owner": owner or {"type": "ufm"},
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
        classifier = _classifier(tmp_path, "fabric-a", {"type": "plugin", "name": "ndt"})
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
        ndt = _classifier(tmp_path / "ndt", "fabric-a", {"type": "plugin", "name": "ndt"})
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
