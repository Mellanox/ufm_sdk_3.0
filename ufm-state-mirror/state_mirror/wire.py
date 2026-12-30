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

"""Wire format for StateMirror <-> Redis (HLD 5.3.6).

Each classified file occupies two Redis keys:
    <key>        -> raw file bytes (byte-identical to the on-disk file)
    <key>:meta   -> JSON metadata (schema below)

The two keys are written together in a MULTI/EXEC transaction so a reader never
sees a body without its matching metadata. On restore the body is verified
against the metadata's content hash and format version, failing closed on any
mismatch.

This module is stdlib-only and takes a duck-typed Redis client (anything with
``get``, ``pipeline`` and ``delete``) so it is unit testable with a fake.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import logging
from dataclasses import dataclass
from typing import Any, Optional

from state_mirror.progress import backend_progress
from state_mirror.redis_errors import classify_redis_error

log = logging.getLogger(__name__)

# Bump only on a breaking change to the on-Redis layout. The init container
# refuses to restore a format it does not recognize (HLD 5.3.6 step 2).
FORMAT_VERSION = 1

META_SUFFIX = ":meta"


class WireError(Exception):
    """Raised on a corrupt / unrecognized / mismatched stored object.

    ``reason`` carries the classified Redis failure category (see
    :mod:`state_mirror.redis_errors`) when the error originated from a Redis
    operation, so the mirror loop can record it as a labeled metric. It is
    ``None`` for pure data-integrity failures (hash/size/format mismatch).
    """

    def __init__(self, *args, reason: str | None = None):
        super().__init__(*args)
        self.reason = reason


def meta_key(body_key: str) -> str:
    return f"{body_key}{META_SUFFIX}"


def content_hash(body: bytes) -> str:
    return "sha256:" + hashlib.sha256(body).hexdigest()


# ``schema_version`` of an object that carries the owner fields below.
SHARING_SCHEMA_VERSION = 2

# Metadata fields added for state sharing. They are written only when set, so an
# object of a classifier without an owner has byte-identical metadata to before.
_SHARING_FIELDS = (
    "deployment_id",
    "owner",
    "export",
    "path",
    "mode",
    "uid",
    "gid",
    "epoch",
    "revision",
)


@dataclass(frozen=True)
class Identity:
    """The deployment and the owner an object belongs to.

    ``owner`` is ``ufm`` or ``plugin:<name>``.
    """

    deployment_id: str
    owner: str


@dataclass
class Meta:
    """On-the-wire metadata stored next to each body (HLD 5.3.6).

    Two version fields are intentionally distinct:

    * ``format_version`` -- the **wire/layout** version, enforced on read:
      :func:`verify_body` refuses an object whose ``format_version`` is newer
      than this code supports (fail-closed, no silent downgrade). Bump it only
      on a breaking change to how the body/meta are laid out.
    * ``schema_version`` -- a softer **content-schema** marker. It is ``2`` when
      the object carries the owner fields (``deployment_id`` .. ``revision``)
      and ``1`` otherwise. Not gated on read: a reader ignores fields it does
      not know, so a release without these fields still restores the object.

    The owner fields say which deployment and owner wrote the object, which
    export and path (relative to the export root) it is, its permission bits,
    and the publisher epoch and export revision at the time of the write.
    """

    handler: str
    content_hash: str
    size_bytes: int
    ufm_version: str
    written_by: str
    schema_version: int = 1
    format_version: int = FORMAT_VERSION
    written_at: Optional[str] = None
    deployment_id: Optional[str] = None
    owner: Optional[str] = None
    export: Optional[str] = None
    path: Optional[str] = None
    mode: Optional[int] = None
    # Owner of the file, and mode and owner of the directories above it (path ->
    # {"mode", "uid", "gid"}). Restore applies them to what it creates.
    uid: Optional[int] = None
    gid: Optional[int] = None
    dirs: Optional[dict[str, dict[str, int]]] = None
    epoch: Optional[int] = None
    revision: Optional[int] = None

    @property
    def identity(self) -> Optional[Identity]:
        if self.deployment_id is None or self.owner is None:
            return None
        return Identity(self.deployment_id, self.owner)

    def to_json(self) -> bytes:
        payload = {
            "format_version": self.format_version,
            "ufm_version": self.ufm_version,
            "schema_version": self.schema_version,
            "handler": self.handler,
            "content_hash": self.content_hash,
            "size_bytes": self.size_bytes,
            "written_at": self.written_at or utcnow_iso(),
            "written_by": self.written_by,
        }
        for name in _SHARING_FIELDS:
            value = getattr(self, name)
            if value is not None:
                payload[name] = value
        if self.dirs:
            payload["dirs"] = self.dirs
        return json.dumps(payload, separators=(",", ":")).encode("utf-8")

    @staticmethod
    def from_json(raw: bytes) -> "Meta":
        try:
            data: dict[str, Any] = json.loads(raw)
        except (ValueError, TypeError) as exc:
            raise WireError(f"metadata is not valid JSON: {exc}") from exc
        try:
            return Meta(
                handler=data["handler"],
                content_hash=data["content_hash"],
                size_bytes=int(data["size_bytes"]),
                ufm_version=data.get("ufm_version", "unknown"),
                written_by=data.get("written_by", "unknown"),
                schema_version=int(data.get("schema_version", 1)),
                format_version=int(data["format_version"]),
                written_at=data.get("written_at"),
                deployment_id=_optional(data, "deployment_id", str),
                owner=_optional(data, "owner", str),
                export=_optional(data, "export", str),
                path=_optional(data, "path", str),
                mode=_optional(data, "mode", int),
                uid=_optional(data, "uid", int),
                gid=_optional(data, "gid", int),
                dirs=_dirs(data.get("dirs")),
                epoch=_optional(data, "epoch", int),
                revision=_optional(data, "revision", int),
            )
        except KeyError as exc:
            raise WireError(f"metadata missing required field: {exc}") from exc
        except (TypeError, ValueError) as exc:
            raise WireError(f"metadata has a malformed field: {exc}") from exc


def _optional(data: dict[str, Any], name: str, kind: type) -> Any:
    value = data.get(name)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, kind):
        raise ValueError(f"'{name}' must be {kind.__name__}, got {value!r}")
    return value


def _dirs(value: Any) -> Optional[dict[str, dict[str, int]]]:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError(f"'dirs' must be an object, got {value!r}")
    for path, item in value.items():
        if not isinstance(item, dict):
            raise ValueError(f"'dirs' item {path!r} must be an object")
        for name in ("mode", "uid", "gid"):
            if name in item and (isinstance(item[name], bool) or not isinstance(item[name], int)):
                raise ValueError(f"'dirs' item {path!r} has a malformed {name}")
    return value


def build_meta(
    body: bytes,
    handler: str,
    ufm_version: str,
    written_by: str,
    *,
    identity: Optional[Identity] = None,
    export: Optional[str] = None,
    path: Optional[str] = None,
    mode: Optional[int] = None,
    uid: Optional[int] = None,
    gid: Optional[int] = None,
    dirs: Optional[dict[str, dict[str, int]]] = None,
    epoch: Optional[int] = None,
    revision: Optional[int] = None,
) -> Meta:
    """Metadata for ``body``. With ``identity`` the object carries the owner fields."""
    meta = Meta(
        handler=handler,
        content_hash=content_hash(body),
        size_bytes=len(body),
        ufm_version=ufm_version,
        written_by=written_by,
    )
    if identity is not None:
        meta.schema_version = SHARING_SCHEMA_VERSION
        meta.deployment_id = identity.deployment_id
        meta.owner = identity.owner
        meta.export = export
        meta.path = path
        meta.mode = mode
        meta.uid = uid
        meta.gid = gid
        meta.dirs = dirs or None
        meta.epoch = epoch
        meta.revision = revision
    return meta


def verify_identity(
    meta: Meta, key: str, expected: Identity, *, allow_unowned: bool = False
) -> None:
    """Refuse an object that belongs to another deployment or another owner.

    A read by key cannot return another owner's object as long as keys are built
    correctly, so this is the check that catches a wrong key, a copied object or
    two deployments configured with one ID. ``allow_unowned`` accepts an object
    without the owner fields: one written before state sharing, which an owner
    restores once from its old key. A subscriber never passes it.
    """
    if meta.identity is None:
        if allow_unowned:
            return
        log.error("%s: stored object has no owner or deployment", key)
        raise WireError(f"{key}: stored object has no owner or deployment in its metadata")
    if meta.deployment_id != expected.deployment_id:
        log.error(
            "%s belongs to deployment %s, expected %s",
            key,
            meta.deployment_id,
            expected.deployment_id,
        )
        raise WireError(
            f"{key}: object belongs to deployment {meta.deployment_id!r}, "
            f"expected {expected.deployment_id!r}"
        )
    if meta.owner != expected.owner:
        log.error("%s belongs to owner %s, expected %s", key, meta.owner, expected.owner)
        raise WireError(
            f"{key}: object belongs to owner {meta.owner!r}, expected {expected.owner!r}"
        )


def write_pair(client: Any, body_key: str, body: bytes, meta: Meta) -> None:
    """Atomically SET <key> and <key>:meta (HLD 5.3.6).

    Wraps the underlying client error in a WireError so callers get a single,
    well-typed failure with the key for context.
    """
    try:
        pipe = client.pipeline(transaction=True)
        pipe.set(body_key, body)
        pipe.set(meta_key(body_key), meta.to_json())
        backend_progress()
        pipe.execute()
    except Exception as exc:  # redis.RedisError, connection drops, etc.
        reason = classify_redis_error(exc)
        log.error(
            "write_pair failed for %s (%d bytes) [%s]: %s",
            body_key,
            meta.size_bytes,
            reason,
            exc,
        )
        raise WireError(f"{body_key}: write failed: {exc}", reason=reason) from exc
    log.debug("wrote %s (%d bytes, %s)", body_key, meta.size_bytes, meta.content_hash)


def delete_pair(client: Any, body_key: str) -> None:
    """Atomically DEL <key> and <key>:meta (HLD 5.3.9)."""
    try:
        pipe = client.pipeline(transaction=True)
        pipe.delete(body_key)
        pipe.delete(meta_key(body_key))
        backend_progress()
        pipe.execute()
    except Exception as exc:
        reason = classify_redis_error(exc)
        log.error("delete_pair failed for %s [%s]: %s", body_key, reason, exc)
        raise WireError(f"{body_key}: delete failed: {exc}", reason=reason) from exc
    log.info("deleted key pair for %s", body_key)


def _ensure_supported_format(meta: Meta, key: str) -> None:
    """Refuse a stored object whose format is newer than this code supports.

    Factored out so :func:`read_and_verify` can fail closed *before* fetching a
    possibly large body, while :func:`verify_body` runs it only after the cheap
    ``body is None`` presence check (HLD 5.3.6).
    """
    if meta.format_version > FORMAT_VERSION:
        log.error(
            "%s stored format_version %d newer than supported %d",
            key,
            meta.format_version,
            FORMAT_VERSION,
        )
        raise WireError(
            f"{key}: stored format_version {meta.format_version} is newer "
            f"than supported {FORMAT_VERSION} (refusing downgrade)"
        )


def verify_body(body: Optional[bytes], meta: Meta, key: str) -> bytes:
    """Verify a body against its metadata, failing closed (HLD 5.3.6).

    Backend-neutral: used by every :mod:`state_mirror.store` backend (Redis or
    ConfigMap) so a restored object is validated identically regardless of where
    it was stored. Checks presence, format version, content hash and size -- the
    cheap ``body is None`` check comes first so a missing body reports the right
    error even when the metadata also carries an unsupported format version.
    Returns the verified body or raises :class:`WireError` (with no ``reason`` --
    these are data-integrity failures, not transport failures).
    """
    if body is None:
        log.error("%s: metadata present but body missing", key)
        raise WireError(f"{key}: metadata present but body key missing")
    _ensure_supported_format(meta, key)

    actual = content_hash(body)
    if actual != meta.content_hash:
        log.error(
            "%s content hash mismatch (stored %s, computed %s)", key, meta.content_hash, actual
        )
        raise WireError(
            f"{key}: content hash mismatch (stored {meta.content_hash}, computed {actual})"
        )
    if len(body) != meta.size_bytes:
        log.error("%s size mismatch (stored %d, got %d)", key, meta.size_bytes, len(body))
        raise WireError(f"{key}: size mismatch (stored {meta.size_bytes}, got {len(body)})")
    log.debug("verified %s (%d bytes, %s)", key, meta.size_bytes, meta.content_hash)
    return body


def read_and_verify(client: Any, body_key: str) -> Optional[tuple[bytes, Meta]]:
    """Read body+meta, fail closed on any inconsistency (HLD 5.3.6).

    Returns ``None`` when the key has never been written (meta absent) so the
    caller can fall back to first-install bootstrap (HLD 5.3.8). Raises
    ``WireError`` on a present-but-corrupt object.
    """
    try:
        backend_progress()
        raw_meta = client.get(meta_key(body_key))
    except Exception as exc:
        reason = classify_redis_error(exc)
        raise WireError(f"{body_key}: metadata read failed: {exc}", reason=reason) from exc
    if raw_meta is None:
        log.debug("%s has no metadata in Redis (bootstrap path)", body_key)
        return None  # never written -> bootstrap path

    meta = Meta.from_json(raw_meta)
    # Refuse a too-new format before fetching the (possibly large) body. Checked
    # directly (not via verify_body(None, ...)) because verify_body now tests
    # body presence first, which would otherwise mask this format error here.
    _ensure_supported_format(meta, body_key)

    try:
        backend_progress()
        # Keep the cheap format guard above, but reread metadata together with
        # the body. Atomic writes alone cannot make two separate GETs coherent.
        pipe = client.pipeline(transaction=True)
        pipe.get(meta_key(body_key))
        pipe.get(body_key)
        raw_meta, body = pipe.execute()
    except Exception as exc:
        reason = classify_redis_error(exc)
        raise WireError(f"{body_key}: body read failed: {exc}", reason=reason) from exc
    if raw_meta is None:
        if body is not None:
            raise WireError(f"{body_key}: body exists without metadata")
        return None
    meta = Meta.from_json(raw_meta)
    _ensure_supported_format(meta, body_key)
    return verify_body(body, meta, body_key), meta


def utcnow_iso() -> str:
    return (
        datetime.datetime.now(datetime.timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )
