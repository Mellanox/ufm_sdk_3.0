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

"""The ConfigMap watch through the real kubernetes client.

A local HTTP server answers as an API server does, so the requests the client
sends and what it makes of the answers are the real ones. Skipped where the
kubernetes client is not installed.
"""

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import pytest

kubernetes = pytest.importorskip("kubernetes")

from state_mirror.events import REASON_FORBIDDEN, ConfigMapEvents  # noqa: E402
from state_mirror.k8s_client import configmap_api_from_env  # noqa: E402
from state_mirror.subscriber_loop import Targets  # noqa: E402

SELECTOR = "state-mirror.nvidia.com/kind=manifest"
KEY = "ufm:fabric-a:owner:ufm:state-mirror:manifest:conf"


def _event(kind, name, version, key=KEY):
    return {
        "type": kind,
        "object": {
            "kind": "ConfigMap",
            "apiVersion": "v1",
            "metadata": {
                "name": name,
                "namespace": "ufm",
                "resourceVersion": str(version),
                "annotations": {"state-mirror.nvidia.com/key": key},
            },
        },
    }


EXPIRED = {
    "type": "ERROR",
    "object": {
        "kind": "Status",
        "apiVersion": "v1",
        "status": "Failure",
        "reason": "Expired",
        "code": 410,
        "message": "too old resource version: 100 (200)",
    },
}


class _ApiServer:
    """Answers the list and the watch of ConfigMaps of the namespace ``ufm``."""

    def __init__(self):
        self.requests = []
        self.accepts = []
        self.pages = []
        self.stalled = []
        self.resume = threading.Event()
        self.resume.set()
        self.watch_events = []  # sent on a watch, which is then ended
        self.watch_status = 200
        server = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                if not server.resume.is_set():
                    server.stalled.append(self.command)
                    server.resume.wait(3)
                    return
                url = urlparse(self.path)
                query = {name: values[0] for name, values in parse_qs(url.query).items()}
                server.accepts.append(self.headers.get("Accept"))
                server.requests.append((url.path, query))
                if server.pages:
                    self._send(*server.pages.pop(0))
                elif query.get("watch", "").lower() != "true":
                    self._send(
                        200,
                        {
                            "kind": "ConfigMapList",
                            "apiVersion": "v1",
                            "metadata": {"resourceVersion": "100"},
                            "items": [],
                        },
                    )
                elif server.watch_status != 200:
                    self._send(
                        server.watch_status,
                        {"kind": "Status", "code": server.watch_status, "reason": "Forbidden"},
                    )
                else:
                    self._send(200, *server.watch_events)

            do_POST = do_PUT = do_DELETE = do_GET

            def _send(self, status, *documents):
                body = "".join(json.dumps(document) + "\n" for document in documents).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self._httpd.serve_forever, daemon=True).start()

    @property
    def url(self):
        return f"http://127.0.0.1:{self._httpd.server_address[1]}"

    def close(self):
        self.resume.set()
        self._httpd.shutdown()
        self._httpd.server_close()


@pytest.fixture
def server():
    server = _ApiServer()
    yield server
    server.close()


@pytest.fixture
def api(server):
    def configure(client_configuration):
        client_configuration.host = server.url

    with patch.object(kubernetes.config, "load_incluster_config", configure):
        adapter = configmap_api_from_env("ufm")
    yield adapter
    adapter._api.api_client.close()


