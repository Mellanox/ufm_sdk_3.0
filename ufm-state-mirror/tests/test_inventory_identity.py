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

"""Inventory of the old keys, and the deployment ID record that guards a start."""

import json

import pytest

from state_mirror import identity, index, inventory, wire
from state_mirror.classifier import Classifier
from state_mirror.health import HealthState, render_metrics
from state_mirror.store import RedisStore

CLAIMANT = "helm:ns/ufm"
OTHER = "helm:other/ufm"


def _classifier(deployment="fabric-a", owner=None):
    return Classifier.from_dict(
        {
            "schemaVersion": 2,
            "deploymentId": deployment,
            "owner": owner or "ufm",
            "exports": [
                {
                    "name": "conf",
                    "root": "/opt/ufm/files/conf",
                    "sharedRoot": "/opt/ufm/files/conf",
                    "members": [
                        {"path": "a.conf", "handler": "blob", "legacyKey": "ufm:cfg:a.conf"},
                        {"path": "b.conf", "handler": "blob"},
                    ],
                },
                {
                    "name": "tree",
                    "source": "/opt/ufm/files/tree",
                    "sharedRoot": "/opt/ufm/files/tree",
                    "handler": "directory",
                    "recursive": True,
                    "legacyKey": "ufm:tree:",
                },
            ],
        }
    )


@pytest.fixture
def store(fake_redis):
    return RedisStore(fake_redis)


def _old(fake_redis, *keys):
    for key in keys:
        fake_redis.store[key] = b"x"


def _items(inv):
    return {(i.key, i.fate, i.export): i.objects for i in inv.items}


class FakeConfigMaps:
    def __init__(self, fail=False, existing=None):
        self.written = {}
        self.fail = fail
        self.existing = existing or {}

    def read_cm(self, name):
        data = self.existing.get(name)
        return None if data is None else {"name": name, "data": data, "binary_data": {}}

    def write_cm(self, name, *, labels, annotations, data, binary_data):
        if self.fail:
            raise RuntimeError("forbidden")
        self.written[name] = (labels, data)


