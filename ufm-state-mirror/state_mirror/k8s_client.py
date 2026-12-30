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

"""Kubernetes ConfigMap API adapter for the ConfigMap backend (HLD 5.3.x).

Bridges :class:`state_mirror.store.ConfigMapStore` (which speaks a tiny,
dict-oriented :class:`~state_mirror.store.ConfigMapApi` protocol) to the real
``kubernetes`` client. All translation to/from ``V1ConfigMap`` and the
``404 -> None`` mapping lives here so the store stays backend-neutral and unit
testable with a fake.

The ``kubernetes`` package is imported lazily (inside the factory / methods),
matching redis-py's treatment in :mod:`state_mirror.redis_client`, so importing
the store does not require the dependency to be installed.
"""

from __future__ import annotations

import logging
import os

from state_mirror.progress import backend_progress

log = logging.getLogger(__name__)

# Connection timeout for the streaming watch.
WATCH_CONNECT_TIMEOUT_S = 10.0
# How much longer than the watch itself its connection may stay silent.
WATCH_READ_GRACE_S = 15.0

# Keep a single connect + read comfortably below the 30s liveness window.
# The mirror reports progress between requests, including conflict retries.
CONFIGMAP_REQUEST_TIMEOUT_S = (5.0, 10.0)

_NAMESPACE_FILE = "/var/run/secrets/kubernetes.io/serviceaccount/namespace"


