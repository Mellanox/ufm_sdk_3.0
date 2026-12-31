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

"""Tests for the transactional UFM no-PVC upgrade handoff."""

import base64
import copy

import pytest

from state_mirror import identity, restore, wire
from state_mirror.classifier import Classifier
from state_mirror.store import DEPLOYMENT_LABEL, ConfigMapStore, RedisStore
from state_mirror.upgrade import (
    HANDOFF_LABEL,
    HANDOFF_LABEL_VALUE,
    MANIFEST_KEY,
    UpgradeError,
    UpgradeManifest,
    _commit_target_from_env,
    commit,
    compare_versions,
    load_manifest,
    preflight,
)

OPERATION_ID = "0123456789abcdef0123456789abcdef"


class FakeConfigMaps:
    def __init__(self):
        self.objs = {}
        self.next_resource_version = 1
        self.before_cas = None

    def probe_cms(self, label_selector):
        self.list_cms(label_selector, metadata_only=True)

    def read_cm(self, name):
        value = self.objs.get(name)
        return copy.deepcopy(value) if value is not None else None

    def write_cm(self, name, *, labels, annotations, data, binary_data):
        self.objs[name] = {
            "name": name,
            "resource_version": str(self.next_resource_version),
            "labels": dict(labels),
            "annotations": dict(annotations),
            "data": dict(data),
            "binary_data": dict(binary_data),
        }
        self.next_resource_version += 1

    def write_cm_cas(
        self,
        name,
        *,
        expected_resource_version,
        labels,
        annotations,
        data,
        binary_data,
    ):
        if self.before_cas is not None:
            hook, self.before_cas = self.before_cas, None
            hook(self)
        current = self.objs.get(name)
        current_version = current["resource_version"] if current is not None else None
        if current_version != expected_resource_version:
            return False
        self.write_cm(
            name,
            labels=labels,
            annotations=annotations,
            data=data,
            binary_data=binary_data,
        )
        return True

    def delete_cm(self, name):
        self.objs.pop(name, None)

    def list_cms(self, label_selector, *, metadata_only=False):
        labels = dict(item.split("=", 1) for item in label_selector.split(","))
        return [
            copy.deepcopy(obj)
            for obj in self.objs.values()
            if all(obj.get("labels", {}).get(k) == v for k, v in labels.items())
        ]

    def source_gv(self, value="old-gv\n", binary=False):
        encoded = base64.b64encode(value.encode("utf-8")).decode("ascii")
        self.objs["ufm-gv-cfg"] = {
            "name": "ufm-gv-cfg",
            "labels": {},
            "annotations": {},
            "data": {} if binary else {"gv.cfg": value},
            "binary_data": {"gv.cfg": encoded} if binary else {},
        }


@pytest.fixture(params=["configmap", "redis"])
def backend(request, fake_redis):
    api = FakeConfigMaps()
    store = ConfigMapStore(api) if request.param == "configmap" else RedisStore(fake_redis)
    return store, api


@pytest.fixture
def classifier():
    return Classifier.from_dict(
        {
            "entries": [
                {
                    "path": "/opt/ufm/files/conf/a.json",
                    "handler": "blob",
                    "redis_key": "ufm:state:a",
                },
                {
                    "path": "/opt/ufm/files/conf/plugins",
                    "handler": "directory",
                    "redis_key_prefix": "ufm:plugins:",
                    "recursive": True,
                },
            ]
        }
    )


def _put(store, key, version, body=b"state", written_at=None):
    meta = wire.build_meta(body, "blob", version, "test")
    if written_at is not None:
        meta.written_at = written_at
    store.put(key, body, meta)


def _env(api):
    return dict(
        line.split("=", 1) for line in api.objs["ufm-upgrade"]["data"]["upgrade.env"].splitlines()
    )


def _preflight(store, api, classifier, target="7.1.0"):
    api.source_gv()
    return preflight(
        classifier=classifier,
        target_version=target,
        handoff_configmap="ufm-upgrade",
        source_gv_configmap="ufm-gv-cfg",
        source_gv_key="gv.cfg",
        store=store,
        configmaps=api,
        operation_id=OPERATION_ID,
    )


def _mount_handoff(tmp_path, api):
    path = tmp_path / "handoff"
    path.mkdir()
    for name, value in api.objs["ufm-upgrade"]["data"].items():
        (path / name).write_text(value, encoding="utf-8")
    return str(path)


