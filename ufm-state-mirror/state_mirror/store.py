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

"""Storage-backend abstraction for StateMirror (HLD 5.3.2 / 5.3.6).

A *handler* knows *what* to capture from the filesystem and *when* (blob,
atomic-blob, directory fan-out, sqlite online-backup). A ``Store`` knows *where*
durable state lives and how to read it back. Splitting the two axes lets the
same handlers run against different backends without change -- ConfigMaps
(:class:`ConfigMapStore`, the default) or Redis (:class:`RedisStore`) -- so the
choice of durable backing is a single, install-wide, swappable component.

Each logical object is a body plus its verified metadata (:class:`wire.Meta`):
the store persists the two atomically and, on read, verifies the body against
the metadata (content hash / size / format version), failing closed on any
mismatch. The interface is intentionally backend-neutral so the same handlers
run unchanged against Redis or ConfigMaps.
"""

from __future__ import annotations

import base64
import hashlib
import logging
import re
import threading
from abc import ABC, abstractmethod
from collections import OrderedDict
from typing import Iterator, Optional, Protocol

from state_mirror import keys, wire
from state_mirror.k8s_errors import classify_k8s_error
from state_mirror.progress import backend_progress
from state_mirror.redis_errors import classify_redis_error
from state_mirror.wire import Meta

log = logging.getLogger(__name__)


class Store(ABC):
    """A durable ``key -> (bytes, Meta)`` backend the handlers mirror to/from."""

    @abstractmethod
    def get(self, key: str) -> Optional[tuple[bytes, Meta]]:
        """Read and verify a stored object.

        Returns ``None`` when the key was never written (so the caller can fall
        back to first-install bootstrap). Fails closed (raises) on a
        present-but-corrupt object.
        """

    @abstractmethod
    def get_meta(self, key: str) -> Optional[Meta]:
        """Read just the metadata for ``key`` (``None`` if absent)."""

    @abstractmethod
    def put(self, key: str, body: bytes, meta: Meta) -> None:
        """Atomically write a body together with its metadata."""

    @abstractmethod
    def put_if_unchanged(
        self,
        key: str,
        expected: Optional[tuple[bytes, Meta]],
        body: bytes,
        meta: Meta,
        *,
        event: Optional[tuple[str, bytes]] = None,
    ) -> bool:
        """Atomically write only when body and metadata equal ``expected``.

        ``expected=None`` means the key must be absent. Returns ``False``
        on a concurrent change and never overwrites that change.

        ``event`` is a ``(channel, payload)`` to announce together with a
        successful write, for readers that want to hear of the change sooner
        than their next poll. A backend whose readers can watch the object
        itself ignores it.
        """

    @abstractmethod
    def delete(self, key: str) -> None:
        """Atomically delete a body together with its metadata."""

    @abstractmethod
    def list_keys(self, prefix: str) -> list[str]:
        """Return every stored key (decoded) beginning with ``prefix``."""

    @abstractmethod
    def probe(self) -> None:
        """Perform a cheap backend round-trip or raise on failure."""


class _ReadFailures:
    """Log a backend outage once per key until the error changes or a read succeeds."""

    def __init__(self):
        self._lock = threading.Lock()
        # Keep only recent failures, even when a directory has millions of files.
        self._recent = OrderedDict()

    def failed(self, key: str, reason: str, exc: Exception) -> None:
        # Kubernetes includes a fresh request ID and Date in each response.
        # Compare the status and reason instead of the full HTTP headers.
        status = getattr(exc, "status", None)
        detail = getattr(exc, "reason", None) if status else str(exc)
        signature = (reason, type(exc), status, detail)
        with self._lock:
            previous = self._recent.pop(key, None)
            self._recent[key] = signature
            if len(self._recent) > 1024:
                self._recent.popitem(last=False)
        if previous != signature:
            log.error("read failed for %s [%s]: %s", key, reason, exc)

    def succeeded(self, key: str) -> None:
        with self._lock:
            self._recent.pop(key, None)


class RedisStore(Store):
    """:class:`Store` backed by Redis/Valkey: one body key + one ``:meta`` key.

    Wraps a duck-typed redis-py-style client (``get``/``set``/``delete``/
    ``pipeline``/``keys``) and delegates the body+meta wire format and
    fail-closed verification to :mod:`state_mirror.wire`.
    """

    def __init__(self, client):
        self._client = client
        self._read_failures = _ReadFailures()

    @property
    def client(self):
        """The client the store writes through, for a subscription to its events."""
        return self._client

    def get(self, key: str) -> Optional[tuple[bytes, Meta]]:
        try:
            result = wire.read_and_verify(self._client, key)
        except wire.WireError as exc:
            if exc.reason is not None:
                self._read_failures.failed(key, exc.reason, exc)
            raise
        self._read_failures.succeeded(key)
        return result

    def get_meta(self, key: str) -> Optional[Meta]:
        backend_progress()
        raw = self._client.get(wire.meta_key(key))
        return Meta.from_json(raw) if raw is not None else None

    def put(self, key: str, body: bytes, meta: Meta) -> None:
        wire.write_pair(self._client, key, body, meta)

    def put_if_unchanged(
        self,
        key: str,
        expected: Optional[tuple[bytes, Meta]],
        body: bytes,
        meta: Meta,
        *,
        event: Optional[tuple[str, bytes]] = None,
    ) -> bool:
        # Lua runs atomically on Redis. Check both body and metadata presence so
        # a partial/corrupt pair can never be accepted as an absent manifest.
        script = """
local current_body = redis.call('GET', KEYS[1])
local current_meta = redis.call('GET', KEYS[2])
if ARGV[1] == 'absent' then
    if current_body or current_meta then return 0 end
else
    if not current_body or not current_meta or current_body ~= ARGV[2]
       or current_meta ~= ARGV[3] then return 0 end
end
redis.call('SET', KEYS[1], ARGV[4])
redis.call('SET', KEYS[2], ARGV[5])
if ARGV[6] ~= '' then redis.pcall('PUBLISH', ARGV[6], ARGV[7]) end
return 1
"""
        # The announcement is sent by the same script as the write, so a reader
        # never hears of a revision that is not stored yet. It is sent with
        # pcall: the write is done at that point, and an announcement that is
        # refused (no permission for the channel) must not make it look failed.
        # A reader that hears nothing finds the write at its next poll.
        channel, payload = event or ("", b"")
        expected_body, expected_meta = expected or (b"", None)
        try:
            backend_progress()
            result = self._client.eval(
                script,
                2,
                key,
                wire.meta_key(key),
                "absent" if expected is None else "present",
                expected_body,
                expected_meta.to_json() if expected_meta is not None else b"",
                body,
                meta.to_json(),
                channel,
                payload,
            )
        except Exception as exc:
            reason = classify_redis_error(exc)
            raise wire.WireError(f"{key}: conditional write failed: {exc}", reason=reason) from exc
        return bool(result)

    def delete(self, key: str) -> None:
        wire.delete_pair(self._client, key)

    def list_keys(self, prefix: str) -> list[str]:
        # SCAN (cursor-based), never KEYS: KEYS is O(N) and blocks the entire
        # Redis server for the scan, which is unacceptable on a shared/large
        # keyspace. ``scan_iter`` walks the keyspace incrementally without
        # blocking other clients (called on directory restore and per full-scan).
        # The prefix is literal text: a path such as ``cfg[1]/`` must not be
        # read as a character class by MATCH.
        found = []
        backend_progress()
        for key in self._client.scan_iter(match=_glob_escape(prefix) + "*"):
            backend_progress()
            found.append(key.decode() if isinstance(key, (bytes, bytearray)) else key)
        return found

    def probe(self) -> None:
        backend_progress()
        self._client.ping()


# --- ConfigMap backend (HLD 5.3.x) ---------------------------------------
#
# The default :class:`Store`: each key lives in the cluster's own state as one
# ConfigMap rather than in Redis. The handlers and wire format are unchanged --
# the backend is an install-wide, swappable component (HLD 5.2.3).

# ConfigMaps are managed objects we own; this label lets ``list_keys`` enumerate
# only ours, and the annotation carries the authoritative logical key (the
# object name is a sanitized + hashed derivative and is not reversible).
MANAGED_BY_LABEL = "app.kubernetes.io/managed-by"
MANAGED_BY_VALUE = "state-mirror"
KEY_ANNOTATION = "state-mirror.nvidia.com/key"
# State-sharing objects also say which deployment and owner they belong to, so
# a listing selects one owner's objects in the apiserver and never fetches the
# others'. ``kind`` marks control objects; a subscriber watches kind=manifest.
DEPLOYMENT_LABEL = "state-mirror.nvidia.com/deployment"
OWNER_LABEL = "state-mirror.nvidia.com/owner"
KIND_LABEL = "state-mirror.nvidia.com/kind"

# Field names within a ConfigMap object. The body is binary (base64 in the API,
# so arbitrary file bytes survive); the metadata is UTF-8 JSON.
BODY_FIELD = "body"
META_FIELD = "meta"

# Hard etcd object ceiling (~1 MiB). We fail closed *before* the apiserver would
# (HLD 5.2.3): a ConfigMap-eligible file that grows past this must move to Redis
# rather than silently stop mirroring.
DEFAULT_MAX_OBJECT_BYTES = 1024 * 1024

_NAME_SANITIZE_RE = re.compile(r"[^a-z0-9]+")
_NAME_PREFIX = "state-mirror-"
_DNS1123_MAX = 253
_HASH_LEN = 10


def configmap_name(key: str, prefix: str = _NAME_PREFIX) -> str:
    """Map a logical key to a deterministic, DNS-1123-valid ConfigMap name.

    Keys contain ``:`` and ``.`` which are not legal in an object name, so the
    key is lowercased and squeezed to ``[a-z0-9-]`` and a short hash of the
    *original* key is appended to keep names unique even after sanitization
    collisions. The original key is preserved verbatim in an annotation.
    """
    base = _NAME_SANITIZE_RE.sub("-", key.lower()).strip("-")
    digest = hashlib.sha1(key.encode("utf-8")).hexdigest()[:_HASH_LEN]
    keep = _DNS1123_MAX - len(prefix) - len(digest) - 1
    if len(base) > keep:
        base = base[:keep].strip("-")
    name = f"{prefix}{base}-{digest}" if base else f"{prefix}{digest}"
    return name


def owner_label_value(owner: str) -> str:
    """Owner as a label value: ``ufm`` or ``plugin.<name>`` (':' is not allowed)."""
    return owner.replace(":", ".")


def configmap_labels(key: str) -> dict[str, str]:
    """Labels of the ConfigMap that stores ``key``.

    A key of an ``entries`` classifier gets the managed-by label only, as before.
    """
    labels = {MANAGED_BY_LABEL: MANAGED_BY_VALUE}
    scope = keys.scope_of(key)
    if scope is not None:
        labels[DEPLOYMENT_LABEL] = scope.deployment_id
        if scope.owner is not None:
            labels[OWNER_LABEL] = owner_label_value(scope.owner)
        if scope.kind is not None:
            labels[KIND_LABEL] = scope.kind
    return labels


def list_selector(prefix: str) -> str:
    """Label selector for the keys under ``prefix``.

    When the prefix names a deployment and an owner the selector narrows to
    them; the caller still filters by the prefix itself.
    """
    selector = f"{MANAGED_BY_LABEL}={MANAGED_BY_VALUE}"
    scope = keys.scope_of(prefix)
    if scope is not None:
        selector += f",{DEPLOYMENT_LABEL}={scope.deployment_id}"
        if scope.owner is not None:
            selector += f",{OWNER_LABEL}={owner_label_value(scope.owner)}"
    return selector


_GLOB_SPECIAL = re.compile(r"([\\*?\[\]])")


def _glob_escape(text: str) -> str:
    """``text`` as a Redis MATCH pattern that matches only ``text`` itself."""
    return _GLOB_SPECIAL.sub(r"\\\1", text)


class ConfigMapApi(Protocol):
    """Namespace-bound, dict-oriented view of the K8s ConfigMap API.

    Kept deliberately tiny and free of kubernetes-client types so the store is
    unit testable with an in-memory fake. The real adapter (which translates to
    ``CoreV1Api`` and maps ``404 -> None``) lives in
    :mod:`state_mirror.k8s_client` and imports the client lazily.
    """

    def read_cm(self, name: str) -> Optional[dict]: ...

    def write_cm(
        self,
        name: str,
        *,
        labels: dict[str, str],
        annotations: dict[str, str],
        data: dict[str, str],
        binary_data: dict[str, str],
    ) -> None: ...

    def delete_cm(self, name: str) -> None: ...

    def list_cms(self, label_selector: str, *, metadata_only: bool = False) -> list[dict]: ...

    def probe_cms(self, label_selector: str) -> None: ...

    def watch_cms(self, label_selector: str, *, timeout_s: float) -> Iterator[Optional[dict]]:
        """Watch the objects ``label_selector`` selects, for at most ``timeout_s``.

        Yields ``None`` once, when the position of the watch is taken and the
        API server accepted the watch: every change after it is delivered. A
        watch that is refused raises before anything is yielded. Then one ``{"type", "name",
        "annotations"}`` per object that was created, changed or deleted. Ends
        when the API server ends the watch and raises when it fails.
        """
        ...

    def write_cm_cas(
        self,
        name: str,
        *,
        expected_resource_version: Optional[str],
        labels: dict[str, str],
        annotations: dict[str, str],
        data: dict[str, str],
        binary_data: dict[str, str],
    ) -> bool: ...


class ConfigMapStore(Store):
    """:class:`Store` backed by Kubernetes ConfigMaps: one object per key.

    Each logical key maps to one ConfigMap carrying the file bytes in
    ``binaryData[body]`` and the :class:`wire.Meta` JSON in ``data[meta]``;
    writing the single object is therefore naturally atomic for that key.
    Restore re-uses :func:`wire.verify_body`, so a ConfigMap-restored file is
    validated byte-for-byte exactly like a Redis-restored one.
    """

    def __init__(self, api: ConfigMapApi, *, max_object_bytes: int = DEFAULT_MAX_OBJECT_BYTES):
        self._api = api
        self._max = max_object_bytes
        self._read_failures = _ReadFailures()

    @property
    def api(self) -> ConfigMapApi:
        """The API the store writes through, for a watch of its objects."""
        return self._api

    def get(self, key: str) -> Optional[tuple[bytes, Meta]]:
        cm = self._read(key)
        if cm is None:
            return None
        meta = self._meta_of(cm)
        if meta is None:
            log.debug("%s present without metadata (bootstrap path)", key)
            return None  # value-only object or never fully written
        return wire.verify_body(self._body_of(cm), meta, key), meta

    def get_meta(self, key: str) -> Optional[Meta]:
        cm = self._read(key)
        return self._meta_of(cm) if cm is not None else None

    def put(self, key: str, body: bytes, meta: Meta) -> None:
        data, binary_data = self._encoded_fields(key, body, meta)

        try:
            self._api.write_cm(
                configmap_name(key),
                labels=configmap_labels(key),
                annotations={KEY_ANNOTATION: key},
                data=data,
                binary_data=binary_data,
            )
        except Exception as exc:
            reason = classify_k8s_error(exc)
            log.error(
                "configmap write failed for %s (%d bytes) [%s]: %s", key, len(body), reason, exc
            )
            raise wire.WireError(f"{key}: configmap write failed: {exc}", reason=reason) from exc
        log.debug("wrote configmap for %s (%d bytes)", key, len(body))

    def put_if_unchanged(
        self,
        key: str,
        expected: Optional[tuple[bytes, Meta]],
        body: bytes,
        meta: Meta,
        *,
        event: Optional[tuple[str, bytes]] = None,
    ) -> bool:
        # ``event`` is not used: a reader watches the ConfigMap itself, so the
        # write below is the announcement.
        current = self._read(key)
        if current is None:
            if expected is not None:
                return False
            resource_version = None
        else:
            current_meta = self._meta_of(current)
            if current_meta is None:
                raise wire.WireError(f"{key}: stored object is missing metadata")
            current_body = wire.verify_body(self._body_of(current), current_meta, key)
            if expected is None:
                return False
            expected_body, expected_meta = expected
            if current_body != expected_body or current_meta.to_json() != expected_meta.to_json():
                return False
            resource_version = current.get("resource_version")
            if not resource_version:
                raise wire.WireError(f"{key}: ConfigMap is missing resourceVersion")

        return self.put_at_version(key, body, meta, resource_version)

    def metadata_for_write(self, key: str) -> tuple[Optional[Meta], Optional[str]]:
        """One read for the content comparison and the subsequent conditional write."""
        current = self._read(key)
        if current is None:
            return None, None
        version = current.get("resource_version")
        if not version:
            raise wire.WireError(f"{key}: ConfigMap is missing resourceVersion")
        return self._meta_of(current), version

    def put_at_version(
        self, key: str, body: bytes, meta: Meta, resource_version: Optional[str]
    ) -> bool:
        """Create when absent, otherwise replace the exact version just read."""
        data, binary_data = self._encoded_fields(key, body, meta)
        try:
            return self._api.write_cm_cas(
                configmap_name(key),
                expected_resource_version=resource_version,
                labels=configmap_labels(key),
                annotations={KEY_ANNOTATION: key},
                data=data,
                binary_data=binary_data,
            )
        except Exception as exc:
            reason = classify_k8s_error(exc)
            raise wire.WireError(
                f"{key}: conditional ConfigMap write failed: {exc}", reason=reason
            ) from exc

    def delete(self, key: str) -> None:
        try:
            self._api.delete_cm(configmap_name(key))
        except Exception as exc:
            reason = classify_k8s_error(exc)
            if reason == "notfound":
                return  # already gone -> idempotent
            log.error("configmap delete failed for %s [%s]: %s", key, reason, exc)
            raise wire.WireError(f"{key}: configmap delete failed: {exc}", reason=reason) from exc
        log.info("deleted configmap for %s", key)

    def list_keys(self, prefix: str) -> list[str]:
        selector = list_selector(prefix)
        try:
            items = self._api.list_cms(selector, metadata_only=True)
        except Exception as exc:
            reason = classify_k8s_error(exc)
            log.error("configmap list failed [%s]: %s", reason, exc)
            raise wire.WireError(f"configmap list failed: {exc}", reason=reason) from exc
        keys: list[str] = []
        for cm in items:
            key = (cm.get("annotations") or {}).get(KEY_ANNOTATION)
            if key is not None and key.startswith(prefix):
                keys.append(key)
        return keys

    def probe(self) -> None:
        """Prove API/RBAC reachability without mutating cluster state."""
        selector = f"{MANAGED_BY_LABEL}={MANAGED_BY_VALUE}"
        try:
            self._api.probe_cms(selector)
        except Exception as exc:
            reason = classify_k8s_error(exc)
            raise wire.WireError(f"configmap probe failed: {exc}", reason=reason) from exc

    # --- internals -------------------------------------------------------

    def _encoded_fields(self, key: str, body: bytes, meta: Meta):
        b64 = base64.b64encode(body).decode("ascii")
        data = {META_FIELD: meta.to_json().decode("utf-8")}
        binary_data = {BODY_FIELD: b64}
        total = len(b64) + sum(len(field) + len(value) for field, value in data.items())
        if total > self._max:
            log.debug("%s encoded object %d bytes exceeds limit %d", key, total, self._max)
            raise wire.WireError(
                f"{key}: encoded object {total} bytes exceeds ConfigMap limit {self._max}",
                reason="toolarge",
            )
        return data, binary_data

    def _read(self, key: str) -> Optional[dict]:
        try:
            result = self._api.read_cm(configmap_name(key))
        except Exception as exc:
            reason = classify_k8s_error(exc)
            if reason != "notfound":
                self._read_failures.failed(key, reason, exc)
                raise wire.WireError(f"{key}: configmap read failed: {exc}", reason=reason) from exc
            result = None
        self._read_failures.succeeded(key)
        return result

    @staticmethod
    def _meta_of(cm: dict) -> Optional[Meta]:
        raw = (cm.get("data") or {}).get(META_FIELD)
        if raw is None:
            return None
        return Meta.from_json(raw.encode("utf-8") if isinstance(raw, str) else raw)

    @staticmethod
    def _body_of(cm: dict) -> Optional[bytes]:
        encoded = (cm.get("binary_data") or {}).get(BODY_FIELD)
        if encoded is None:
            return None
        return base64.b64decode(encoded)
