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

"""Ownership claims in the deployment index, on both backends.

Every test that takes ``any_store`` runs against the Redis store (with the fake
Redis) and against the ConfigMap store (with the fake API).
"""

import json
import shutil

import pytest
import yaml

from state_mirror import identity, keys, restore, wire
from state_mirror import index as index_mod
from state_mirror.classifier import VIEW_ROOTS_ENV, Classifier
from state_mirror.health import (
    LIVENESS_TIMEOUT_S,
    HealthState,
    handle_request,
    render_metrics,
)
from state_mirror.index import (
    STATE_CLAIMED,
    STATE_REJECTED,
    Claims,
    IndexUnusable,
    default_claimant,
    read_index,
)
from state_mirror.mirror import Mirror
from state_mirror.publisher import Publisher, PublisherRecord, read_manifest
from state_mirror.reload import ClassifierFile, ReloadRejected
from state_mirror.subscriber_loop import Subscriber

UFM_VERSION = "7.0.1"
WRITTEN_BY = "state-mirror:test"
DEPLOYMENT = "fabric-a"
INDEX_KEY = keys.index_key(DEPLOYMENT)
SHARED = "/opt/ufm/files/conf/shared"

UFM = "ufm"
PDR = "plugin:pdr"
PDR_KEYS = "ufm:fabric-a:owner:plugin:pdr:pdr:"
TFS = "plugin:tfs"

BLOB = {"path": "a.conf", "handler": "blob"}
TREE = {"path": "tree", "handler": "directory", "recursive": True}


@pytest.fixture(autouse=True)
def _view_roots(monkeypatch):
    """What the chart sets for a pod that imports."""
    monkeypatch.setenv(VIEW_ROOTS_ENV, "/opt/ufm/shared")


def _export(root, name, shared_root, members=(BLOB,)):
    return {
        "name": name,
        "root": str(root / name),
        "sharedRoot": shared_root,
        "members": list(members),
    }


def _doc(owner, exports=(), imports=None):
    doc = {
        "schemaVersion": 2,
        "deploymentId": DEPLOYMENT,
        "owner": owner,
        "exports": list(exports),
    }
    if imports:
        doc["imports"] = imports
    return doc


def _import(name, owner, export, required=False):
    return {
        "name": name,
        "from": f"{owner}/{export}",
        "destination": f"/opt/ufm/shared/{name}",
        "required": required,
    }


class Sidecar:
    """One pod: classifier file, claims, publisher and mirror, as ``main`` builds them."""

    def __init__(self, root, store, doc, claimant):
        self.root = root
        self.store = store
        self.owner = doc["owner"]
        self.path = root / f"classifier-{claimant.replace('/', '_')}.yaml"
        self.path.write_text(yaml.safe_dump(doc))
        self.state = HealthState(allow_poll_only=True)
        self.file, classifier = ClassifierFile.load(str(self.path))
        self.claims = Claims.for_classifier(
            classifier, store, ufm_version=UFM_VERSION, written_by=WRITTEN_BY, claimant=claimant
        )
        self.publisher = None
        if classifier.exports or classifier.identity is not None:
            self.publisher = Publisher(
                classifier,
                store,
                ufm_version=UFM_VERSION,
                written_by=WRITTEN_BY,
                claimant=claimant,
                delete_grace_s=0.0,
                on_fenced=lambda _epoch, _pod: self.state.mark_publisher_fenced(),
                on_revision=self.state.set_export_revision,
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
            claims=self.claims,
        )
        self.mirror._arm = lambda _resolver, _handler: None

    def start(self):
        """One startup attempt; returns whether the sidecar became ready."""
        return self.mirror.startup_once()

    def reload(self, doc):
        self.path.write_text(yaml.safe_dump(doc))
        return self.mirror.check_classifier()

    def files(self, export):
        manifest = read_manifest(self.store, wire.Identity(DEPLOYMENT, self.owner), export)
        return None if manifest is None else sorted(manifest.published_files)

    def manifest(self, export):
        return read_manifest(self.store, wire.Identity(DEPLOYMENT, self.owner), export)

    def ready(self):
        return handle_request("/ready", self.state)[0]

    def metrics(self):
        return render_metrics(self.state)


def _epoch(store, owner):
    key = keys.publisher_key(DEPLOYMENT, owner)
    return PublisherRecord.from_body(store.get(key)[0], key).epoch


def _index(store):
    return read_index(store, DEPLOYMENT)[0]


@pytest.fixture
def tree(tmp_path):
    for name in ("conf", "other", "pdr", "tfs"):
        (tmp_path / name / "tree").mkdir(parents=True)
        (tmp_path / name / "a.conf").write_bytes(name.encode())
        (tmp_path / name / "tree" / "x").write_bytes(b"x")
    return tmp_path


def _ufm(tree, store, exports=None, claimant="ns/ufm/ufm"):
    exports = exports or [_export(tree, "conf", SHARED)]
    return Sidecar(tree, store, _doc(UFM, exports), claimant)


def _plugin(tree, store, owner=PDR, exports=None, claimant=None, imports=None):
    name = owner.split(":")[1]
    exports = [_export(tree, name, SHARED)] if exports is None else exports
    return Sidecar(tree, store, _doc(owner, exports, imports), claimant or f"ns/{name}/{name}")


class TestOneOwner:
    def test_claim_is_recorded_before_anything_is_published(self, any_store, tree):
        sidecar = _ufm(tree, any_store, [_export(tree, "conf", SHARED, [BLOB, TREE])])

        assert sidecar.start()

        index = _index(any_store)
        assert index.deployment_id == DEPLOYMENT
        assert index.revision == 1
        record = index.exports["ufm/conf"]
        assert (record.owner, record.export, record.claimant) == ("ufm", "conf", "ns/ufm/ufm")
        assert record.state == STATE_CLAIMED
        assert [(p.path, p.recursive) for p in record.shared_paths] == [
            (f"{SHARED}/a.conf", False),
            (f"{SHARED}/tree", True),
        ]
        assert record.manifest_key == keys.manifest_key(DEPLOYMENT, "ufm", "conf")
        assert sidecar.files("conf") == ["a.conf", "tree/x"]
        assert sidecar.ready() == 200

    def test_failed_identity_write_is_retried_after_startup(self, any_store, tree, monkeypatch):
        sidecar = _ufm(tree, any_store)
        mirror = sidecar.mirror
        claimant = sidecar.claims.claimant
        write = identity.write
        attempts = []

        def fail_once(*args, **kwargs):
            attempts.append(claimant)
            if len(attempts) == 1:
                raise OSError("temporary backend failure")
            return write(*args, **kwargs)

        class StopLoop(BaseException):
            pass

        passes = []

        def wait(timeout):
            passes.append(sidecar.ready())
            if len(passes) == 1:
                assert identity.read(any_store, claimant) is None
            if len(passes) == 3:
                raise StopLoop

        monkeypatch.setattr(identity, "write", fail_once)
        monkeypatch.setattr(mirror._wakeup, "wait", wait)
        with pytest.raises(StopLoop):
            mirror.run_forever(scan_interval_s=0)

        assert passes == [200, 200, 200]
        assert len(attempts) == 2
        assert identity.read(any_store, claimant).deployment_id == DEPLOYMENT
        with pytest.raises(identity.IdentityMismatch):
            identity.check(any_store, claimant, wire.Identity("other", UFM))

    def test_index_body_is_canonical_json_without_an_owner(self, any_store, tree):
        _ufm(tree, any_store).start()
        body, meta = any_store.get(INDEX_KEY)
        assert meta.handler == "state_mirror_index"
        assert meta.identity is None
        assert body == json.dumps(json.loads(body), sort_keys=True, separators=(",", ":")).encode()

    def test_restart_keeps_the_claim_and_does_not_write_the_index(self, any_store, tree):
        _ufm(tree, any_store).start()
        before = any_store.get(INDEX_KEY)

        assert _ufm(tree, any_store).start()

        assert any_store.get(INDEX_KEY)[0] == before[0]

    def test_entries_classifier_has_no_claims(self, any_store, tree):
        classifier = Classifier.from_dict(
            {
                "entries": [
                    {"path": str(tree / "conf" / "a.conf"), "handler": "blob", "redis_key": "k"}
                ]
            }
        )
        assert (
            Claims.for_classifier(
                classifier, any_store, ufm_version="v", written_by="w", claimant="c"
            )
            is None
        )

    def test_fallback_claimant_is_warned_about(self, tree, caplog):
        classifier = Classifier.from_dict(_doc(PDR, [_export(tree, "pdr", SHARED)]))

        assert index_mod.warn_if_default_claimant(classifier, {})

        assert "STATE_MIRROR_CLAIMANT is not set; claiming as unset/plugin:pdr" in caplog.text
        caplog.clear()
        assert not index_mod.warn_if_default_claimant(
            classifier, {"STATE_MIRROR_CLAIMANT": "a/b/c"}
        )
        path = str(tree / "conf" / "a.conf")
        entries = Classifier.from_dict(
            {"entries": [{"path": path, "handler": "blob", "redis_key": "k"}]}
        )
        assert not index_mod.warn_if_default_claimant(entries, {})
        assert "STATE_MIRROR_CLAIMANT" not in caplog.text

    def test_claimant_comes_from_the_environment(self, tree):
        classifier = Classifier.from_dict(_doc(PDR, [_export(tree, "pdr", SHARED)]))
        assert default_claimant(classifier, {"STATE_MIRROR_CLAIMANT": "ns/rel/pdr"}) == "ns/rel/pdr"
        assert default_claimant(classifier, {}) == "unset/plugin:pdr"