class TestPreflight:
    def test_handoff_cannot_overwrite_source_gv_configmap(self, backend, classifier):
        store, api = backend
        with pytest.raises(UpgradeError, match="must be different"):
            preflight(
                classifier=classifier,
                target_version="7.1.0",
                handoff_configmap="same-configmap",
                source_gv_configmap="same-configmap",
                source_gv_key="gv.cfg",
                store=store,
                configmaps=api,
            )

    @pytest.mark.parametrize("report", ["ufm-upgrade", "ufm-gv-cfg"])
    def test_report_cannot_overwrite_the_handoff_or_the_source(self, backend, classifier, report):
        store, api = backend
        api.source_gv()
        with pytest.raises(UpgradeError, match="migration report ConfigMap"):
            preflight(
                classifier=classifier,
                target_version="7.1.0",
                handoff_configmap="ufm-upgrade",
                source_gv_configmap="ufm-gv-cfg",
                source_gv_key="gv.cfg",
                store=store,
                configmaps=api,
                report_configmap=report,
            )
        assert "ufm-upgrade" not in api.objs

    def test_fresh_state_produces_no_upgrade_transaction(self, backend, classifier):
        store, api = backend
        transaction = _preflight(store, api, classifier)
        assert transaction is None
        assert _env(api) == {
            "STATE_MIRROR_UPGRADE_MODE": "fresh",
            "STATE_MIRROR_TARGET_VERSION": "7.1.0",
            "STATE_MIRROR_OPERATION_ID": OPERATION_ID,
        }
        assert store.get(MANIFEST_KEY) is None

    def test_fresh_preflight_retry_reuses_operation(self, backend, classifier):
        store, api = backend
        api.source_gv()
        kwargs = {
            "classifier": classifier,
            "target_version": "7.1.0",
            "handoff_configmap": "ufm-upgrade",
            "source_gv_configmap": "ufm-gv-cfg",
            "source_gv_key": "gv.cfg",
            "store": store,
            "configmaps": api,
        }
        assert preflight(**kwargs) is None
        first_operation = _env(api)["STATE_MIRROR_OPERATION_ID"]
        assert preflight(**kwargs) is None
        assert _env(api)["STATE_MIRROR_OPERATION_ID"] == first_operation

    def test_fresh_preflight_rejects_conflicting_target(self, backend, classifier):
        store, api = backend
        assert _preflight(store, api, classifier, target="7.1.0") is None
        with pytest.raises(UpgradeError, match="existing handoff conflicts"):
            _preflight(store, api, classifier, target="7.2.0")
        assert _env(api)["STATE_MIRROR_TARGET_VERSION"] == "7.1.0"

    @pytest.mark.parametrize(
        "data",
        [
            pytest.param({}, id="missing-upgrade-env"),
            pytest.param(
                {
                    "upgrade.env": (
                        "STATE_MIRROR_UPGRADE_MODE=unknown\n"
                        "STATE_MIRROR_TARGET_VERSION=7.1.0\n"
                        f"STATE_MIRROR_OPERATION_ID={OPERATION_ID}\n"
                    )
                },
                id="unsupported-mode",
            ),
            pytest.param(
                {
                    "upgrade.env": (
                        "STATE_MIRROR_UPGRADE_MODE=upgrade\n"
                        "STATE_MIRROR_SOURCE_VERSION=7.0.0\n"
                        "STATE_MIRROR_TARGET_VERSION=7.1.0\n"
                        f"STATE_MIRROR_OPERATION_ID={OPERATION_ID}\n"
                    )
                },
                id="incomplete-upgrade-payload",
            ),
            pytest.param(
                {
                    "upgrade.env": (
                        "STATE_MIRROR_UPGRADE_MODE=committed\n"
                        "STATE_MIRROR_TARGET_VERSION=7.1.0\n"
                        f"STATE_MIRROR_OPERATION_ID={OPERATION_ID}\n"
                    ),
                    "unexpected.txt": "must fail closed\n",
                },
                id="unexpected-committed-payload",
            ),
        ],
    )
    def test_labeled_malformed_handoff_fails_closed(self, backend, classifier, data):
        store, api = backend
        api.write_cm(
            "ufm-upgrade",
            labels={HANDOFF_LABEL: HANDOFF_LABEL_VALUE},
            annotations={},
            data=data,
            binary_data={},
        )

        with pytest.raises(UpgradeError, match="handoff ConfigMap|handoff .*payload"):
            _preflight(store, api, classifier)
        assert api.objs["ufm-upgrade"]["data"] == data

    def test_concurrent_fresh_preflight_does_not_overwrite_winner(self, backend, classifier):
        store, api = backend

        def competing_handoff(cm_api):
            cm_api.write_cm(
                "ufm-upgrade",
                labels={HANDOFF_LABEL: HANDOFF_LABEL_VALUE},
                annotations={},
                data={
                    "upgrade.env": (
                        "STATE_MIRROR_UPGRADE_MODE=fresh\n"
                        "STATE_MIRROR_TARGET_VERSION=7.1.0\n"
                        f"STATE_MIRROR_OPERATION_ID={'f' * 32}\n"
                    )
                },
                binary_data={},
            )

        api.before_cas = competing_handoff
        with pytest.raises(UpgradeError, match="operation ID conflicts"):
            preflight(
                classifier=classifier,
                target_version="7.1.0",
                handoff_configmap="ufm-upgrade",
                source_gv_configmap="ufm-gv-cfg",
                source_gv_key="gv.cfg",
                store=store,
                configmaps=api,
            )
        assert _env(api)["STATE_MIRROR_OPERATION_ID"] == "f" * 32

    def test_resolves_one_legacy_source_version(self, backend, classifier):
        store, api = backend
        _put(store, "ufm:state:a", "7.0.0")
        _put(store, "ufm:plugins:nested/tool.json", "7.0.0")
        transaction = _preflight(store, api, classifier)
        assert transaction.source_version == "7.0.0"
        assert transaction.target_version == "7.1.0"
        assert _env(api)["STATE_MIRROR_UPGRADE_MODE"] == "upgrade"

    @pytest.mark.parametrize("field", ["source-gv.cfg", "preserve-paths.txt"])
    def test_upgrade_retry_rejects_changed_payload(self, backend, classifier, field):
        store, api = backend
        _put(store, "ufm:state:a", "7.0.0")
        _preflight(store, api, classifier)
        if field == "source-gv.cfg":
            api.objs["ufm-gv-cfg"]["data"]["gv.cfg"] = "different-old-gv\n"
        else:
            api.objs["ufm-upgrade"]["data"][field] = "different/path\n"
        with pytest.raises(UpgradeError, match="handoff payload conflicts"):
            preflight(
                classifier=classifier,
                target_version="7.1.0",
                handoff_configmap="ufm-upgrade",
                source_gv_configmap="ufm-gv-cfg",
                source_gv_key="gv.cfg",
                store=store,
                configmaps=api,
                operation_id=OPERATION_ID,
            )

    def test_divergent_metadata_migrates_from_newest_write(self, backend, classifier):
        store, api = backend
        _put(
            store,
            "ufm:plugins:tool.json",
            "6.9.0",
            written_at="2026-01-02T03:04:05Z",
        )
        _put(store, "ufm:state:a", "7.0.0", written_at="2026-02-03T04:05:06Z")

        transaction = _preflight(store, api, classifier)

        assert transaction.source_version == "7.0.0"
        assert _env(api)["STATE_MIRROR_UPGRADE_MODE"] == "upgrade"

    def test_divergent_metadata_breaks_stamp_ties_by_version(self, backend, classifier):
        store, api = backend
        stamp = "2026-02-03T04:05:06Z"
        _put(store, "ufm:state:a", "6.9.0", written_at=stamp)
        _put(store, "ufm:plugins:tool.json", "7.0.0", written_at=stamp)

        assert _preflight(store, api, classifier).source_version == "7.0.0"

    def test_invalid_legacy_write_timestamp_fails_closed(self, backend, classifier):
        store, api = backend
        _put(store, "ufm:state:a", "7.0.0", written_at="not-a-timestamp")

        with pytest.raises(UpgradeError, match="invalid persisted object .* timestamp"):
            _preflight(store, api, classifier)
        assert "ufm-upgrade" not in api.objs

    def test_corrupt_metadata_or_body_fails_closed(self, backend, classifier):
        store, api = backend
        _put(store, "ufm:state:a", "7.0.0")
        if isinstance(store, RedisStore):
            store._client.store["ufm:state:a"] = b"corrupt"
        else:
            name = next(
                name
                for name, cm in api.objs.items()
                if cm.get("annotations", {}).get("state-mirror.nvidia.com/key") == "ufm:state:a"
            )
            api.objs[name]["binary_data"]["body"] = "Y29ycnVwdA=="
        with pytest.raises(wire.WireError, match="content hash mismatch"):
            _preflight(store, api, classifier)

    @pytest.mark.parametrize("deployment", [None, "fabric-a"])
    def test_partial_manifest_fails_closed(self, backend, classifier, deployment):
        key = MANIFEST_KEY
        if deployment:
            key = "ufm:fabric-a:owner:ufm:state-mirror:upgrade-manifest"
            classifier = _sharing(deployment)
        store, api = backend
        body = b"{}"
        if isinstance(store, RedisStore):
            store._client.store[key] = body
        else:
            _put(store, key, "7.0.0", body)
            name = next(
                name
                for name, cm in api.objs.items()
                if cm.get("annotations", {}).get("state-mirror.nvidia.com/key") == key
            )
            api.objs[name]["data"].clear()
        with pytest.raises(UpgradeError, match="missing body or metadata"):
            _preflight(store, api, classifier)

    def test_downgrade_fails_closed(self, backend, classifier):
        store, api = backend
        _put(store, "ufm:state:a", "7.2.0")
        with pytest.raises(UpgradeError, match="downgrade refused"):
            _preflight(store, api, classifier, target="7.1.0")

    def test_newest_write_still_refuses_downgrade(self, backend, classifier):
        store, api = backend
        _put(
            store,
            "ufm:plugins:tool.json",
            "7.0.0",
            written_at="2026-01-02T03:04:05Z",
        )
        _put(store, "ufm:state:a", "9.9.0", written_at="2026-02-03T04:05:06Z")

        with pytest.raises(UpgradeError, match="downgrade refused"):
            _preflight(store, api, classifier)
        assert "ufm-upgrade" not in api.objs

    def test_reads_source_gv_from_chart_binary_data(self, backend, classifier):
        store, api = backend
        _put(store, "ufm:state:a", "7.0.0")
        api.source_gv(binary=True)

        transaction = preflight(
            classifier=classifier,
            target_version="7.1.0",
            handoff_configmap="ufm-upgrade",
            source_gv_configmap="ufm-gv-cfg",
            source_gv_key="gv.cfg",
            store=store,
            configmaps=api,
            operation_id=OPERATION_ID,
        )

        assert transaction.source_version == "7.0.0"
        assert api.objs["ufm-upgrade"]["data"]["source-gv.cfg"] == "old-gv\n"

    @pytest.mark.parametrize(
        "encoded",
        [
            pytest.param("not-base64!", id="invalid-base64"),
            pytest.param(base64.b64encode(b"\xff").decode("ascii"), id="invalid-utf8"),
        ],
    )
    def test_invalid_binary_source_gv_fails_closed(self, backend, classifier, encoded):
        store, api = backend
        _put(store, "ufm:state:a", "7.0.0")
        api.source_gv(binary=True)
        api.objs["ufm-gv-cfg"]["binary_data"]["gv.cfg"] = encoded

        with pytest.raises(UpgradeError, match="not decodable UTF-8 text"):
            preflight(
                classifier=classifier,
                target_version="7.1.0",
                handoff_configmap="ufm-upgrade",
                source_gv_configmap="ufm-gv-cfg",
                source_gv_key="gv.cfg",
                store=store,
                configmaps=api,
                operation_id=OPERATION_ID,
            )
        assert "ufm-upgrade" not in api.objs

    def test_reads_exact_gv_key_and_generates_preserve_paths(self, backend, classifier):
        store, api = backend
        _put(store, "ufm:state:a", "7.0.0")
        api.source_gv("exact-old-helm-gv\n")
        preflight(
            classifier=classifier,
            target_version="7.1.0",
            handoff_configmap="ufm-upgrade",
            source_gv_configmap="ufm-gv-cfg",
            source_gv_key="gv.cfg",
            store=store,
            configmaps=api,
            operation_id=OPERATION_ID,
        )
        data = api.objs["ufm-upgrade"]["data"]
        assert data["source-gv.cfg"] == "exact-old-helm-gv\n"
        assert data["preserve-paths.txt"] == "conf/a.json\nconf/plugins\n"
        assert api.objs["ufm-upgrade"]["labels"] == {HANDOFF_LABEL: HANDOFF_LABEL_VALUE}

    def test_classifier_cannot_own_helm_gv(self, backend):
        store, api = backend
        classifier = Classifier.from_dict(
            {
                "entries": [
                    {
                        "path": "/opt/ufm/files/conf/gv.cfg",
                        "handler": "blob",
                        "redis_key": "ufm:gv",
                    }
                ]
            }
        )
        with pytest.raises(UpgradeError, match="ownership conflict"):
            _preflight(store, api, classifier)

    def test_classifier_cannot_overlap_upgrade_manifest(self, backend):
        store, api = backend
        classifier = Classifier.from_dict(
            {
                "entries": [
                    {
                        "path": "/opt/ufm/files/conf/plugins",
                        "handler": "directory",
                        "redis_key_prefix": "state-mirror:",
                        "recursive": True,
                    }
                ]
            }
        )
        with pytest.raises(UpgradeError, match="durable upgrade manifest"):
            _preflight(store, api, classifier)

    def test_semantically_equal_but_distinct_versions_conflict(self, backend, classifier):
        store, api = backend
        _put(store, "ufm:state:a", "7.1")
        with pytest.raises(UpgradeError, match="target/source version conflict"):
            _preflight(store, api, classifier, target="7.1.0")
        assert store.get(MANIFEST_KEY) is None


