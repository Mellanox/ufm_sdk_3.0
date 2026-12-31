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

"""Unit tests for the ConfigMap-backed Store."""

import base64
import re
import sys
import types

import pytest

from state_mirror import store as store_mod
from state_mirror import wire
from state_mirror.k8s_client import K8sConfigMapApi
from state_mirror.store import (
    BODY_FIELD,
    KEY_ANNOTATION,
    ConfigMapStore,
    configmap_name,
)

# DNS-1123 subdomain (what a ConfigMap name must satisfy).
_DNS1123 = re.compile(r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?(\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)*$")


class _ApiException(Exception):
    def __init__(self, status):
        super().__init__(f"status={status}")
        self.status = status


def _install_fake_kubernetes(monkeypatch):
    class V1ObjectMeta:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

    class V1ConfigMap:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

    kubernetes = types.ModuleType("kubernetes")
    client = types.ModuleType("kubernetes.client")
    exceptions = types.ModuleType("kubernetes.client.exceptions")
    client.V1ObjectMeta = V1ObjectMeta
    client.V1ConfigMap = V1ConfigMap
    exceptions.ApiException = _ApiException
    kubernetes.client = client
    monkeypatch.setitem(sys.modules, "kubernetes", kubernetes)
    monkeypatch.setitem(sys.modules, "kubernetes.client", client)
    monkeypatch.setitem(sys.modules, "kubernetes.client.exceptions", exceptions)


class _VersionedCoreV1:
    def __init__(self):
        self.current = None
        self.reads = 0
        self.replaced_versions = []
        self.conflict_once = False

    def read_namespaced_config_map(self, name, namespace, *, _request_timeout):
        assert _request_timeout == (5, 10)
        self.reads += 1
        if self.current is None:
            raise _ApiException(404)
        return self.current

    def create_namespaced_config_map(self, namespace, body, *, _request_timeout):
        assert _request_timeout == (5, 10)
        body.metadata.resource_version = "1"
        self.current = body

    def replace_namespaced_config_map(self, name, namespace, body, *, _request_timeout):
        assert _request_timeout == (5, 10)
        self.replaced_versions.append(body.metadata.resource_version)
        if self.conflict_once:
            self.conflict_once = False
            self.current.metadata.resource_version = "2"
            raise _ApiException(409)
        body.metadata.resource_version = "3"
        self.current = body


def _put(store, key, body, handler="blob", ufm_version="7.0.1"):
    meta = wire.build_meta(body, handler, ufm_version, "state-mirror:test")
    store.put(key, body, meta)
    return meta


class TestK8sConfigMapApiWrites:
    def test_publish_reuses_read_and_refreshes_only_after_conflict(self, monkeypatch):
        from state_mirror.classifier import Entry
        from state_mirror.handlers.blob import BlobHandler

        _install_fake_kubernetes(monkeypatch)
        core = _VersionedCoreV1()
        store = ConfigMapStore(K8sConfigMapApi(core, "ufm"))
        entry = Entry.from_dict({"path": "/data/file", "handler": "blob", "redis_key": "ufm:file"})
        handler = BlobHandler(entry, store, "7.0", "test")
        assert handler._push_if_changed("ufm:file", b"one")
        assert core.reads == 1
        assert not handler._push_if_changed("ufm:file", b"one")
        assert core.reads == 2
        assert not core.replaced_versions
        core.conflict_once = True
        assert handler._push_if_changed("ufm:file", b"two")
        assert core.reads == 4
        assert core.replaced_versions == ["1", "2"]
        assert store.get("ufm:file")[0] == b"two"

    def test_create_then_resource_versioned_replace_with_conflict_retry(self, monkeypatch):
        _install_fake_kubernetes(monkeypatch)
        core = _VersionedCoreV1()
        api = K8sConfigMapApi(core, "ufm")
        kwargs = {
            "labels": {"app": "state-mirror"},
            "annotations": {},
            "data": {"upgrade.env": "mode=upgrade"},
            "binary_data": {},
        }

        api.write_cm("handoff", **kwargs)
        assert core.current.metadata.resource_version == "1"

        core.conflict_once = True
        kwargs["data"] = {"upgrade.env": "mode=committed"}
        api.write_cm("handoff", **kwargs)

        assert core.replaced_versions == ["1", "2"]
        assert core.current.data == {"upgrade.env": "mode=committed"}

        assert api.write_cm_cas(
            "handoff",
            expected_resource_version="3",
            **kwargs,
        )
        core.conflict_once = True
        assert not api.write_cm_cas(
            "handoff",
            expected_resource_version="3",
            **kwargs,
        )


class _RecordingCoreV1:
    """Keeps the keyword arguments of the calls that read ConfigMaps."""

    def __init__(self):
        self.kwargs = {}

    def read_namespaced_config_map(self, name, namespace, **kwargs):
        self.kwargs["read"] = kwargs
        raise _ApiException(404)

    def list_namespaced_config_map(self, namespace, **kwargs):
        self.kwargs["list"] = kwargs
        return types.SimpleNamespace(items=[], metadata=types.SimpleNamespace(_continue=None))


class TestK8sConfigMapApiTimeouts:
    def test_read_and_list_have_a_connect_and_a_read_timeout(self, monkeypatch):
        _install_fake_kubernetes(monkeypatch)
        core = _RecordingCoreV1()
        api = K8sConfigMapApi(core, "ufm")

        assert api.read_cm("handoff") is None
        assert api.list_cms("app=state-mirror") == []

        for call in ("read", "list"):
            connect, read = core.kwargs[call]["_request_timeout"]
            assert 0 < connect <= 10
            assert 0 < read <= 60


class TestRoundTrip:
    def test_probe_is_read_only(self, cm_store, cm_api):
        cm_store.probe()
        assert cm_api.objs == {}

    def test_put_then_get(self, cm_store):
        _put(cm_store, "ufm:cfg:plugins", b"payload")
        body, meta = cm_store.get("ufm:cfg:plugins")
        assert body == b"payload"
        assert meta.size_bytes == 7
        assert meta.handler == "blob"

    def test_binary_safe(self, cm_store):
        raw = bytes(range(256))  # non-UTF-8 / NUL bytes
        _put(cm_store, "ufm:cfg:blob", raw)
        body, _ = cm_store.get("ufm:cfg:blob")
        assert body == raw

    def test_get_meta(self, cm_store):
        _put(cm_store, "ufm:cfg:plugins", b"abc")
        meta = cm_store.get_meta("ufm:cfg:plugins")
        assert meta is not None
        assert meta.size_bytes == 3

    def test_absent_key(self, cm_store):
        assert cm_store.get("ufm:cfg:absent") is None
        assert cm_store.get_meta("ufm:cfg:absent") is None

    def test_overwrite(self, cm_store):
        _put(cm_store, "ufm:cfg:plugins", b"v1")
        _put(cm_store, "ufm:cfg:plugins", b"v2-longer")
        body, meta = cm_store.get("ufm:cfg:plugins")
        assert body == b"v2-longer"
        assert meta.size_bytes == len(b"v2-longer")

    def test_delete(self, cm_store):
        _put(cm_store, "ufm:cfg:plugins", b"abc")
        cm_store.delete("ufm:cfg:plugins")
        assert cm_store.get("ufm:cfg:plugins") is None

    def test_delete_absent_is_idempotent(self, cm_store):
        cm_store.delete("ufm:cfg:never")  # must not raise


class TestListKeys:
    def test_prefix_filtering(self, cm_store):
        _put(cm_store, "ufm:cfg:a", b"1")
        _put(cm_store, "ufm:cfg:b", b"2")
        _put(cm_store, "ufm:other:c", b"3")
        assert sorted(cm_store.list_keys("ufm:cfg:")) == ["ufm:cfg:a", "ufm:cfg:b"]
        assert cm_store.list_keys("ufm:other:") == ["ufm:other:c"]

    def test_annotation_carries_original_key(self, cm_api, cm_store):
        _put(cm_store, "ufm:cfg:plugins:child.json", b"x")
        name = configmap_name("ufm:cfg:plugins:child.json")
        assert cm_api.objs[name]["annotations"][KEY_ANNOTATION] == "ufm:cfg:plugins:child.json"


class TestFailClosed:
    def test_corrupt_body_raises(self, cm_api, cm_store):
        _put(cm_store, "ufm:cfg:plugins", b"payload")
        name = configmap_name("ufm:cfg:plugins")
        cm_api.objs[name]["binary_data"][BODY_FIELD] = base64.b64encode(b"tampered").decode()
        with pytest.raises(wire.WireError, match="content hash mismatch"):
            cm_store.get("ufm:cfg:plugins")

    def test_missing_body_raises(self, cm_api, cm_store):
        _put(cm_store, "ufm:cfg:plugins", b"payload")
        name = configmap_name("ufm:cfg:plugins")
        cm_api.objs[name]["binary_data"].clear()
        with pytest.raises(wire.WireError, match="body key missing"):
            cm_store.get("ufm:cfg:plugins")

    def test_ceiling_fails_closed(self, cm_api):
        store = ConfigMapStore(cm_api, max_object_bytes=128)
        meta = wire.build_meta(b"x" * 512, "blob", "7.0.1", "state-mirror:test")
        with pytest.raises(wire.WireError, match="exceeds ConfigMap limit") as ei:
            store.put("ufm:cfg:big", b"x" * 512, meta)
        assert ei.value.reason == "toolarge"
        # Nothing was written.
        assert cm_api.objs == {}


class TestErrorClassification:
    def test_probe_403_raises_forbidden(self, cm_store, cm_api):
        def boom(_selector, *, metadata_only=False):
            raise _ApiException(403)

        cm_api.list_cms = boom
        with pytest.raises(wire.WireError) as ei:
            cm_store.probe()
        assert ei.value.reason == "forbidden"

    def test_read_404_returns_none(self, cm_store, cm_api):
        def boom(_name):
            raise _ApiException(404)

        cm_api.read_cm = boom
        assert cm_store.get("ufm:cfg:plugins") is None

    def test_write_403_raises_forbidden(self, cm_store, cm_api):
        def boom(*_a, **_k):
            raise _ApiException(403)

        cm_api.write_cm = boom
        meta = wire.build_meta(b"x", "blob", "7.0.1", "state-mirror:test")
        with pytest.raises(wire.WireError) as ei:
            cm_store.put("ufm:cfg:plugins", b"x", meta)
        assert ei.value.reason == "forbidden"

    def test_read_409_propagates_as_wire_error(self, cm_store, cm_api):
        def boom(_name):
            raise _ApiException(409)

        cm_api.read_cm = boom
        with pytest.raises(wire.WireError) as ei:
            cm_store.get("ufm:cfg:plugins")
        assert ei.value.reason == "conflict"


class TestConfigMapName:
    @pytest.mark.parametrize(
        "key",
        [
            "ufm:opensm:opensm.conf",
            "ufm:cfg:plugins:child.json",
            "UFM:Mixed:Case",
            "a",
            "x" * 400,
        ],
    )
    def test_name_is_dns1123(self, key):
        name = configmap_name(key)
        assert len(name) <= 253
        assert _DNS1123.match(name), name

    def test_name_is_deterministic(self):
        assert configmap_name("ufm:cfg:a") == configmap_name("ufm:cfg:a")

    def test_distinct_keys_distinct_names(self):
        # Keys that sanitize to the same base must still differ (hash suffix).
        assert configmap_name("ufm:cfg:a") != configmap_name("ufm.cfg.a")


def test_protocol_symbols_exported():
    # Guard against accidental rename of the public field/label constants the
    # consumer Helm wiring and tests depend on.
    assert store_mod.MANAGED_BY_VALUE == "state-mirror"
    assert store_mod.BODY_FIELD == "body"
    assert store_mod.META_FIELD == "meta"


def test_upgrade_manifest_is_a_deployment_control_object():
    key = "ufm:fabric-a:owner:ufm:state-mirror:upgrade-manifest"
    labels = store_mod.configmap_labels(key)
    assert labels[store_mod.DEPLOYMENT_LABEL] == "fabric-a"
    assert labels[store_mod.KIND_LABEL] == "upgrade-manifest"
    assert labels[store_mod.OWNER_LABEL] == "ufm"
    assert f"{store_mod.DEPLOYMENT_LABEL}=fabric-a" in store_mod.list_selector(key)