def test_stalled_requests_time_out_once_then_recover(server, api, monkeypatch):
    from urllib3.exceptions import MaxRetryError, ReadTimeoutError

    monkeypatch.setattr("state_mirror.k8s_client.CONFIGMAP_REQUEST_TIMEOUT_S", (0.5, 0.1))
    fields = dict(labels={}, annotations={}, data={}, binary_data={})
    server.resume.clear()
    for method, call in [
        ("GET", lambda: api.read_cm("test")),
        ("GET", lambda: api.list_cms(SELECTOR)),
        ("GET", lambda: next(api.watch_cms(SELECTOR, timeout_s=30))),
        ("GET", lambda: api.write_cm("test", **fields)),
        ("POST", lambda: api.write_cm_cas("test", expected_resource_version=None, **fields)),
        ("PUT", lambda: api.write_cm_cas("test", expected_resource_version="1", **fields)),
        ("DELETE", lambda: api.delete_cm("test")),
    ]:
        start = time.monotonic()
        with pytest.raises((MaxRetryError, ReadTimeoutError)):
            call()
        assert time.monotonic() - start < 2
        assert server.stalled == [method]
        server.stalled.clear()
    server.resume.set()
    assert api.list_cms(SELECTOR) == []
    assert list(api.watch_cms(SELECTOR, timeout_s=30)) == [None]


def _page(key, token=None):
    item = _event("ADDED", "example", 100, key)["object"]
    item["data"] = {"upgrade.env": "preserved"}
    return 200, {"metadata": {"continue": token}, "items": [item]}


def _empty_metadata_page(token=None):
    return 200, {
        "apiVersion": "meta.k8s.io/v1",
        "kind": "PartialObjectMetadataList",
        "metadata": {"resourceVersion": "100", "continue": token},
        "items": None,
    }


def test_inventory_accepts_null_items_on_first_install(server, api):
    server.pages = [_empty_metadata_page()]
    assert api.list_cms(SELECTOR, metadata_only=True) == []
    assert len(server.requests) == 1


def test_inventory_continues_past_null_items(server, api):
    server.pages = [_page("first", "a"), _empty_metadata_page("b"), _page("last")]
    assert api.list_cms(SELECTOR, metadata_only=True) == [
        {"annotations": {"state-mirror.nvidia.com/key": key}} for key in ("first", "last")
    ]
    assert [q.get("continue") for _, q in server.requests] == [None, "a", "b"]


def test_inventory_restarts_expired_snapshot_and_discards_payloads(server, api):
    server.pages = [
        _page("stale", "expired"),
        (410, EXPIRED["object"]),
        _page("first", "next"),
        _page("second"),
    ]
    assert api.list_cms(SELECTOR, metadata_only=True) == [
        {"annotations": {"state-mirror.nvidia.com/key": key}} for key in ("first", "second")
    ]
    queries = [q for _, q in server.requests]
    assert [q.get("continue") for q in queries] == [None, "expired", None, "next"]
    assert all("as=PartialObjectMetadataList" in value for value in server.accepts)
    assert all(q["limit"] == "128" and q["labelSelector"] == SELECTOR for q in queries)
    server.pages = [_page("handoff")]
    assert api.list_cms(SELECTOR)[0]["data"]["upgrade.env"] == "preserved"


def test_inventory_never_returns_a_partial_list(server, api):
    server.pages = [_page("first", "next"), (503, {"code": 503})]
    with pytest.raises(kubernetes.client.exceptions.ApiException):
        api.list_cms(SELECTOR, metadata_only=True)
    server.pages = [_page("first", "old"), (410, EXPIRED["object"])] * 3
    with pytest.raises(kubernetes.client.exceptions.ApiException):
        api.list_cms(SELECTOR, metadata_only=True)
    assert not server.pages


def test_watch_starts_at_the_version_of_a_list(server, api):
    server.watch_events = [_event("MODIFIED", "sm-manifest-conf", 101)]

    changes = list(api.watch_cms(SELECTOR, timeout_s=30))

    assert changes == [
        None,
        {
            "type": "MODIFIED",
            "name": "sm-manifest-conf",
            "annotations": {"state-mirror.nvidia.com/key": KEY},
        },
    ]
    (list_path, listed), (watch_path, watched) = server.requests
    assert list_path == watch_path == "/api/v1/namespaces/ufm/configmaps"
    assert listed == {"labelSelector": SELECTOR, "limit": "1"}
    assert watched == {
        "labelSelector": SELECTOR,
        "resourceVersion": "100",
        "timeoutSeconds": "30",
        "watch": "True",  # as the client writes it; the API server reads it as true
    }