def test_version_comparison_is_symmetric_for_punctuation_equivalent_suffixes():
    assert compare_versions("7.1.0-rc.1", "7.1.0-rc1") == -1
    assert compare_versions("7.1.0-rc1", "7.1.0-rc.1") == 1


class TestCommit:
    def test_environment_target_versions_must_agree(self, monkeypatch):
        monkeypatch.setenv("STATE_MIRROR_TARGET_VERSION", "7.1.0")
        monkeypatch.setenv("UFM_VERSION", "7.2.0")
        with pytest.raises(UpgradeError, match="target version conflict"):
            _commit_target_from_env()

    def test_fresh_handoff_commits_without_running_an_upgrade(self, backend, classifier, tmp_path):
        store, api = backend
        assert _preflight(store, api, classifier) is None

        manifest = commit(
            handoff_dir=_mount_handoff(tmp_path, api),
            target_version="7.1.0",
            store=store,
            configmaps=api,
        )

        assert manifest.source_version == manifest.target_version == "7.1.0"
        assert _env(api)["STATE_MIRROR_UPGRADE_MODE"] == "committed"

    def test_commit_is_idempotent_on_both_backends(self, backend, classifier, tmp_path):
        store, api = backend
        _put(store, "ufm:state:a", "7.0.0")
        _preflight(store, api, classifier)
        handoff_dir = _mount_handoff(tmp_path, api)

        first = commit(
            handoff_dir=handoff_dir,
            target_version="7.1.0",
            store=store,
            configmaps=api,
        )
        second = commit(
            handoff_dir=handoff_dir,
            target_version="7.1.0",
            store=store,
            configmaps=api,
        )

        assert second == first
        assert load_manifest(store) == first
        assert _env(api) == {
            "STATE_MIRROR_UPGRADE_MODE": "committed",
            "STATE_MIRROR_TARGET_VERSION": "7.1.0",
            "STATE_MIRROR_OPERATION_ID": OPERATION_ID,
        }

        # A restarted pod mounts the now-committed ConfigMap, which deliberately
        # no longer contains STATE_MIRROR_SOURCE_VERSION. Commit remains a no-op.
        committed_mount = tmp_path / "committed"
        committed_mount.mkdir()
        (committed_mount / "upgrade.env").write_text(
            api.objs["ufm-upgrade"]["data"]["upgrade.env"], encoding="utf-8"
        )
        assert (
            commit(
                handoff_dir=str(committed_mount),
                target_version="7.1.0",
                store=store,
                configmaps=api,
            )
            == first
        )

    def test_committed_transaction_prevents_replay_after_restart(
        self, backend, classifier, tmp_path
    ):
        store, api = backend
        _put(store, "ufm:state:a", "7.0.0")
        _preflight(store, api, classifier)
        commit(
            handoff_dir=_mount_handoff(tmp_path, api),
            target_version="7.1.0",
            store=store,
            configmaps=api,
        )

        transaction = _preflight(store, api, classifier, target="7.1.0")
        assert transaction is None
        assert _env(api)["STATE_MIRROR_UPGRADE_MODE"] == "committed"
        assert _env(api)["STATE_MIRROR_OPERATION_ID"] == OPERATION_ID

    def test_rejects_conflicting_transaction(self, backend, classifier, tmp_path):
        store, api = backend
        _put(store, "ufm:state:a", "7.0.0")
        _preflight(store, api, classifier)
        handoff_dir = _mount_handoff(tmp_path, api)
        commit(
            handoff_dir=handoff_dir,
            target_version="7.1.0",
            store=store,
            configmaps=api,
        )
        mounted = tmp_path / "handoff" / "upgrade.env"
        mounted.write_text(
            mounted.read_text(encoding="utf-8").replace(OPERATION_ID, "f" * 32),
            encoding="utf-8",
        )
        with pytest.raises(UpgradeError, match="conflicts"):
            commit(
                handoff_dir=handoff_dir,
                target_version="7.1.0",
                store=store,
                configmaps=api,
            )

    def test_live_handoff_conflict_does_not_write_manifest(self, backend, classifier, tmp_path):
        store, api = backend
        _put(store, "ufm:state:a", "7.0.0")
        _preflight(store, api, classifier)
        handoff_dir = _mount_handoff(tmp_path, api)
        api.objs["ufm-upgrade"]["data"]["upgrade.env"] = api.objs["ufm-upgrade"]["data"][
            "upgrade.env"
        ].replace("7.1.0", "7.2.0")

        with pytest.raises(UpgradeError, match="live handoff ConfigMap conflicts"):
            commit(
                handoff_dir=handoff_dir,
                target_version="7.1.0",
                store=store,
                configmaps=api,
            )
        assert store.get(MANIFEST_KEY) is None

    @pytest.mark.parametrize("field", ["source-gv.cfg", "preserve-paths.txt"])
    def test_live_payload_change_does_not_write_manifest(
        self, backend, classifier, tmp_path, field
    ):
        store, api = backend
        _put(store, "ufm:state:a", "7.0.0")
        _preflight(store, api, classifier)
        handoff_dir = _mount_handoff(tmp_path, api)
        api.objs["ufm-upgrade"]["data"][field] += "changed\n"

        with pytest.raises(UpgradeError, match="payload conflicts"):
            commit(
                handoff_dir=handoff_dir,
                target_version="7.1.0",
                store=store,
                configmaps=api,
            )
        assert store.get(MANIFEST_KEY) is None

    def test_committed_handoff_without_manifest_fails_preflight(
        self, backend, classifier, tmp_path, monkeypatch
    ):
        store, api = backend
        _preflight(store, api, classifier)
        env = api.objs["ufm-upgrade"]["data"]["upgrade.env"]
        api.objs["ufm-upgrade"]["data"] = {
            "upgrade.env": env.replace("MODE=fresh", "MODE=committed")
        }
        monkeypatch.setenv("POD_NAMESPACE", "demo")
        monkeypatch.delenv("STATE_MIRROR_NAMESPACE", raising=False)
        with pytest.raises(UpgradeError, match="kubectl -n demo get configmap ufm-upgrade"):
            _preflight(store, api, classifier)
        with pytest.raises(UpgradeError, match="kubectl -n demo get configmap"):
            commit(
                handoff_dir=_mount_handoff(tmp_path, api),
                target_version="7.1.0",
                store=store,
                configmaps=api,
            )

    def test_committed_handoff_operation_must_match_manifest(self, backend, classifier, tmp_path):
        store, api = backend
        _put(store, "ufm:state:a", "7.0.0")
        _preflight(store, api, classifier)
        commit(
            handoff_dir=_mount_handoff(tmp_path, api),
            target_version="7.1.0",
            store=store,
            configmaps=api,
        )
        api.objs["ufm-upgrade"]["data"]["upgrade.env"] = api.objs["ufm-upgrade"]["data"][
            "upgrade.env"
        ].replace(OPERATION_ID, "f" * 32)
        with pytest.raises(UpgradeError, match="conflicts with durable upgrade manifest"):
            _preflight(store, api, classifier, target="7.1.0")

    def test_concurrent_manifest_change_is_not_overwritten(self, backend, classifier, tmp_path):
        store, api = backend
        _put(store, "ufm:state:a", "7.0.0")
        _preflight(store, api, classifier)
        handoff_dir = _mount_handoff(tmp_path, api)
        competing = UpgradeManifest(
            source_version="7.0.0",
            target_version="7.0.1",
            operation_id="f" * 32,
            committed_at="2026-09-22T00:00:00Z",
        )
        body = competing.to_bytes()
        meta = wire.build_meta(body, "upgrade_manifest", "7.0.1", "test")
        if isinstance(store, RedisStore):
            store._client.before_eval = lambda client: wire.write_pair(
                client, MANIFEST_KEY, body, meta
            )
        else:
            api.before_cas = lambda cm_api: ConfigMapStore(cm_api).put(MANIFEST_KEY, body, meta)

        with pytest.raises(UpgradeError, match="changed during commit"):
            commit(
                handoff_dir=handoff_dir,
                target_version="7.1.0",
                store=store,
                configmaps=api,
            )
        assert load_manifest(store) == competing
        assert _env(api)["STATE_MIRROR_UPGRADE_MODE"] == "upgrade"

    def test_handoff_change_after_validation_is_not_overwritten(
        self, fake_redis, classifier, tmp_path
    ):
        store = RedisStore(fake_redis)
        api = FakeConfigMaps()
        _put(store, "ufm:state:a", "7.0.0")
        _preflight(store, api, classifier)
        handoff_dir = _mount_handoff(tmp_path, api)

        def competing_handoff(cm_api):
            current = cm_api.objs["ufm-upgrade"]
            cm_api.write_cm(
                "ufm-upgrade",
                labels=current["labels"],
                annotations={},
                data={
                    "upgrade.env": current["data"]["upgrade.env"].replace(OPERATION_ID, "f" * 32)
                },
                binary_data={},
            )

        api.before_cas = competing_handoff
        with pytest.raises(UpgradeError, match="handoff ConfigMap changed during commit"):
            commit(
                handoff_dir=handoff_dir,
                target_version="7.1.0",
                store=store,
                configmaps=api,
            )
        assert load_manifest(store).operation_id == OPERATION_ID
        assert _env(api)["STATE_MIRROR_OPERATION_ID"] == "f" * 32