class K8sConfigMapApi:
    """Namespace-bound adapter over ``CoreV1Api`` for ConfigMap CRUD.

    Returns ``None`` from :meth:`read_cm` and silently absorbs ``404`` from
    :meth:`delete_cm` so the store's bootstrap/idempotent paths work; every
    other ``ApiException`` propagates and is classified by the store.
    """

    def __init__(self, core_v1, namespace: str):
        self._api = core_v1
        self._ns = namespace

    def _request(self, method, *args, **kwargs):
        backend_progress()
        return method(*args, _request_timeout=CONFIGMAP_REQUEST_TIMEOUT_S, **kwargs)

    def read_cm(self, name: str):
        from kubernetes.client.exceptions import ApiException

        try:
            cm = self._request(self._api.read_namespaced_config_map, name, self._ns)
        except ApiException as exc:
            if exc.status == 404:
                return None
            raise
        return self._to_dict(cm)

    def write_cm(self, name, *, labels, annotations, data, binary_data) -> None:
        from kubernetes import client
        from kubernetes.client.exceptions import ApiException

        def body(resource_version=None):
            return client.V1ConfigMap(
                metadata=client.V1ObjectMeta(
                    name=name,
                    namespace=self._ns,
                    labels=labels or None,
                    annotations=annotations or None,
                    resource_version=resource_version,
                ),
                data=data or None,
                binary_data=binary_data or None,
            )

        # Kubernetes replace requires the current resourceVersion. Re-read and
        # retry a bounded number of times on an optimistic-concurrency conflict;
        # the StateMirror writer is idempotent, so replacing the complete object
        # with the same desired data is safe.
        for attempt in range(3):
            try:
                current = self._request(self._api.read_namespaced_config_map, name, self._ns)
            except ApiException as exc:
                if exc.status != 404:
                    raise
                try:
                    self._request(self._api.create_namespaced_config_map, self._ns, body())
                    return
                except ApiException as create_exc:
                    if create_exc.status != 409 or attempt == 2:
                        raise
                    continue

            resource_version = current.metadata.resource_version
            try:
                self._request(
                    self._api.replace_namespaced_config_map,
                    name,
                    self._ns,
                    body(resource_version=resource_version),
                )
                return
            except ApiException as exc:
                if exc.status != 409 or attempt == 2:
                    raise

    def delete_cm(self, name: str) -> None:
        from kubernetes.client.exceptions import ApiException

        try:
            self._request(self._api.delete_namespaced_config_map, name, self._ns)
        except ApiException as exc:
            if exc.status != 404:
                raise

    def write_cm_cas(
        self,
        name,
        *,
        expected_resource_version,
        labels,
        annotations,
        data,
        binary_data,
    ) -> bool:
        """Create-if-absent or resourceVersion-guarded replace."""
        from kubernetes import client
        from kubernetes.client.exceptions import ApiException

        body = client.V1ConfigMap(
            metadata=client.V1ObjectMeta(
                name=name,
                namespace=self._ns,
                labels=labels or None,
                annotations=annotations or None,
                resource_version=expected_resource_version,
            ),
            data=data or None,
            binary_data=binary_data or None,
        )
        try:
            if expected_resource_version is None:
                self._request(self._api.create_namespaced_config_map, self._ns, body)
            else:
                self._request(self._api.replace_namespaced_config_map, name, self._ns, body)
        except ApiException as exc:
            if exc.status == 409:
                return False
            raise
        return True

    def probe_cms(self, label_selector: str) -> None:
        """Check LIST permission and reachability without walking the inventory."""
        self._request(
            self._api.list_namespaced_config_map, self._ns, label_selector=label_selector, limit=1
        )

    def _metadata_page(self, selector: str, token: str | None):
        # CoreV1Api hardcodes Accept. Use its configured transport and credentials
        # with a request-local header so ordinary reads still return file bodies.
        query = [("labelSelector", selector), ("limit", 128)]
        if token:
            query.append(("continue", token))
        return self._request(
            self._api.api_client.call_api,
            "/api/v1/namespaces/{namespace}/configmaps",
            "GET",
            path_params={"namespace": self._ns},
            query_params=query,
            header_params={
                "Accept": "application/json;as=PartialObjectMetadataList;g=meta.k8s.io;v=v1"
            },
            # An empty PartialObjectMetadataList can have items: null, which
            # V1ConfigMapList rejects before we can read the continuation token.
            response_type="object",
            auth_settings=["BearerToken"],
            _return_http_data_only=True,
        )

    def list_cms(self, label_selector: str, *, metadata_only: bool = False) -> list[dict]:
        """Read one consistent snapshot and drop payloads page by page."""
        from kubernetes.client.exceptions import ApiException

        from state_mirror.store import KEY_ANNOTATION

        result = []
        token = None
        restarts = 0
        partial = metadata_only
        while True:
            try:
                if partial:
                    page = self._metadata_page(label_selector, token)
                else:
                    page = self._request(
                        self._api.list_namespaced_config_map,
                        self._ns,
                        label_selector=label_selector,
                        limit=8,
                        _continue=token,
                    )
            except ApiException as exc:
                if partial and exc.status == 406:
                    # Older servers may only support full ConfigMaps. Keep
                    # those pages small, since each object can approach 1 MiB.
                    partial = False
                    result.clear()
                    token = None
                    continue
                if exc.status != 410 or not token or restarts >= 2:
                    raise
                # Continuing with a replacement token would mix two snapshots.
                result.clear()
                token = None
                restarts += 1
                continue
            if partial:
                token = page["metadata"].get("continue")
                items = page["items"]
                if items is None:
                    items = []
                page_annotations = (cm["metadata"].get("annotations") for cm in items)
            else:
                token = page.metadata._continue
                if metadata_only:
                    page_annotations = (cm.metadata.annotations for cm in page.items)
            if metadata_only:
                for annotations in page_annotations:
                    result.append(
                        {"annotations": {KEY_ANNOTATION: (annotations or {}).get(KEY_ANNOTATION)}}
                    )
            else:
                result.extend(self._to_dict(cm) for cm in page.items)
            del page
            if not token:
                return result

    def watch_cms(self, label_selector: str, *, timeout_s: float):
        """List, then watch from the version of the list (see :class:`ConfigMapApi`).

        The list is what makes the start of the watch a known point: a change
        after it is delivered, whenever the watch request itself is sent. Only
        its version is used, so one object is asked for.

        ``None`` is yielded only after the API server accepted the watch
        request. The list and the watch are separate permissions, so a watch
        that is refused is raised before anything is yielded: the caller never
        takes a connection that was refused for one that works.

        The API server ends the watch after ``timeout_s``. The read timeout is
        a little longer, so a connection that died without a word ends as well.
        A version that is too old for the server (410) is raised as any other
        failure; the caller starts again with a new list.
        """
        import json

        from kubernetes.client.exceptions import ApiException
        from kubernetes.watch.watch import iter_resp_lines

        listing = self._request(
            self._api.list_namespaced_config_map,
            self._ns,
            label_selector=label_selector,
            limit=1,
        )
        # Returns when the answer has started; a refusal is raised here.
        response = self._api.list_namespaced_config_map(
            self._ns,
            label_selector=label_selector,
            resource_version=listing.metadata.resource_version,
            timeout_seconds=int(timeout_s),
            watch=True,
            _preload_content=False,
            _request_timeout=(WATCH_CONNECT_TIMEOUT_S, timeout_s + WATCH_READ_GRACE_S),
        )
        try:
            yield None
            for line in iter_resp_lines(response):
                event = json.loads(line)
                obj = event.get("object") or {}
                if event.get("type") == "ERROR":
                    raise ApiException(
                        status=obj.get("code"),
                        reason=f"{obj.get('reason')}: {obj.get('message')}",
                    )
                meta = obj.get("metadata") or {}
                yield {
                    "type": event.get("type"),
                    "name": meta.get("name"),
                    "annotations": dict(meta.get("annotations") or {}),
                }
        finally:
            response.close()
            response.release_conn()

    @staticmethod
    def _to_dict(cm) -> dict:
        meta = cm.metadata
        return {
            "name": meta.name,
            "resource_version": meta.resource_version,
            "labels": dict(meta.labels or {}),
            "annotations": dict(meta.annotations or {}),
            "data": dict(cm.data or {}),
            "binary_data": dict(cm.binary_data or {}),
        }


def detect_namespace() -> str:
    """Resolve the namespace to write ConfigMaps into.

    Prefers an explicit env override, then the pod's projected namespace via the
    downward API (``POD_NAMESPACE``), then the serviceaccount token's namespace
    file, falling back to ``default``.
    """
    ns = os.environ.get("STATE_MIRROR_NAMESPACE") or os.environ.get("POD_NAMESPACE")
    if ns:
        return ns.strip()
    try:
        with open(_NAMESPACE_FILE, encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        log.warning("could not read %s; defaulting namespace to 'default'", _NAMESPACE_FILE)
        return "default"


def configmap_api_from_env(namespace: str | None = None) -> K8sConfigMapApi:
    """Build a dedicated client without urllib3's automatic GET retries."""
    from kubernetes import client, config

    configuration = client.Configuration()
    config.load_incluster_config(client_configuration=configuration)
    configuration.retries = 0
    if namespace is None:
        namespace = detect_namespace()
    log.info("ConfigMap backend bound to namespace %s", namespace)
    return K8sConfigMapApi(client.CoreV1Api(client.ApiClient(configuration)), namespace)