class TestRejectedSecondOwner:
    def test_second_plugin_is_rejected_and_not_ready(self, any_store, tree, caplog):
        first = _plugin(tree, any_store, PDR)
        assert first.start()
        second = _plugin(tree, any_store, TFS)

        assert not second.start()

        assert second.ready() == 503
        assert second.files("tfs") is None
        assert any_store.get("ufm:fabric-a:owner:plugin:tfs:tfs:a.conf") is None
        record = _index(any_store).exports["plugin:tfs/tfs"]
        assert record.state == STATE_REJECTED
        assert record.rejected_by == {
            "owner": "plugin:pdr",
            "export": "pdr",
            "claimant": "ns/pdr/pdr",
            "path": f"{SHARED}/a.conf",
        }
        assert record.rejected_at
        assert 'state_mirror_claim_conflict{export="tfs"} 1' in second.metrics()
        assert "state_mirror_claim_rejections_total 1" in second.metrics()
        assert "state_mirror_ready 0" in second.metrics()
        assert f"shared path {SHARED}/a.conf is held by plugin:pdr/pdr" in caplog.text
        assert "ns/pdr/pdr" in caplog.text
        # The holder is not disturbed.
        assert _index(any_store).exports["plugin:pdr/pdr"].state == STATE_CLAIMED
        assert first.files("pdr") == ["a.conf"]

    def test_retry_counts_and_logs_the_rejection_once(self, any_store, tree, caplog):
        _plugin(tree, any_store, PDR).start()
        second = _plugin(tree, any_store, TFS)
        second.start()
        caplog.clear()
        revision = _index(any_store).revision

        assert not second.start()
        assert not second.start()

        assert "state_mirror_claim_rejections_total 1" in second.metrics()
        assert "rejected" not in caplog.text
        assert _index(any_store).revision == revision

    def test_other_exports_of_a_rejected_sidecar_are_published(self, any_store, tree):
        _plugin(tree, any_store, PDR).start()
        second = _plugin(
            tree,
            any_store,
            TFS,
            exports=[
                _export(tree, "tfs", SHARED),
                _export(tree, "other", "/opt/ufm/files/conf/plugins/tfs"),
            ],
        )

        assert not second.start()

        assert second.files("other") == ["a.conf"]
        assert second.files("tfs") is None
        assert _index(any_store).exports["plugin:tfs/other"].state == STATE_CLAIMED

    def test_rejected_export_is_published_after_the_holder_is_released(self, any_store, tree):
        first = _plugin(tree, any_store, PDR)
        first.start()
        second = _plugin(tree, any_store, TFS)
        second.start()

        assert first.claims.release("plugin:pdr") == 1
        assert second.start()

        assert second.ready() == 200
        assert second.files("tfs") == ["a.conf"]
        assert 'state_mirror_claim_conflict{export="tfs"} 0' in second.metrics()
        # Releasing a claim does not delete data.
        assert first.files("pdr") == ["a.conf"]

    @pytest.mark.parametrize(
        ("held", "wanted", "conflict"),
        [
            ([TREE], [{"path": "tree/x", "handler": "blob"}], True),
            ([{"path": "tree/x", "handler": "blob"}], [TREE], True),
            ([BLOB], [TREE], False),
            ([{"path": "tree2", "handler": "directory"}], [TREE], False),
        ],
        ids=["inside-held-dir", "dir-around-held-file", "siblings", "name-prefix-only"],
    )
    def test_conflict_rule(self, any_store, tree, held, wanted, conflict):
        _plugin(tree, any_store, PDR, exports=[_export(tree, "pdr", SHARED, held)]).start()
        second = _plugin(tree, any_store, TFS, exports=[_export(tree, "tfs", SHARED, wanted)])

        assert second.start() is not conflict

    def test_second_install_of_the_same_plugin_is_rejected(self, any_store, tree):
        _plugin(tree, any_store, PDR, claimant="ns/release-1/pdr").start()
        second = _plugin(tree, any_store, PDR, claimant="ns/release-2/pdr")

        assert not second.start()

        # The record of the first install is not overwritten.
        record = _index(any_store).exports["plugin:pdr/pdr"]
        assert (record.claimant, record.state) == ("ns/release-1/pdr", STATE_CLAIMED)

    @pytest.mark.parametrize("owner", [PDR, UFM], ids=["plugin", "ufm"])
    def test_claim_held_without_a_claimant_name_is_taken_over_when_one_is_set(
        self, any_store, tree, owner, caplog
    ):
        """The chart starts to set STATE_MIRROR_CLAIMANT: same install, new name."""
        label = owner
        export = _export(tree, "conf", SHARED)
        doc = _doc(owner, [export], [_import("other", TFS, "tfs")] if owner is PDR else None)
        unnamed = Sidecar(tree, any_store, doc, index_mod.fallback_claimant(label))
        assert unnamed.start()

        named = Sidecar(tree, any_store, doc, "ns/release/workload")
        assert named.start()

        assert named.ready() == 200
        index = _index(any_store)
        assert {record.claimant for record in index.exports.values()} == {"ns/release/workload"}
        assert {sub.claimant for sub in index.subscriptions.values()} <= {"ns/release/workload"}
        assert f"held as unset/{label}" in caplog.text

    def test_named_claim_is_not_taken_over_by_a_sidecar_without_a_name(self, any_store, tree):
        _plugin(tree, any_store, PDR, claimant="ns/release-1/pdr").start()
        unnamed = _plugin(tree, any_store, PDR, claimant=index_mod.fallback_claimant("plugin:pdr"))

        assert not unnamed.start()

        assert _index(any_store).exports["plugin:pdr/pdr"].claimant == "ns/release-1/pdr"

    def test_second_install_with_other_export_names_and_paths_is_rejected(self, any_store, tree):
        _plugin(tree, any_store, PDR, claimant="ns/release-1/pdr").start()
        second = _plugin(
            tree,
            any_store,
            PDR,
            claimant="ns/release-2/pdr",
            exports=[_export(tree, "other", "/opt/ufm/files/conf/plugins/pdr")],
        )

        assert not second.start()

        assert second.ready() == 503
        assert second.files("other") is None
        record = _index(any_store).exports["plugin:pdr/other"]
        assert record.state == STATE_REJECTED
        assert record.rejected_by["claimant"] == "ns/release-1/pdr"
        assert _index(any_store).exports["plugin:pdr/pdr"].state == STATE_CLAIMED

    def test_rejected_second_install_leaves_the_first_one_running(self, any_store, tree):
        first = _plugin(tree, any_store, PDR, claimant="ns/release-1/pdr")
        assert first.start()
        epoch = _epoch(any_store, "plugin:pdr")
        manifest = any_store.get(keys.manifest_key(DEPLOYMENT, "plugin:pdr", "pdr"))[0]
        second = _plugin(tree, any_store, PDR, claimant="ns/release-2/pdr")

        assert not second.start()
        assert not second.start()

        # It took no epoch, so it did not fence the first install, and it did
        # not touch the manifest of the first install.
        assert not second.publisher.started
        assert _epoch(any_store, "plugin:pdr") == epoch
        assert any_store.get(keys.manifest_key(DEPLOYMENT, "plugin:pdr", "pdr"))[0] == manifest
        assert first.files("pdr") == ["a.conf"]
        (tree / "pdr" / "a.conf").write_bytes(b"changed by the first install")
        assert first.mirror.full_scan().succeeded
        assert first.ready() == 200
        assert "state_mirror_publisher_fenced 0" in first.metrics()
        assert first.files("pdr") == ["a.conf"]

    def test_second_install_starts_once_the_first_is_released(self, any_store, tree):
        first = _plugin(tree, any_store, PDR, claimant="ns/release-1/pdr")
        first.start()
        second = _plugin(tree, any_store, PDR, claimant="ns/release-2/pdr")
        assert not second.start()

        assert first.claims.release("plugin:pdr") == 1

        assert second.start()
        assert second.publisher.started
        assert _epoch(any_store, "plugin:pdr") == 2
        assert second.files("pdr") == ["a.conf"]

    def test_no_accepted_export_is_logged_once(self, any_store, tree, caplog):
        _plugin(tree, any_store, PDR, claimant="ns/release-1/pdr").start()
        second = _plugin(tree, any_store, PDR, claimant="ns/release-2/pdr")
        second.start()
        caplog.clear()

        second.start()
        second.start()

        assert "not starting the publisher" not in caplog.text


class TestSimultaneousClaim:
    def test_only_one_of_two_claims_made_at_the_same_moment_succeeds(self, any_store, tree):
        first = _plugin(tree, any_store, PDR)
        second = _plugin(tree, any_store, TFS)
        real = any_store.put_if_unchanged
        raced = []

        def racing(key, expected, body, meta, **kwargs):
            # ``second`` has read the index and is about to write it. Before its
            # write reaches the backend, ``first`` claims the same path.
            if key == INDEX_KEY and not raced:
                raced.append(True)
                any_store.put_if_unchanged = real
                assert first.claims.claim(first.mirror._declared).accepted == ("pdr",)
                any_store.put_if_unchanged = racing
            return real(key, expected, body, meta, **kwargs)

        any_store.put_if_unchanged = racing
        result = second.claims.claim(second.mirror._declared)

        assert raced
        assert result.accepted == ()
        assert result.rejected["tfs"].holder_owner == "plugin:pdr"
        index = _index(any_store)
        assert index.exports["plugin:pdr/pdr"].state == STATE_CLAIMED
        assert index.exports["plugin:tfs/tfs"].state == STATE_REJECTED

    def test_index_that_keeps_changing_is_an_error_not_a_lost_claim(self, any_store, tree):
        sidecar = _plugin(tree, any_store, PDR)
        any_store.put_if_unchanged = lambda *args, **kwargs: False

        with pytest.raises(IndexUnusable, match="keeps changing"):
            sidecar.claims.claim(sidecar.mirror._declared)


class TestUfmPriority:
    def test_ufm_takes_a_path_that_a_plugin_holds(self, any_store, tree, caplog):
        plugin = _plugin(tree, any_store, PDR)
        assert plugin.start()
        ufm = _ufm(tree, any_store)

        assert ufm.start()

        index = _index(any_store)
        assert index.exports["ufm/conf"].state == STATE_CLAIMED
        record = index.exports["plugin:pdr/pdr"]
        assert record.state == STATE_REJECTED
        assert record.rejected_by == {
            "owner": "ufm",
            "export": "conf",
            "claimant": "ns/ufm/ufm",
            "path": f"{SHARED}/a.conf",
        }
        assert "took over the shared path of plugin:pdr/pdr" in caplog.text
        assert ufm.files("conf") == ["a.conf"]

    def test_plugin_finds_its_claim_rejected_and_stops_publishing(self, any_store, tree):
        plugin = _plugin(tree, any_store, PDR)
        plugin.start()
        _ufm(tree, any_store).start()

        assert plugin.mirror.apply_claims() is False
        plugin.mirror.full_scan()

        assert plugin.ready() == 503
        assert plugin.files("pdr") == []
        assert 'state_mirror_claim_conflict{export="pdr"} 1' in plugin.metrics()
        (tree / "pdr" / "a.conf").write_bytes(b"changed after the rejection")
        plugin.mirror.full_scan()
        assert any_store.get("ufm:fabric-a:owner:plugin:pdr:pdr:a.conf")[0] == b"pdr"

    def _taken_over(self, any_store, tree):
        """A plugin export with a file UFM takes and a tree outside the conflict."""
        exports = [_export(tree, "pdr", SHARED, members=(BLOB, TREE))]
        plugin = _plugin(tree, any_store, PDR, exports=exports)
        assert plugin.start()
        ufm = _ufm(tree, any_store)
        assert ufm.start()
        return plugin, ufm, exports

    @staticmethod
    def _bodies(store):
        return sorted(
            key[len(PDR_KEYS) :]
            for key in store.list_keys(PDR_KEYS)
            if not key.endswith(wire.META_SUFFIX)
        )

    @staticmethod
    def _new_pod(tree, store, exports):
        """Lose the pod's disk, then run restore as the init container does."""
        shutil.rmtree(tree / "pdr")
        (tree / "pdr").mkdir()
        assert restore.run(Classifier.from_dict(_doc(PDR, exports)), store, UFM_VERSION) == 0

    def test_rejected_export_keeps_its_file_list_for_restore(self, any_store, tree):
        plugin, _ufm_pod, _exports = self._taken_over(any_store, tree)

        assert plugin.mirror.apply_claims() is False
        plugin.mirror.full_scan()

        manifest = plugin.manifest("pdr")
        assert manifest.withheld is True
        assert sorted(manifest.files) == ["a.conf", "tree/x"]
        assert plugin.files("pdr") == []

    def test_state_of_a_rejected_export_is_restored_after_the_conflict_is_fixed(
        self, any_store, tree
    ):
        """The plugin starts in a new pod after UFM released the path."""
        plugin, ufm, exports = self._taken_over(any_store, tree)
        assert plugin.mirror.apply_claims() is False
        plugin.mirror.full_scan()
        assert ufm.claims.release("ufm") == 1

        self._new_pod(tree, any_store, exports)

        assert (tree / "pdr" / "a.conf").read_bytes() == b"pdr"
        assert (tree / "pdr" / "tree" / "x").read_bytes() == b"x"
        fresh = _plugin(tree, any_store, PDR, exports=exports)
        assert fresh.start()
        fresh.mirror.full_scan()
        fresh.publisher.collect_garbage()
        assert fresh.manifest("pdr").withheld is False
        assert fresh.files("pdr") == ["a.conf", "tree/x"]
        assert self._bodies(any_store) == ["a.conf", "tree/x"]

    def test_new_pod_of_a_still_rejected_export_restores_and_sweeps_nothing(self, any_store, tree):
        """The plugin has a second export, so its publisher starts in the new pod."""
        exports = [
            _export(tree, "pdr", SHARED, members=(BLOB, TREE)),
            _export(tree, "other", "/opt/ufm/files/conf/pdr-only"),
        ]
        plugin = _plugin(tree, any_store, PDR, exports=exports)
        assert plugin.start()
        assert _ufm(tree, any_store).start()
        assert plugin.mirror.apply_claims() is False
        plugin.mirror.full_scan()

        self._new_pod(tree, any_store, exports)

        assert (tree / "pdr" / "tree" / "x").read_bytes() == b"x"
        fresh = _plugin(tree, any_store, PDR, exports=exports)
        assert fresh.start() is False
        fresh.mirror.full_scan()
        fresh.publisher.collect_garbage()
        manifest = fresh.manifest("pdr")
        assert manifest.withheld is True
        assert sorted(manifest.files) == ["a.conf", "tree/x"]
        assert fresh.files("other") == ["a.conf"]
        assert set(self._bodies(any_store)) >= {"a.conf", "tree/x"}

    def test_rejection_found_at_the_start_of_a_pod_keeps_the_file_list(self, any_store, tree):
        """The pod that published stopped before it saw UFM take the path."""
        exports = [
            _export(tree, "pdr", SHARED, members=(BLOB, TREE)),
            _export(tree, "other", "/opt/ufm/files/conf/pdr-only"),
        ]
        assert _plugin(tree, any_store, PDR, exports=exports).start()
        assert _ufm(tree, any_store).start()

        fresh = _plugin(tree, any_store, PDR, exports=exports)
        assert fresh.start() is False
        fresh.mirror.full_scan()

        manifest = fresh.manifest("pdr")
        assert manifest.withheld is True
        assert sorted(manifest.files) == ["a.conf", "tree/x"]
        assert fresh.files("pdr") == []

    def test_rejection_found_at_a_start_with_every_export_rejected_is_withheld(
        self, any_store, tree
    ):
        """The publisher is not started, and the old manifest must not stay visible."""
        exports = [_export(tree, "pdr", SHARED, members=(BLOB, TREE))]
        assert _plugin(tree, any_store, PDR, exports=exports).start()
        ufm = _ufm(tree, any_store)
        assert ufm.start()
        epoch = _epoch(any_store, "plugin:pdr")
        ufm_manifest = any_store.get(keys.manifest_key(DEPLOYMENT, "ufm", "conf"))[0]

        fresh = _plugin(tree, any_store, PDR, exports=exports)
        assert fresh.start() is False

        manifest = fresh.manifest("pdr")
        assert manifest.withheld is True
        assert sorted(manifest.files) == ["a.conf", "tree/x"]
        assert fresh.files("pdr") == []
        # No epoch was taken, and UFM's manifest is as it was.
        assert _epoch(any_store, "plugin:pdr") == epoch
        assert not fresh.publisher.started
        assert any_store.get(keys.manifest_key(DEPLOYMENT, "ufm", "conf"))[0] == ufm_manifest
        revision = manifest.revision
        assert fresh.start() is False
        assert fresh.manifest("pdr").revision == revision

        # Accepted again: published again by the same pod.
        assert ufm.claims.release("ufm") == 1
        assert fresh.start()
        assert fresh.manifest("pdr").withheld is False
        assert fresh.files("pdr") == ["a.conf", "tree/x"]

    def test_second_install_of_an_owner_does_not_withhold_the_manifest_of_the_first(
        self, any_store, tree
    ):
        first = _plugin(tree, any_store, PDR, claimant="ns/one/pdr")
        assert first.start()
        body = any_store.get(keys.manifest_key(DEPLOYMENT, "plugin:pdr", "pdr"))[0]

        second = _plugin(tree, any_store, PDR, claimant="ns/two/pdr")
        assert second.start() is False

        assert any_store.get(keys.manifest_key(DEPLOYMENT, "plugin:pdr", "pdr"))[0] == body
        assert first.manifest("pdr").withheld is False

    def test_second_install_rejected_by_a_third_owner_does_not_withhold_the_first(
        self, any_store, tree
    ):
        """The conflict that is reported is with another owner, not with the first install."""
        tfs_path = "/opt/ufm/files/conf/tfs-only"
        assert _plugin(tree, any_store, PDR).start()
        first = _plugin(
            tree, any_store, TFS, exports=[_export(tree, "tfs", tfs_path)], claimant="ns/one/tfs"
        )
        assert first.start()
        body = any_store.get(keys.manifest_key(DEPLOYMENT, "plugin:tfs", "tfs"))[0]

        second = _plugin(
            tree, any_store, TFS, exports=[_export(tree, "tfs", SHARED)], claimant="ns/two/tfs"
        )
        assert second.start() is False

        assert any_store.get(keys.manifest_key(DEPLOYMENT, "plugin:tfs", "tfs"))[0] == body
        assert first.files("tfs") == ["a.conf"]

    def test_install_that_only_imports_leaves_another_install_of_its_owner_alone(
        self, any_store, tree
    ):
        first = _plugin(tree, any_store, PDR, claimant="ns/one/pdr")
        assert first.start()
        epoch = _epoch(any_store, "plugin:pdr")
        body = any_store.get(keys.manifest_key(DEPLOYMENT, "plugin:pdr", "pdr"))[0]

        second = _plugin(
            tree,
            any_store,
            PDR,
            exports=[],
            imports=[_import("conf", "ufm", "conf")],
            claimant="ns/two/pdr",
        )
        second.start()
        second.mirror.full_scan()
        first.mirror.full_scan()

        assert _epoch(any_store, "plugin:pdr") == epoch
        assert any_store.get(keys.manifest_key(DEPLOYMENT, "plugin:pdr", "pdr"))[0] == body
        assert not first.publisher.fenced
        assert first.files("pdr") == ["a.conf"]

    def test_export_accepted_again_in_the_same_pod_is_published_again(self, any_store, tree):
        plugin, ufm, _exports = self._taken_over(any_store, tree)
        assert plugin.mirror.apply_claims() is False
        plugin.mirror.full_scan()
        assert ufm.claims.release("ufm") == 1

        assert plugin.mirror.apply_claims() is True
        plugin.mirror.full_scan()

        assert plugin.manifest("pdr").withheld is False
        assert plugin.files("pdr") == ["a.conf", "tree/x"]

    def test_export_removed_from_the_classifier_is_still_emptied(self, any_store, tree):
        """Only a rejected claim keeps the list; a removal by the operator does not."""
        exports = [
            _export(tree, "pdr", SHARED, members=(BLOB, TREE)),
            _export(tree, "other", "/opt/ufm/files/conf/pdr-only"),
        ]
        plugin = _plugin(tree, any_store, PDR, exports=exports)
        assert plugin.start()

        assert plugin.reload(dict(_doc(PDR, exports[1:]), retiredExports=["pdr"]))
        plugin.mirror.full_scan()

        manifest = plugin.manifest("pdr")
        assert manifest.withheld is False
        assert manifest.files == {}

    def test_rejected_export_stops_even_when_the_switch_fails(self, any_store, tree, caplog):
        """The watches of the remaining entries cannot be set up after the takeover."""
        plugin = _plugin(tree, any_store, PDR)
        plugin.start()
        _ufm(tree, any_store).start()
        switch = plugin.mirror.reload

        def cannot_watch(_classifier):
            raise ReloadRejected("cannot watch every path of the new classifier")

        plugin.mirror.reload = cannot_watch
        assert plugin.mirror.apply_claims() is None

        assert plugin.ready() == 503
        assert 'state_mirror_claim_conflict{export="pdr"} 1' in plugin.metrics()
        assert "stopped publishing 1 entry of rejected export(s) pdr" in caplog.text
        (tree / "pdr" / "a.conf").write_bytes(b"changed after the rejection")
        entry = plugin.mirror._resolver.resolve(str(tree / "pdr" / "a.conf"))
        plugin.mirror._mark_dirty(entry)
        plugin.mirror.drain_once(now=0.0, rate_limited=False)
        plugin.mirror.full_scan()
        assert any_store.get("ufm:fabric-a:owner:plugin:pdr:pdr:a.conf")[0] == b"pdr"

        # The next claim check completes the switch.
        plugin.mirror.reload = switch
        assert plugin.mirror.apply_claims() is False
        plugin.mirror.full_scan()
        assert plugin.files("pdr") == []

    def test_waiting_manifest_change_of_a_rejected_export_is_not_written(self, any_store, tree):
        """A manifest change was waiting when the switch to the accepted exports failed."""
        plugin = _plugin(tree, any_store, PDR)
        plugin.start()
        _ufm(tree, any_store).start()
        switch = plugin.mirror.reload
        publisher = plugin.mirror._publisher
        state = publisher._exports["pdr"]
        listed = plugin.files("pdr")
        assert listed
        state.files = {}
        state.dirty = True

        def cannot_watch(_classifier):
            raise ReloadRejected("cannot watch every path of the new classifier")

        plugin.mirror.reload = cannot_watch
        assert plugin.mirror.apply_claims() is None
        assert publisher.commit().succeeded
        plugin.mirror.drain_once(now=0.0, rate_limited=False)
        plugin.mirror.full_scan()

        assert plugin.files("pdr") == listed

        # The switch writes the manifest of the export it drops.
        plugin.mirror.reload = switch
        assert plugin.mirror.apply_claims() is False
        plugin.mirror.full_scan()
        assert plugin.files("pdr") == []

    def _stopped_plugin(self, any_store, tree):
        """A plugin whose export UFM took, and whose switch to the rest failed."""
        plugin = _plugin(tree, any_store, PDR)
        plugin.start()
        ufm = _ufm(tree, any_store)
        ufm.start()
        switch = plugin.mirror.reload

        def cannot_watch(_classifier):
            raise ReloadRejected("cannot watch every path of the new classifier")

        plugin.mirror.reload = cannot_watch
        assert plugin.mirror.apply_claims() is None
        return plugin, ufm, switch

    def test_stopped_export_that_is_accepted_again_is_published_again(self, any_store, tree):
        plugin, ufm, switch = self._stopped_plugin(any_store, tree)
        assert ufm.claims.release("ufm") == 1

        # Accepted again, but its handlers cannot be built yet: still not ready.
        assert plugin.mirror.apply_claims() is None
        assert plugin.ready() == 503

        plugin.mirror.reload = switch
        assert plugin.mirror.apply_claims() is True
        assert plugin.ready() == 200
        (tree / "pdr" / "a.conf").write_bytes(b"changed after the recovery")
        assert plugin.mirror.full_scan().succeeded
        assert any_store.get("ufm:fabric-a:owner:plugin:pdr:pdr:a.conf")[0] == (
            b"changed after the recovery"
        )

    def test_full_delete_queue_still_drops_its_oldest_after_an_export_was_stopped(
        self, any_store, tree
    ):
        other = _export(tree, "other", "/opt/ufm/files/conf/plugins/pdr", [TREE])
        plugin = _plugin(tree, any_store, PDR, exports=[_export(tree, "pdr", SHARED), other])
        plugin.start()
        _ufm(tree, any_store).start()
        plugin.mirror.reload = lambda _classifier: (_ for _ in ()).throw(RuntimeError("no watch"))
        assert plugin.mirror.apply_claims() is None
        plugin.mirror._max_queue = 2

        entry = plugin.mirror._resolver.resolve(str(tree / "other" / "tree" / "x"))
        for name in ("one", "two", "three"):
            plugin.mirror._mark_delete(entry, str(tree / "other" / "tree" / name))

        assert len(plugin.mirror._pending_deletes) == 2

    def test_plugin_cannot_take_a_path_from_ufm(self, any_store, tree):
        ufm = _ufm(tree, any_store)
        ufm.start()

        assert not _plugin(tree, any_store, PDR).start()

        assert ufm.mirror.apply_claims() is True
        assert _index(any_store).exports["ufm/conf"].state == STATE_CLAIMED

    def test_ufm_is_rejected_only_by_another_ufm_claimant(self, any_store, tree):
        _ufm(tree, any_store, claimant="ns/ufm-1/ufm").start()
        second = _ufm(tree, any_store, claimant="ns/ufm-2/ufm")

        assert not second.start()

        assert second.ready() == 503
        assert _index(any_store).exports["ufm/conf"].claimant == "ns/ufm-1/ufm"


class TestSubscriptions:
    def _subscriber(self, tree, store, required):
        return _plugin(
            tree,
            store,
            PDR,
            exports=[],
            imports=[_import("ufm-conf", UFM, "conf", required)],
        )

    def test_optional_import_without_an_owner_is_recorded_and_ready(self, any_store, tree):
        sidecar = self._subscriber(tree, any_store, required=False)

        assert sidecar.start()

        sub = _index(any_store).subscriptions["plugin:pdr/ufm-conf"]
        assert (sub.subscriber, sub.owner, sub.export, sub.required, sub.claimant) == (
            "plugin:pdr",
            "ufm",
            "conf",
            False,
            "ns/pdr/pdr",
        )
        assert 'state_mirror_import_unowned{import="ufm-conf"} 1' in sidecar.metrics()

    def test_required_import_without_an_owner_is_not_ready(self, any_store, tree, caplog):
        sidecar = self._subscriber(tree, any_store, required=True)

        assert not sidecar.start()

        assert sidecar.ready() == 503
        assert (
            "import ufm-conf: no owner has claimed its export (required: not ready)" in caplog.text
        )

    def test_import_is_owned_once_the_owner_claims(self, any_store, tree):
        sidecar = self._subscriber(tree, any_store, required=True)
        sidecar.start()
        _ufm(tree, any_store).start()

        assert sidecar.start()

        assert sidecar.ready() == 200
        assert 'state_mirror_import_unowned{import="ufm-conf"} 0' in sidecar.metrics()

    def test_releasing_a_synced_owner_preserves_readiness_until_restart(
        self, any_store, tree, monkeypatch, caplog
    ):
        views = tree / "views"
        views.mkdir()
        monkeypatch.setenv(VIEW_ROOTS_ENV, str(views))
        imported = _import("ufm-conf", UFM, "conf", required=True)
        imported["destination"] = str(views / "conf")

        def importer():
            pod = _plugin(tree, any_store, exports=[], imports=[imported])
            subscriber = Subscriber(
                pod.mirror._classifier, any_store, on_status=pod.state.set_imports
            )
            return pod, subscriber

        pod, subscriber = importer()
        assert not pod.start()
        assert pod.ready() == 503
        owner = _ufm(tree, any_store)
        assert owner.start()
        assert pod.start()
        assert pod.ready() == 503
        subscriber.run_once(now=0)
        assert pod.ready() == 200
        assert (views / "conf" / "a.conf").read_bytes() == b"conf"

        caplog.clear()
        assert owner.claims.release(UFM) == 1
        assert pod.mirror.apply_claims()
        assert pod.ready() == 200
        assert "no owner has claimed its export" in caplog.text
        assert "deployment fabric-a, expected ufm/conf" in caplog.text
        assert "not ready" not in caplog.text
        assert 'state_mirror_import_unowned{import="ufm-conf"} 1' in pod.metrics()
        assert (views / "conf" / "a.conf").read_bytes() == b"conf"

        # Even a complete retained manifest cannot replace a claim on restart.
        restarted, new_subscriber = importer()
        new_subscriber.run_once(now=0)
        assert new_subscriber.status()["ufm-conf"].synced
        assert not restarted.start()
        assert restarted.ready() == 503

    def test_rejected_export_does_not_count_as_an_owner(self, any_store, tree):
        _plugin(tree, any_store, TFS).start()
        rejected = _plugin(tree, any_store, PDR)
        rejected.start()
        subscriber = _plugin(
            tree,
            any_store,
            "plugin:reader",
            exports=[],
            imports=[_import("pdr-conf", PDR, "pdr", required=True)],
        )

        assert not subscriber.start()


class TestDisableAndEnable:
    def test_claim_is_kept_while_the_plugin_is_disabled(self, any_store, tree):
        _plugin(tree, any_store, PDR).start()
        claimed_at = _index(any_store).exports["plugin:pdr/pdr"].claimed_at

        # Disabled: the Deployment is removed, nothing runs. Another plugin
        # tries to take the path meanwhile.
        assert not _plugin(tree, any_store, TFS).start()

        # Enabled again: a new pod with the same claimant.
        again = _plugin(tree, any_store, PDR)
        assert again.start()
        record = _index(any_store).exports["plugin:pdr/pdr"]
        assert (record.state, record.claimed_at) == (STATE_CLAIMED, claimed_at)
        assert again.files("pdr") == ["a.conf"]


class TestReload:
    def test_reload_with_a_conflict_keeps_the_classifier_and_stays_ready(self, any_store, tree):
        _plugin(tree, any_store, PDR).start()
        sidecar = _plugin(
            tree,
            any_store,
            TFS,
            exports=[_export(tree, "other", "/opt/ufm/files/conf/plugins/tfs")],
        )
        assert sidecar.start()
        before = any_store.get(INDEX_KEY)[0]

        applied = sidecar.reload(
            _doc(
                TFS,
                [
                    _export(tree, "other", "/opt/ufm/files/conf/plugins/tfs"),
                    _export(tree, "tfs", SHARED),
                ],
            )
        )

        assert not applied
        assert sidecar.ready() == 200
        assert "state_mirror_classifier_reload_failed 1" in sidecar.metrics()
        assert 'state_mirror_claim_conflict{export="tfs"} 1' in sidecar.metrics()
        assert "state_mirror_claim_rejections_total 1" in sidecar.metrics()
        assert sidecar.files("tfs") is None
        assert sidecar.files("other") == ["a.conf"]
        # A refused change leaves the index as it was.
        assert any_store.get(INDEX_KEY)[0] == before

    def test_reload_claims_an_added_export_and_releases_a_removed_one(self, any_store, tree):
        other = _export(tree, "other", "/opt/ufm/files/conf/plugins/tfs")
        sidecar = _plugin(tree, any_store, TFS, exports=[other])
        sidecar.start()

        assert sidecar.reload(
            dict(_doc(TFS, [_export(tree, "tfs", SHARED)]), retiredExports=["other"])
        )

        index = _index(any_store)
        assert sorted(index.exports) == ["plugin:tfs/tfs"]
        assert sidecar.files("tfs") == ["a.conf"]
        assert sidecar.files("other") == []
        # The released path is free for another owner.
        assert _plugin(
            tree, any_store, PDR, exports=[dict(other, name="pdr", root=str(tree / "pdr"))]
        ).start()


class TestFailedReloadRollback:
    def _sidecar_that_fails_to_reload(self, any_store, tree, caplog, other_takes_the_path):
        other = _export(tree, "other", "/opt/ufm/files/conf/plugins/tfs")
        sidecar = _plugin(tree, any_store, TFS, exports=[other])
        assert sidecar.start()
        rival = _plugin(
            tree, any_store, PDR, exports=[dict(other, name="pdr", root=str(tree / "pdr"))]
        )

        def reload_fails(_classifier):
            # The claim of the removed export is released by now.
            if other_takes_the_path:
                assert not rival.claims.claim(rival.mirror._declared).rejected
            raise RuntimeError("cannot watch the new paths")

        sidecar.mirror.reload = reload_fails
        caplog.clear()
        assert not sidecar.reload(
            dict(_doc(TFS, [_export(tree, "tfs", SHARED)]), retiredExports=["other"])
        )
        return sidecar

    @pytest.mark.parametrize("recovery", ["scan", "reload"])
    def test_transient_rollback_failure_keeps_authorization(
        self, any_store, tree, monkeypatch, recovery
    ):
        other = _export(tree, "other", "/opt/ufm/files/conf/plugins/tfs")
        original = _doc(TFS, [other])
        attempted = dict(_doc(TFS, [_export(tree, "tfs", SHARED)]), retiredExports=["other"])
        sidecar = _plugin(tree, any_store, TFS, exports=[other])
        assert sidecar.start()
        claim = sidecar.claims.claim
        reload = sidecar.mirror.reload
        failing = False

        def flaky_claim(classifier, **kwargs):
            if failing:
                raise ConnectionError("rollback backend unavailable")
            return claim(classifier, **kwargs)

        def fail_reload(classifier):
            nonlocal failing
            failing = True
            raise RuntimeError("cannot watch new paths")

        monkeypatch.setattr(sidecar.claims, "claim", flaky_claim)
        monkeypatch.setattr(sidecar.mirror, "reload", fail_reload)
        assert not sidecar.reload(attempted)
        assert sorted(_index(any_store).exports) == ["plugin:tfs/tfs"]
        assert sidecar.mirror._pending_claim_restore is not None

        # Another reload must not replace the pending transaction while the
        # backend is unavailable, even if the file is otherwise valid.
        pending = sidecar.mirror._pending_claim_restore
        assert not sidecar.reload(attempted)
        assert sidecar.mirror._pending_claim_restore is pending
        assert sidecar.mirror.apply_claims() is None
        assert sidecar.mirror._pending_claim_restore is pending

        failing = False
        monkeypatch.setattr(sidecar.mirror, "reload", reload)
        if recovery == "scan":
            # Restoring the original file does not trigger a changed reload.
            assert not sidecar.reload(original)
            assert sidecar.mirror.apply_claims()
            assert sorted(_index(any_store).exports) == ["plugin:tfs/other"]
        else:
            assert sidecar.reload(attempted)
            assert sorted(_index(any_store).exports) == ["plugin:tfs/tfs"]
        assert sidecar.mirror._pending_claim_restore is None
        # Temporary retirement permission never leaks into the user's config.
        assert "tfs" not in sidecar.mirror._declared.retired_exports

    def test_lost_activation_reply_completes_without_claim_rollback(
        self, any_store, tree, monkeypatch
    ):
        other = _export(tree, "other", "/opt/ufm/files/conf/plugins/tfs")
        sidecar = _plugin(tree, any_store, TFS, exports=[other])
        assert sidecar.start()
        record_key = keys.publisher_key(DEPLOYMENT, TFS)
        put = any_store.put_if_unchanged
        saved = []
        rolled_back = []
        restore = sidecar.mirror._restore_claims

        def restore_claims(attempted):
            rolled_back.append(attempted)
            return restore(attempted)

        def lose_reply(key, expected, body, meta, **kwargs):
            if key == record_key and "tfs" in json.loads(body).get("exports", []) and not saved:
                assert put(key, expected, body, meta, **kwargs)
                saved.append(True)
                raise ConnectionError("activation reply lost")
            return put(key, expected, body, meta, **kwargs)

        monkeypatch.setattr(any_store, "put_if_unchanged", lose_reply)
        monkeypatch.setattr(sidecar.mirror, "_restore_claims", restore_claims)
        assert sidecar.reload(_doc(TFS, [other, _export(tree, "tfs", SHARED)]))
        assert saved == [True]
        assert rolled_back == []
        assert sorted(_index(any_store).exports) == ["plugin:tfs/other", "plugin:tfs/tfs"]
        assert {export.name for export in sidecar.mirror._declared.exports} == {"other", "tfs"}
        assert sidecar.files("tfs") == ["a.conf"]

    def test_activation_recovery_precedes_claim_rollback_and_original_restart(
        self, any_store, tree, monkeypatch
    ):
        other = _export(tree, "other", "/opt/ufm/files/conf/plugins/tfs")
        original = _doc(TFS, [other])
        attempted = dict(_doc(TFS, [_export(tree, "tfs", SHARED)]), retiredExports=["other"])
        sidecar = _plugin(tree, any_store, TFS, exports=[other])
        assert sidecar.start()
        record_key = keys.publisher_key(DEPLOYMENT, TFS)
        put = any_store.put_if_unchanged
        get = any_store.get
        outage = {"saved": False, "unreadable": False}

        def lose_reply(key, expected, body, meta, **kwargs):
            if (
                key == record_key
                and "tfs" in json.loads(body).get("exports", [])
                and not outage["saved"]
            ):
                assert put(key, expected, body, meta, **kwargs)
                outage.update(saved=True, unreadable=True)
                raise ConnectionError("activation reply lost")
            return put(key, expected, body, meta, **kwargs)

        def readback(key):
            if key == record_key and outage["unreadable"]:
                raise ConnectionError("activation readback unavailable")
            return get(key)

        monkeypatch.setattr(any_store, "put_if_unchanged", lose_reply)
        monkeypatch.setattr(any_store, "get", readback)
        assert not sidecar.reload(attempted)
        assert sorted(_index(any_store).exports) == ["plugin:tfs/tfs"]
        assert sidecar.publisher._pending_activation_restore is not None
        assert sidecar.mirror._pending_claim_restore is not None
        assert sidecar.mirror.apply_claims() is None

        outage["unreadable"] = False
        assert not sidecar.reload(original)
        assert sidecar.mirror.apply_claims()
        assert sidecar.publisher._pending_activation_restore is None
        assert sidecar.mirror._pending_claim_restore is None
        assert sorted(_index(any_store).exports) == ["plugin:tfs/other"]
        assert PublisherRecord.from_body(any_store.get(record_key)[0], record_key).exports == (
            "other",
        )
        assert _plugin(tree, any_store, TFS, exports=[other]).start()

    def test_lost_claim_is_logged_and_shown(self, any_store, tree, caplog):
        sidecar = self._sidecar_that_fails_to_reload(any_store, tree, caplog, True)

        assert "could not put the previous ownership claims back" in caplog.text
        assert "another owner took them" in caplog.text
        assert 'state_mirror_claim_conflict{export="other"} 1' in sidecar.metrics()

    def test_restored_claims_are_not_reported(self, any_store, tree, caplog):
        sidecar = self._sidecar_that_fails_to_reload(any_store, tree, caplog, False)

        assert "could not put the previous ownership claims back" not in caplog.text
        assert sorted(_index(any_store).exports) == ["plugin:tfs/other"]
        assert sidecar.ready() == 200


class TestUnusableIndex:
    def test_index_of_another_deployment_blocks_startup(self, any_store, tree):
        body = index_mod.Index("fabric-b").to_body()
        any_store.put(INDEX_KEY, body, wire.build_meta(body, "state_mirror_index", "v", "w"))
        sidecar = _ufm(tree, any_store)

        assert not sidecar.start()

        assert sidecar.ready() == 503
        assert sidecar.files("conf") is None

    def test_backend_failure_while_claiming_is_retried(self, any_store, tree):
        sidecar = _ufm(tree, any_store)
        real = any_store.get

        def down(key):
            if key == INDEX_KEY:
                raise wire.WireError("backend down", reason="timeout")
            return real(key)

        any_store.get = down
        assert not sidecar.start()
        assert sidecar.files("conf") is None

        any_store.get = real
        assert sidecar.start()
        assert sidecar.files("conf") == ["a.conf"]


class TestClassifierCorrectedDuringStartup:
    def test_removing_the_rejected_export_lets_the_sidecar_start(self, any_store, tree):
        assert _plugin(tree, any_store, PDR).start()
        free = _export(tree, "other", "/opt/ufm/files/conf/plugins/tfs")
        second = _plugin(tree, any_store, TFS, exports=[_export(tree, "tfs", SHARED), free])
        assert not second.start()
        assert second.ready() == 503

        # The operator takes the conflicting export out of the mounted file.
        second.path.write_text(yaml.safe_dump(_doc(TFS, [free])))

        assert second.start()
        assert second.ready() == 200
        assert second.files("other") == ["a.conf"]
        assert second.files("tfs") is None
        assert sorted(_index(any_store).exports) == ["plugin:pdr/pdr", "plugin:tfs/other"]

    def test_file_that_still_conflicts_keeps_the_sidecar_waiting(self, any_store, tree):
        assert _plugin(tree, any_store, PDR).start()
        second = _plugin(tree, any_store, TFS)
        assert not second.start()

        second.path.write_text(yaml.safe_dump(_doc(TFS, [_export(tree, "tfs-2", SHARED)])))

        assert not second.start()
        assert second.ready() == 503
        assert not second.publisher.started


class TestStartupRetriesStayAlive:
    """A startup attempt that stops before the scan still shows the loop is alive."""

    @staticmethod
    def _long_ago(sidecar):
        """As if the last scan of an earlier attempt ran past the liveness timeout."""
        sidecar.state.heartbeat()
        sidecar.state.last_loop_tick -= 10 * LIVENESS_TIMEOUT_S
        assert not sidecar.state.is_alive()

    def test_index_that_cannot_be_read(self, any_store, tree):
        sidecar = _ufm(tree, any_store)
        real = any_store.get

        def down(key):
            if key == INDEX_KEY:
                raise wire.WireError("backend down", reason="timeout")
            return real(key)

        any_store.get = down
        self._long_ago(sidecar)

        assert not sidecar.start()

        assert sidecar.state.is_alive()
        assert handle_request("/healthz", sidecar.state)[0] == 200

    def test_every_export_rejected(self, any_store, tree):
        assert _plugin(tree, any_store, PDR, claimant="ns/release-1/pdr").start()
        second = _plugin(tree, any_store, PDR, claimant="ns/release-2/pdr")
        self._long_ago(second)

        assert not second.start()

        assert second.state.is_alive()

    def test_publisher_that_cannot_take_its_epoch(self, any_store, tree):
        sidecar = _ufm(tree, any_store)
        real = any_store.get

        def down(key):
            if key == keys.publisher_key(DEPLOYMENT, "ufm"):
                raise wire.WireError("backend down", reason="timeout")
            return real(key)

        any_store.get = down
        self._long_ago(sidecar)

        assert not sidecar.start()

        assert not sidecar.publisher.started
        assert sidecar.state.is_alive()


class TestCommand:
    @pytest.fixture
    def cli(self, any_store, monkeypatch):
        from state_mirror import backends

        monkeypatch.setattr(backends, "backend_from_env", lambda: "fake")
        monkeypatch.setattr(backends, "build_store", lambda _backend: any_store)
        monkeypatch.setattr("state_mirror.logconfig.setup_logging", lambda name: index_mod.log)

        def run(*argv):
            return index_mod.main(["--deployment-id", DEPLOYMENT, *argv])

        return run

    def test_show_lists_per_file_owner_subscribers_and_revision(self, any_store, tree, cli, capsys):
        ufm = _ufm(tree, any_store, [_export(tree, "conf", SHARED, [BLOB, TREE])])
        ufm.start()
        (tree / "conf" / "a.conf").write_bytes(b"changed")
        ufm.mirror.full_scan()
        _plugin(
            tree, any_store, PDR, exports=[], imports=[_import("ufm-conf", UFM, "conf")]
        ).start()

        assert cli("show") == 0

        shown = json.loads(capsys.readouterr().out)
        assert shown["files"] == [
            {
                "shared_path": f"{SHARED}/a.conf",
                "owner": "ufm",
                "export": "conf",
                "revision": 2,
                "subscribers": ["plugin:pdr"],
                "owner_running": True,
            },
            {
                "shared_path": f"{SHARED}/tree/x",
                "owner": "ufm",
                "export": "conf",
                "revision": 1,
                "subscribers": ["plugin:pdr"],
                "owner_running": True,
            },
        ]
        assert shown["exports"]["ufm/conf"]["claimant"] == "ns/ufm/ufm"
        assert shown["subscriptions"][0]["owned"] is True
        assert shown["owners"]["ufm"]["epoch"] == 1

    def test_show_marks_a_disabled_owner_as_not_running(self, any_store, tree, cli, capsys):
        _plugin(tree, any_store, PDR).start()

        # Nothing writes the heartbeat any more: the plugin is disabled.
        assert cli("show", "--stale-after", "-1") == 0

        shown = json.loads(capsys.readouterr().out)
        assert shown["owners"]["plugin:pdr"]["running"] is False
        assert shown["files"][0]["owner_running"] is False
        # The claim and the file list are still there.
        assert shown["exports"]["plugin:pdr/pdr"]["state"] == "claimed"

    def test_show_reports_an_import_that_nobody_owns(self, any_store, tree, cli, capsys):
        _plugin(
            tree, any_store, PDR, exports=[], imports=[_import("ufm-conf", UFM, "conf")]
        ).start()

        assert cli("show") == 0

        assert json.loads(capsys.readouterr().out)["subscriptions"][0]["owned"] is False

    def test_release_removes_the_claims_of_one_owner_and_keeps_its_data(
        self, any_store, tree, cli, capsys
    ):
        plugin = _plugin(tree, any_store, PDR, imports=[_import("ufm-conf", UFM, "other")])
        plugin.start()
        _ufm(tree, any_store, [_export(tree, "conf", "/opt/ufm/files/conf/ufm")]).start()

        assert cli("release", "--owner", "plugin:pdr") == 0

        assert "released 2 record(s) of plugin:pdr" in capsys.readouterr().out
        index = _index(any_store)
        assert sorted(index.exports) == ["ufm/conf"]
        assert index.subscriptions == {}
        assert plugin.files("pdr") == ["a.conf"]
        assert cli("release", "--owner", "plugin:pdr") == 0
        assert "released 0 record(s)" in capsys.readouterr().out

    def test_no_deployment_id_is_a_usage_error(self, monkeypatch, capsys):
        monkeypatch.delenv("STATE_MIRROR_DEPLOYMENT_ID", raising=False)
        monkeypatch.delenv("CLASSIFIER_PATH", raising=False)
        assert index_mod.main(["show"]) == 2
        assert "no deployment ID" in capsys.readouterr().err


class TestExplicitRetirementGuard:
    def test_missing_export_does_not_release_claims(self, any_store, tree):
        exports = [
            _export(tree, "pdr", SHARED),
            _export(tree, "other", "/opt/ufm/files/conf/pdr-only"),
        ]
        plugin = _plugin(tree, any_store, PDR, exports=exports)
        assert plugin.start()
        before = any_store.get(INDEX_KEY)
        record = any_store.get(keys.publisher_key(DEPLOYMENT, PDR))
        assert not plugin.reload(_doc(PDR, exports[1:]))
        assert any_store.get(INDEX_KEY) == before
        assert any_store.get(keys.publisher_key(DEPLOYMENT, PDR)) == record
        assert plugin.files("pdr") == ["a.conf"]


@pytest.mark.parametrize("release_claims", [False, True])
def test_retirement_refusal_before_handoff_and_on_start(any_store, tree, caplog, release_claims):
    from state_mirror.classifier import RetirementError
    from state_mirror.upgrade import _check_sharing

    original = _ufm(tree, any_store, exports=[_export(tree, "other", SHARED)])
    assert original.start()
    if release_claims:
        any_store.delete(INDEX_KEY)
    target = _ufm(tree, any_store)
    before = any_store.get(INDEX_KEY)
    with pytest.raises(RetirementError, match="other"):
        _check_sharing(target.mirror._declared, any_store, None, None, False, "ns/ufm/ufm")
    assert any_store.get(INDEX_KEY) == before
    for _ in range(3):
        assert not target.start()
    assert caplog.text.count("classifier refused") == 1
    assert not any(target.state.backend_errors.values())
    code, _, body = handle_request("/ready", target.state)
    assert code == 503
    assert b"retiredExports" in body
    assert b"other" in body


def test_rejected_export_removal_requires_retirement_on_reload_and_restart(any_store, tree):
    exports = [
        _export(tree, "pdr", SHARED),
        _export(tree, "other", "/opt/ufm/files/conf/pdr-only"),
    ]
    plugin = _plugin(tree, any_store, exports=exports)
    assert plugin.start()
    assert _ufm(tree, any_store).start()
    plugin.mirror.apply_claims()
    assert _index(any_store).exports["plugin:pdr/pdr"].state == STATE_REJECTED
    assert not plugin.reload(_doc(PDR, exports[1:]))
    assert not _plugin(tree, any_store, exports=exports[1:]).start()
    assert plugin.reload(dict(_doc(PDR, exports[1:]), retiredExports=["pdr"]))


@pytest.mark.parametrize("restart", ["immediate", "shutdown", "kill"])
def test_lost_reload_claim_reply_restores_original_ownership(any_store, tree, monkeypatch, restart):
    original = _plugin(tree, any_store)
    assert original.start()
    put = any_store.put_if_unchanged
    lost = []

    def lose_reply(key, *args, **kwargs):
        if lost and key == INDEX_KEY and restart != "immediate":
            raise ConnectionError("rollback unavailable")
        saved = put(key, *args, **kwargs)
        if saved and key == INDEX_KEY and not lost:
            lost.append(key)
            raise ConnectionError("lost claim reply")
        return saved

    monkeypatch.setattr(any_store, "put_if_unchanged", lose_reply)
    attempted = [
        _export(tree, "pdr", SHARED),
        _export(tree, "other", "/opt/ufm/files/conf/pdr-only"),
    ]
    assert not original.reload(_doc(PDR, attempted))
    assert lost
    monkeypatch.setattr(any_store, "put_if_unchanged", put)
    if restart != "immediate":
        assert "plugin:pdr/other" in _index(any_store).exports
    if restart == "shutdown":
        assert original.mirror._final_scan()
    if restart != "kill":
        assert sorted(_index(any_store).exports) == ["plugin:pdr/pdr"]
    assert _plugin(tree, any_store).start()
    assert sorted(_index(any_store).exports) == ["plugin:pdr/pdr"]