def test_redis_manifest_cas_detects_metadata_only_change(fake_redis):
    store = RedisStore(fake_redis)
    old_body = b"old"
    old_meta = wire.build_meta(old_body, "upgrade_manifest", "7.0.0", "test")
    store.put(MANIFEST_KEY, old_body, old_meta)
    fake_redis.before_eval = lambda client: client.store.__setitem__(
        wire.meta_key(MANIFEST_KEY), b"changed-meta"
    )
    new_body = b"new"
    new_meta = wire.build_meta(new_body, "upgrade_manifest", "7.1.0", "test")

    assert not store.put_if_unchanged(MANIFEST_KEY, (old_body, old_meta), new_body, new_meta)
    assert fake_redis.store[MANIFEST_KEY] == old_body
    assert fake_redis.store[wire.meta_key(MANIFEST_KEY)] == b"changed-meta"


class TestNamedHandoff:
    def test_named_preflight_and_commit_do_not_list_configmaps(
        self, classifier, fake_redis, tmp_path, monkeypatch
    ):
        store = RedisStore(fake_redis)
        api = FakeConfigMaps()
        api.source_gv()
        monkeypatch.setenv("STATE_MIRROR_HANDOFF_CONFIGMAP", "ufm-upgrade")

        def forbidden_list(*args, **kwargs):
            raise AssertionError("named Redis handoff must not require ConfigMap list access")

        api.list_cms = forbidden_list
        _preflight(store, api, classifier)
        first = commit(
            handoff_dir=_mount_handoff(tmp_path, api),
            target_version="7.1.0",
            store=store,
            configmaps=api,
        )
        assert first.target_version == "7.1.0"
        _preflight(store, api, classifier)  # retry remains valid with durable manifest

    def test_named_preflight_refuses_unlabelled_object(self, classifier, fake_redis, monkeypatch):
        api = FakeConfigMaps()
        api.source_gv()
        api.write_cm("ufm-upgrade", labels={}, annotations={}, data={}, binary_data={})
        monkeypatch.setenv("STATE_MIRROR_HANDOFF_CONFIGMAP", "ufm-upgrade")
        with pytest.raises(UpgradeError, match="not a StateMirror upgrade handoff"):
            _preflight(RedisStore(fake_redis), api, classifier)