def test_initial_list_and_watch_have_transport_timeouts(api):
    # A scalar float can reach the Kubernetes client but leave urllib3
    # without a timeout. Check what the transport actually receives.
    pool = api._api.api_client.rest_client.pool_manager
    with patch.object(pool, "request", wraps=pool.request) as request:
        list(api.watch_cms(SELECTOR, timeout_s=30))

    listing, watch = (call.kwargs["timeout"] for call in request.call_args_list)
    assert listing is not None
    assert (listing.connect_timeout, listing.read_timeout) == (5, 10)
    assert (watch.connect_timeout, watch.read_timeout) == (10, 45)


def test_position_is_taken_before_the_watch_request_is_sent(server, api):
    watch = api.watch_cms(SELECTOR, timeout_s=30)

    assert next(watch) is None
    assert ["watch" in query for _path, query in server.requests] == [False, True]
    watch.close()


def test_watch_that_is_not_permitted_yields_nothing_first(server, api):
    # The list is permitted and the watch is not: two permissions of a Role.
    server.watch_status = 403
    watch = api.watch_cms(SELECTOR, timeout_s=30)

    with pytest.raises(kubernetes.client.exceptions.ApiException) as raised:
        next(watch)

    assert raised.value.status == 403
    assert len(server.requests) == 2  # the list was answered, the watch refused


def test_created_changed_and_deleted_are_all_delivered(server, api):
    server.watch_events = [
        _event("ADDED", "a", 101),
        _event("MODIFIED", "a", 102),
        _event("DELETED", "a", 103),
    ]

    changes = list(api.watch_cms(SELECTOR, timeout_s=30))

    assert [change["type"] for change in changes[1:]] == ["ADDED", "MODIFIED", "DELETED"]


def test_watch_that_the_server_ends_ends_without_an_error(server, api):
    assert list(api.watch_cms(SELECTOR, timeout_s=30)) == [None]
    assert len(server.requests) == 2  # no second watch from inside the client


def test_version_that_is_too_old_is_raised(server, api):
    server.watch_events = [EXPIRED]

    with pytest.raises(kubernetes.client.exceptions.ApiException) as raised:
        list(api.watch_cms(SELECTOR, timeout_s=30))

    assert raised.value.status == 410
    assert len(server.requests) == 2  # not tried again from inside the client


def test_watch_that_is_not_permitted_is_raised_as_forbidden(server, api):
    server.watch_status = 403

    with pytest.raises(kubernetes.client.exceptions.ApiException) as raised:
        list(api.watch_cms(SELECTOR, timeout_s=30))

    assert ConfigMapEvents(api).reason(raised.value) == REASON_FORBIDDEN


def test_source_yields_the_key_of_the_manifest(server, api):
    server.watch_events = [_event("MODIFIED", "sm-manifest-conf", 101)]
    source = ConfigMapEvents(api, timeout_s=30)

    items = list(source.listen(Targets("fabric-a", frozenset({("ufm", "conf")}))))

    assert repr(items[0]) == "READY"
    assert items[1:] == [KEY]
    assert server.requests[0][1]["labelSelector"] == (
        "app.kubernetes.io/managed-by=state-mirror,"
        "state-mirror.nvidia.com/deployment=fabric-a,"
        "state-mirror.nvidia.com/kind=manifest"
    )


def test_probe_only_reads_one_page(server, api):
    from state_mirror.store import ConfigMapStore

    server.pages = [_page("first", "next"), (503, {"code": 503})]
    ConfigMapStore(api).probe()
    assert len(server.requests) == 1
    assert server.requests[0][1]["limit"] == "1"


def test_metadata_unsupported_falls_back_to_small_full_pages(server, api):
    server.pages = [(406, {"code": 406}), _page("first", "next"), _page("last")]
    assert len(api.list_cms(SELECTOR, metadata_only=True)) == 2
    assert [q["limit"] for _, q in server.requests] == ["128", "8", "8"]
    assert "PartialObjectMetadataList" not in server.accepts[-1]