class TestInventory:
    def test_each_old_key_has_a_fate(self, store, fake_redis):
        _old(
            fake_redis,
            "ufm:cfg:a.conf",
            "ufm:cfg:b.conf",
            "ufm:tree:x",
            "ufm:tree:sub/y",
            "ufm:plugins/ndt/data.db",
            "ufm:plugins/ndt/more.db",
        )
        inv = inventory.compute(_classifier(), store)
        assert _items(inv) == {
            ("ufm:cfg:a.conf", "taken over", "conf"): 1,
            ("ufm:tree:", "taken over", "tree"): 2,
            ("ufm:plugins/ndt/", "not covered", None): 2,
            ("ufm:cfg:b.conf", "not covered", None): 1,
        }
        assert inv.uncovered == 3
        assert inv.taken_over == 3

    def test_nothing_old_is_an_empty_inventory(self, store):
        inv = inventory.compute(_classifier(), store)
        assert inv.items == ()
        assert inv.uncovered == 0

    def test_new_layout_metadata_identity_and_foreign_keys_are_not_old_state(
        self, store, fake_redis
    ):
        _old(
            fake_redis,
            "ufm:fabric-a:owner:ufm:conf:a.conf",
            "ufm:cfg:a.conf" + wire.META_SUFFIX,
            identity.key_for(CLAIMANT),
            "state-mirror:upgrade-manifest",
            "ufm:fabric-a:owner:ufm:state-mirror:upgrade-manifest",
            "someone-else:key",
        )
        assert inventory.compute(_classifier(), store).items == ()

    def test_applies_only_to_the_ufm_owner_of_a_version_2_classifier(self):
        assert inventory.applies(_classifier())
        assert not inventory.applies(_classifier(owner="plugin:ndt"))
        entries = Classifier.from_dict(
            {"entries": [{"path": "/opt/ufm/files/a", "handler": "blob", "redis_key": "ufm:a"}]}
        )
        assert not inventory.applies(entries)

    def test_run_skips_a_plugin(self, store):
        plugin = _classifier(owner="plugin:ndt")
        assert inventory.run(plugin, store) is None

    def test_report_configmap_is_written(self, store, fake_redis):
        _old(fake_redis, "ufm:cfg:a.conf", "ufm:plugins/ndt/data.db")
        api = FakeConfigMaps()
        inventory.run(
            _classifier(),
            store,
            report_configmap="report",
            configmaps=api,
            now=lambda: "2026-12-15T00:00:00Z",
        )
        labels, data = api.written["report"]
        assert labels == {inventory.REPORT_LABEL: "true"}
        report = json.loads(data[inventory.REPORT_KEY])
        assert report["generated_at"] == "2026-12-15T00:00:00Z"
        assert report["taken_over_objects"] == 1
        assert report["not_covered_objects"] == 1

    def test_a_configmap_that_is_not_a_report_is_not_replaced(self, store, fake_redis, caplog):
        _old(fake_redis, "ufm:cfg:a.conf")
        api = FakeConfigMaps(existing={"ufm-handoff": {"gv.cfg": "[Server]"}})
        inv = inventory.run(_classifier(), store, report_configmap="ufm-handoff", configmaps=api)
        assert inv is not None
        assert api.written == {}
        assert "not a migration report" in caplog.text

    def test_an_earlier_report_is_replaced(self, store, fake_redis):
        _old(fake_redis, "ufm:cfg:a.conf")
        api = FakeConfigMaps(existing={"report": {inventory.REPORT_KEY: "{}"}})
        inventory.run(_classifier(), store, report_configmap="report", configmaps=api)
        assert "report" in api.written

    def test_a_file_named_meta_is_old_state(self, store, fake_redis):
        """The file ``meta`` of the directory ``ufm:tree:`` has the body key ``ufm:tree:meta``."""
        _old(fake_redis, "ufm:tree:meta", "ufm:tree:meta" + wire.META_SUFFIX)
        assert _items(inventory.compute(_classifier(), store)) == {
            ("ufm:tree:", "taken over", "tree"): 1,
        }

    def test_only_ufm_keys_are_listed(self, store, monkeypatch):
        prefixes = []
        real = store.list_keys

        def list_keys(prefix):
            prefixes.append(prefix)
            return real(prefix)

        monkeypatch.setattr(store, "list_keys", list_keys)
        inventory.compute(_classifier(), store)
        assert prefixes == ["ufm:"]

    def test_a_report_that_cannot_be_written_does_not_stop_the_start(self, store, fake_redis):
        _old(fake_redis, "ufm:cfg:a.conf")
        inv = inventory.run(
            _classifier(), store, report_configmap="report", configmaps=FakeConfigMaps(fail=True)
        )
        assert inv is not None

    def test_restore_goes_on_when_the_report_client_cannot_be_built(
        self, store, fake_redis, monkeypatch, caplog
    ):
        from kubernetes import config

        from state_mirror import restore

        def no_credentials():
            raise config.ConfigException("not in a cluster")

        monkeypatch.setattr(config, "load_incluster_config", no_credentials)
        monkeypatch.setenv(inventory.REPORT_CONFIGMAP_ENV, "report")
        _old(fake_redis, "ufm:cfg:a.conf")
        assert restore._sharing_checks(_classifier(), store) is True
        assert "the inventory is only logged" in caplog.text

    def test_fail_on_uncovered_raises_only_when_something_is_uncovered(self, store, fake_redis):
        _old(fake_redis, "ufm:cfg:a.conf")
        assert inventory.run(_classifier(), store, fail_on_uncovered=True) is not None
        _old(fake_redis, "ufm:plugins/ndt/data.db")
        with pytest.raises(inventory.UncoveredLegacyKeys, match="1 stored object"):
            inventory.run(_classifier(), store, fail_on_uncovered=True)
        assert inventory.run(_classifier(), store) is not None  # not asked to fail

    @pytest.mark.parametrize(
        ("value", "expected"), [("true", True), ("1", True), ("false", False), ("", False)]
    )
    def test_fail_on_uncovered_from_env(self, monkeypatch, value, expected):
        monkeypatch.setenv(inventory.FAIL_ON_UNCOVERED_ENV, value)
        assert inventory.fail_on_uncovered_from_env() is expected

    def test_inventory_never_changes_the_store(self, store, fake_redis):
        _old(fake_redis, "ufm:cfg:a.conf", "ufm:plugins/ndt/data.db")
        before = dict(fake_redis.store)
        inventory.run(_classifier(), store, fail_on_uncovered=False)
        assert fake_redis.store == before


class TestGauge:
    def test_gauge_is_exported(self):
        state = HealthState()
        state.set_legacy_uncovered_keys(3)
        assert "state_mirror_legacy_uncovered_keys 3" in render_metrics(state)


class TestSidecarInventory:
    def test_the_sidecar_logs_and_reports_the_inventory(self, store, fake_redis, monkeypatch):
        from state_mirror import mirror

        _old(fake_redis, "ufm:cfg:a.conf", "ufm:plugins/ndt/data.db")
        api = FakeConfigMaps()
        monkeypatch.setattr(
            inventory, "report_configmaps_from_env", lambda classifier: ("report", api)
        )
        state = HealthState()
        mirror._inventory_until_done(state, _classifier(), store)
        assert "report" in api.written
        assert state.legacy_uncovered_keys == 1

    def test_a_failed_inventory_is_retried(self, store, fake_redis, monkeypatch):
        from state_mirror import mirror

        _old(fake_redis, "ufm:plugins/ndt/data.db")
        real = inventory.compute
        calls = []

        def flaky(classifier, store):
            calls.append(1)
            if len(calls) == 1:
                raise ConnectionError("backend down")
            return real(classifier, store)

        monkeypatch.setattr(inventory, "compute", flaky)
        monkeypatch.setattr(inventory, "report_configmaps_from_env", lambda c: (None, None))
        sleeps = []
        state = HealthState()
        mirror._inventory_until_done(state, _classifier(), store, sleep=sleeps.append)
        assert sleeps == [mirror.INVENTORY_RETRY_S]
        assert state.legacy_uncovered_keys == 1


class TestIdentity:
    def test_first_start_has_no_record_and_passes(self, store):
        identity.check(store, CLAIMANT, _classifier().identity)

    def test_same_deployment_id_passes(self, store):
        ident = _classifier().identity
        assert identity.write(store, CLAIMANT, ident, ufm_version="7", written_by="t")
        identity.check(store, CLAIMANT, ident)

    def test_writing_twice_is_a_no_op(self, store):
        ident = _classifier().identity
        identity.write(store, CLAIMANT, ident, ufm_version="7", written_by="t")
        assert not identity.write(store, CLAIMANT, ident, ufm_version="7", written_by="t")

    def test_another_deployment_id_is_refused(self, store):
        identity.write(store, CLAIMANT, _classifier().identity, ufm_version="7", written_by="t")
        with pytest.raises(identity.IdentityMismatch, match="identity --reset"):
            identity.check(store, CLAIMANT, _classifier("fabric-b").identity)

    def test_a_restarted_sidecar_keeps_the_record_of_another_deployment_id(self, store, caplog):
        """The classifier changed and only the sidecar restarted: no restore ran."""
        identity.write(
            store, CLAIMANT, wire.Identity("fabric-a", "ufm"), ufm_version="7", written_by="t"
        )
        assert not identity.write(
            store, CLAIMANT, wire.Identity("fabric-b", "ufm"), ufm_version="7", written_by="t"
        )
        assert identity.read(store, CLAIMANT).deployment_id == "fabric-a"
        assert "differs" in caplog.text
        with pytest.raises(identity.IdentityMismatch):
            identity.check(store, CLAIMANT, wire.Identity("fabric-b", "ufm"))

    def test_two_claimants_on_one_backend_do_not_collide(self, store):
        identity.write(store, CLAIMANT, _classifier().identity, ufm_version="7", written_by="t")
        identity.check(store, OTHER, _classifier("fabric-b").identity)

    def test_no_claimant_means_no_check_and_no_record(self, store, fake_redis):
        for claimant in ("", "unset/ns"):
            identity.write(store, claimant, _classifier().identity, ufm_version="7", written_by="t")
            identity.check(store, claimant, _classifier("fabric-b").identity)
        assert not any(k.startswith(identity.KEY_PREFIX) for k in fake_redis.store)

    def test_reset_removes_the_record(self, store):
        identity.write(store, CLAIMANT, _classifier().identity, ufm_version="7", written_by="t")
        assert identity.reset(store, CLAIMANT)
        assert not identity.reset(store, CLAIMANT)
        identity.check(store, CLAIMANT, _classifier("fabric-b").identity)


class TestResetCommand:
    def _run(self, monkeypatch, fake_redis, *argv):
        store = RedisStore(fake_redis)
        monkeypatch.setattr("state_mirror.backends.build_store", lambda _backend: store)
        monkeypatch.setattr("state_mirror.backends.backend_from_env", lambda: None)
        return index.main(list(argv))

    def test_reset_removes_the_record(self, monkeypatch, fake_redis, capsys):
        identity.write(
            RedisStore(fake_redis),
            CLAIMANT,
            _classifier().identity,
            ufm_version="7",
            written_by="t",
        )
        assert (
            self._run(monkeypatch, fake_redis, "identity", "--reset", "--claimant", CLAIMANT) == 0
        )
        assert "removed" in capsys.readouterr().out
        assert not any(k.startswith(identity.KEY_PREFIX) for k in fake_redis.store)

    def test_reset_without_a_record_says_so(self, monkeypatch, fake_redis, capsys):
        assert (
            self._run(monkeypatch, fake_redis, "identity", "--reset", "--claimant", CLAIMANT) == 0
        )
        assert "no identity record" in capsys.readouterr().out

    def test_reset_needs_a_claimant(self, monkeypatch, fake_redis):
        monkeypatch.delenv("STATE_MIRROR_CLAIMANT", raising=False)
        assert self._run(monkeypatch, fake_redis, "identity", "--reset") == 2


def test_report_update_preserves_helm_bootstrap_retention(store):
    """Helm reads live keep metadata before deleting omitted bootstrap resources."""
    annotations = {
        "helm.sh/resource-policy": "keep",
        "meta.helm.sh/release-name": "ufm",
        "meta.helm.sh/release-namespace": "ns",
    }
    labels = {"app.kubernetes.io/managed-by": "Helm", inventory.REPORT_LABEL: "true"}

    class ReportApi:
        def __init__(self):
            self.report = {
                "labels": labels.copy(),
                "annotations": annotations.copy(),
                "data": {},
                "binary_data": {},
            }

        def read_cm(self, name):
            return self.report

        def write_cm(self, name, **kwargs):
            self.report = kwargs

    api = ReportApi()
    for _ in range(2):  # restore and preflight both rewrite the inventory
        inventory.run(_classifier(), store, report_configmap="report", configmaps=api)
        assert api.report["annotations"] == annotations
        assert api.report["labels"] == labels
        assert inventory.REPORT_KEY in api.report["data"]