def _sharing(deployment, root="/opt/ufm/files/conf", *, legacy_key=None):
    member = {"path": "a.conf", "handler": "blob"}
    if legacy_key:
        member["legacyKey"] = legacy_key
    return Classifier.from_dict(
        {
            "schemaVersion": 2,
            "deploymentId": deployment,
            "owner": "ufm",
            "exports": [
                {
                    "name": "conf",
                    "root": str(root),
                    "sharedRoot": "/opt/ufm/files/conf",
                    "members": [member],
                }
            ],
        }
    )


def _prepare(store, api, deployment, target):
    api.source_gv()
    return preflight(
        classifier=_sharing(deployment),
        target_version=target,
        handoff_configmap=deployment,
        source_gv_configmap="ufm-gv-cfg",
        source_gv_key="gv.cfg",
        store=store,
        configmaps=api,
    )


def _finish(store, api, deployment, path, target):
    path.mkdir()
    for name, value in api.objs[deployment]["data"].items():
        (path / name).write_text(value)
    return commit(handoff_dir=str(path), target_version=target, store=store, configmaps=api)


def test_independent_deployments_on_one_backend(backend, tmp_path):
    store, api = backend
    for name in ("fabric-a", "fabric-b"):
        _put(store, _sharing(name).entries[0].redis_key, "7.0", b"customized")
    for name in ("fabric-a", "fabric-b"):
        txn = _prepare(store, api, name, "7.1")
        assert txn.source_version == "7.0"
        _finish(store, api, name, tmp_path / name, "7.1")
    assert store.get(MANIFEST_KEY) is None
    assert _prepare(store, api, "fabric-b", "7.2").source_version == "7.1"
    _finish(store, api, "fabric-b", tmp_path / "next", "7.2")
    a = _finish(store, api, "fabric-a", tmp_path / "restart", "7.1")
    assert _prepare(store, api, "fabric-a", "7.1") is None
    assert load_manifest(store, "fabric-a") == a
    assert load_manifest(store, "fabric-b").target_version == "7.2"
    assert store.get(_sharing("fabric-a").entries[0].redis_key)[0] == b"customized"
    with pytest.raises(UpgradeError, match="downgrade"):
        _prepare(store, api, "fabric-b", "7.1")


def test_concurrent_fresh_and_same_version_handoffs(backend, tmp_path):
    store, api = backend
    _put(store, _sharing("a").entries[0].redis_key, "7.0")
    _prepare(store, api, "b", "7.0")
    _prepare(store, api, "a", "7.0")
    for name in ("a", "b"):
        assert api.objs[name]["labels"][DEPLOYMENT_LABEL] == name
        assert "STATE_MIRROR_DEPLOYMENT_ID" not in api.objs[name]["data"]["upgrade.env"]
        _finish(store, api, name, tmp_path / name, "7.0")
        assert load_manifest(store, name).target_version == "7.0"
        assert api.objs[name]["labels"][DEPLOYMENT_LABEL] == name


@pytest.mark.parametrize("target", ["7.1.0", "7.2.0"])
def test_borrowed_legacy_handoff_cannot_seed_or_skip_migration(
    backend, classifier, tmp_path, monkeypatch, target
):
    store, api = backend
    _preflight(store, api, classifier)
    old = _finish(store, api, "ufm-upgrade", tmp_path / "legacy", "7.1.0")
    # Older same-version preflight could copy both fields from the global
    # record into a different release's own, otherwise valid handoff.
    api.objs["b"] = copy.deepcopy(api.objs["ufm-upgrade"])
    api.objs["b"]["name"] = "b"
    api.delete_cm("ufm-upgrade")
    original = api.read_cm("b")
    key = _sharing("b").entries[0].redis_key
    _put(store, key, "7.0.0", b"customized")
    for confirmation in ("", f"a:7.1.0:{OPERATION_ID}", f"b:7.0.0:{OPERATION_ID}", "b:7.1.0:old"):
        monkeypatch.setenv("STATE_MIRROR_CONFIRM_LEGACY_UPGRADE", confirmation)
        with pytest.raises(UpgradeError, match="confirmLegacyUpgrade"):
            _prepare(store, api, "b", target)
        assert api.read_cm("b") == original
        assert load_manifest(store, "b") is None
        assert load_manifest(store) == old
        assert store.get(key)[0] == b"customized"


def test_legacy_key_alone_cannot_confirm_a_deployment(backend, classifier, tmp_path):
    store, api = backend
    _preflight(store, api, classifier)
    _finish(store, api, "ufm-upgrade", tmp_path / "legacy", "7.1.0")
    current = _sharing("a", legacy_key="ufm:state:a")
    _put(store, "ufm:state:a", "7.1.0")
    with pytest.raises(UpgradeError, match="confirmLegacyUpgrade"):
        _preflight(store, api, current, "7.2")
    assert load_manifest(store, "a") is None


def test_matching_deployment_file_allows_automatic_migration(backend, classifier, tmp_path):
    store, api = backend
    _preflight(store, api, classifier)
    _finish(store, api, "ufm-upgrade", tmp_path / "legacy", "7.1.0")
    current = _sharing("a")
    _put(store, current.entries[0].redis_key, "7.1.0")
    assert _preflight(store, api, current, "7.2").source_version == "7.1.0"


def test_malformed_handoff_only_blocks_its_own_deployment(backend, tmp_path, monkeypatch):
    store, api = backend
    _prepare(store, api, "a", "7.0")
    api.objs["a"]["data"]["upgrade.env"] = "broken"
    with pytest.raises(UpgradeError, match="upgrade.env"):
        _prepare(store, api, "a", "7.0")
    with pytest.raises(UpgradeError, match="upgrade.env"):
        _preflight(store, api, _sharing("a"))
    _put(store, _sharing("b").entries[0].redis_key, "7.0")
    assert _prepare(store, api, "b", "7.1").source_version == "7.0"
    monkeypatch.setenv("STATE_MIRROR_DEPLOYMENT_ID", "b")
    _finish(store, api, "b", tmp_path / "commit", "7.1")
    assert load_manifest(store, "b").target_version == "7.1"
    assert api.objs["a"]["data"]["upgrade.env"] == "broken"


def test_upgrade_sharing_on_off_and_back(backend, classifier, tmp_path, monkeypatch):
    store, api = backend
    _preflight(store, api, classifier)
    old = _finish(store, api, "ufm-upgrade", tmp_path / "legacy", "7.1.0")
    with pytest.raises(UpgradeError, match="confirmLegacyUpgrade"):
        _preflight(store, api, _sharing("a"))
    monkeypatch.setenv("STATE_MIRROR_CONFIRM_LEGACY_UPGRADE", f"a:7.1.0:{old.operation_id}")
    for i, current in enumerate((_sharing("a"), classifier, _sharing("a"))):
        assert _preflight(store, api, current) is None
        monkeypatch.delenv("STATE_MIRROR_CONFIRM_LEGACY_UPGRADE", raising=False)
        _finish(store, api, "ufm-upgrade", tmp_path / str(i), "7.1.0")
        assert api.objs["ufm-upgrade"]["labels"].get(DEPLOYMENT_LABEL) == current.deployment_id
        assert load_manifest(store) == old
    assert load_manifest(store, "a").target_version == "7.1.0"


def test_migration_uses_verified_legacy_version_and_keeps_old_key(
    backend, classifier, tmp_path, monkeypatch
):
    store, api = backend
    current = _sharing("a")
    _put(store, current.entries[0].redis_key, "7.0")
    _preflight(store, api, classifier)
    old = _finish(store, api, "ufm-upgrade", tmp_path / "legacy", "7.1.0")
    monkeypatch.setenv("STATE_MIRROR_CONFIRM_LEGACY_UPGRADE", f"a:7.1.0:{old.operation_id}")
    assert _preflight(store, api, current, "7.2").source_version == "7.1.0"
    monkeypatch.delenv("STATE_MIRROR_CONFIRM_LEGACY_UPGRADE")
    assert _preflight(store, api, current, "7.2").source_version == "7.1.0"
    _finish(store, api, "ufm-upgrade", tmp_path / "new", "7.2")
    assert load_manifest(store) == old
    assert load_manifest(store, "a").target_version == "7.2"


def test_change_after_identity_reset(backend, tmp_path):
    store, api = backend
    claimant = "ns/release/ufm"
    first = _sharing("a")
    _preflight(store, api, first)
    _finish(store, api, "ufm-upgrade", tmp_path / "first", "7.1.0")
    identity.write(store, claimant, first.identity, ufm_version="7.1.0", written_by="test")
    args = dict(
        classifier=_sharing("b"),
        target_version="7.1.0",
        handoff_configmap="ufm-upgrade",
        source_gv_configmap="ufm-gv-cfg",
        source_gv_key="gv.cfg",
        store=store,
        configmaps=api,
        claimant=claimant,
    )
    with pytest.raises(identity.IdentityMismatch):
        preflight(**args)
    assert identity.reset(store, claimant)
    preflight(**args)
    _finish(store, api, "ufm-upgrade", tmp_path / "second", "7.1.0")
    assert load_manifest(store, "a") != load_manifest(store, "b")


def test_lost_handoff_cannot_hide_legacy_downgrade(backend, classifier, tmp_path):
    store, api = backend
    current = _sharing("a")
    _put(store, current.entries[0].redis_key, "7.0")
    _preflight(store, api, classifier)
    _finish(store, api, "ufm-upgrade", tmp_path / "old", "7.1.0")
    api.delete_cm("ufm-upgrade")
    with pytest.raises(UpgradeError, match="handoff"):
        _preflight(store, api, current, "7.0.5")
    assert "ufm-upgrade" not in api.objs
    assert load_manifest(store, "a") is None


def test_pending_upgrade_blocks_scope_change(backend, classifier):
    store, api = backend
    _preflight(store, api, classifier)
    with pytest.raises(UpgradeError, match="pending upgrade"):
        _preflight(store, api, _sharing("a"))


def test_old_reader_accepts_every_handoff(backend, classifier, tmp_path):
    store, api = backend
    _preflight(store, api, classifier)
    _finish(store, api, "ufm-upgrade", tmp_path / "legacy", "7.1.0")
    _prepare(store, api, "a", "7.2")
    _finish(store, api, "a", tmp_path / "new", "7.2")
    for name in ("a", "ufm-upgrade"):
        assert {
            line.split("=")[0] for line in api.objs[name]["data"]["upgrade.env"].splitlines()
        } == {
            "STATE_MIRROR_UPGRADE_MODE",
            "STATE_MIRROR_OPERATION_ID",
            "STATE_MIRROR_TARGET_VERSION",
        }
    _finish(store, api, "ufm-upgrade", tmp_path / "restart", "7.1.0")


@pytest.mark.parametrize("changed", [None, "b"])
def test_commit_checks_expected_deployment(backend, tmp_path, monkeypatch, changed):
    store, api = backend
    _preflight(store, api, _sharing("a"))
    monkeypatch.setenv("STATE_MIRROR_DEPLOYMENT_ID", "a")
    labels = api.objs["ufm-upgrade"]["labels"]
    if changed:
        labels[DEPLOYMENT_LABEL] = changed
    else:
        del labels[DEPLOYMENT_LABEL]
    with pytest.raises(UpgradeError, match="deployment"):
        _finish(store, api, "ufm-upgrade", tmp_path / "changed", "7.1.0")
    assert load_manifest(store, changed) is None


def test_scoped_preflight_does_not_read_unrelated_legacy_manifest(backend, tmp_path):
    store, api = backend
    _put(store, MANIFEST_KEY, "8.0", b"not a manifest")
    _prepare(store, api, "b", "7.0")
    _finish(store, api, "b", tmp_path / "b", "7.0")
    assert store.get(MANIFEST_KEY)[0] == b"not a manifest"
    assert load_manifest(store, "b").target_version == "7.0"


@pytest.mark.parametrize("invalid", ["", "a:b", "bad/name", "UPPERCASE", "x" * 49])
def test_commit_rejects_invalid_deployment_label(backend, tmp_path, invalid):
    store, api = backend
    _preflight(store, api, _sharing("a"))
    api.objs["ufm-upgrade"]["labels"][DEPLOYMENT_LABEL] = invalid
    with pytest.raises(UpgradeError, match="invalid handoff deployment"):
        commit(
            handoff_dir=_mount_handoff(tmp_path, api),
            target_version="7.1.0",
            store=store,
            configmaps=api,
        )
    assert store.get(MANIFEST_KEY) is None
    assert load_manifest(store, "a") is None


def test_migration_refuses_newer_file(backend, classifier, tmp_path, monkeypatch):
    store, api = backend
    _preflight(store, api, classifier)
    _finish(store, api, "ufm-upgrade", tmp_path / "old", "7.1.0")
    current = _sharing("a")
    _put(store, current.entries[0].redis_key, "7.2")
    monkeypatch.setenv("STATE_MIRROR_CONFIRM_LEGACY_UPGRADE", f"a:7.1.0:{OPERATION_ID}")
    with pytest.raises(UpgradeError, match="newer than the committed"):
        _preflight(store, api, current, "7.3")
    assert load_manifest(store, "a") is None


def test_scope_change_cannot_downgrade(backend, classifier, tmp_path):
    store, api = backend
    _preflight(store, api, _sharing("a"))
    _finish(store, api, "ufm-upgrade", tmp_path / "old", "7.1.0")
    with pytest.raises(UpgradeError, match="downgrade"):
        _preflight(store, api, classifier, "7.0")
    assert load_manifest(store) is None


def test_clean_install_first_upgrade_with_unrelated_global_manifest(backend, classifier, tmp_path):
    store, api = backend
    _preflight(store, api, classifier, "9.0")
    old = _finish(store, api, "ufm-upgrade", tmp_path / "legacy", "9.0")
    current = _sharing("a", tmp_path)
    assert restore.run(current, store, "7.0", initial_install=True) == 0
    initial = load_manifest(store, "a")
    assert initial.target_version == "7.0"
    assert restore.run(current, store, "7.0", initial_install=True) == 0
    assert load_manifest(store, "a") == initial
    _put(store, current.entries[0].redis_key, "7.0")
    assert _prepare(store, api, "a", "7.1").source_version == "7.0"
    _finish(store, api, "a", tmp_path / "new", "7.1")
    assert load_manifest(store) == old


def test_reinstall_with_retained_files_does_not_seed_record(backend, tmp_path):
    store, api = backend
    current = _sharing("a", tmp_path)
    meta = wire.build_meta(
        b"custom",
        "blob",
        "7.1",
        "test",
        identity=current.identity,
        export="conf",
        path="a.conf",
        epoch=1,
        revision=1,
    )
    store.put(current.entries[0].redis_key, b"custom", meta)
    assert restore.run(current, store, "7.0", initial_install=True) == 0
    assert load_manifest(store, "a") is None
