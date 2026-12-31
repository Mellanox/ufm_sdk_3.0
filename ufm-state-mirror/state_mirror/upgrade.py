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

"""Transactional StateMirror handoff for UFM no-PVC upgrades.

``preflight`` runs while the old UFM pod is still alive.  It proves that the
durable backend is readable, resolves one authoritative source version, and
writes the old Helm-owned ``gv.cfg`` plus the classifier preserve list to a
handoff ConfigMap.  ``commit`` runs only after UFM's migration and records the
new version in the durable backend before marking the handoff committed.

The order is intentional: a failure after the manifest write is retryable, but
a handoff must never say ``committed`` before the durable manifest exists.
"""

from __future__ import annotations

import argparse
import base64
import datetime
import json
import logging
import os
import re
import shlex
import sys
import uuid
from dataclasses import dataclass
from typing import Optional, Protocol

from state_mirror import identity, inventory, keys, wire
from state_mirror.backends import Backend, backend_from_env, build_store
from state_mirror.classifier import NAME_RE, Classifier, Entry
from state_mirror.index import Claims, default_claimant
from state_mirror.k8s_client import configmap_api_from_env, detect_namespace
from state_mirror.logconfig import setup_logging
from state_mirror.store import DEPLOYMENT_LABEL, Store

log = logging.getLogger(__name__)

FILES_ROOT = "/opt/ufm/files"
HELM_OWNED_PATHS = (
    f"{FILES_ROOT}/conf/gv.cfg",
    f"{FILES_ROOT}/ufm_version",
    f"{FILES_ROOT}/.helm_config_checksum",
)

MANIFEST_KEY = keys.LEGACY_UPGRADE_KEY
DEPLOYMENT_ENV = "STATE_MIRROR_DEPLOYMENT_ID"
CONFIRM_LEGACY_ENV = "STATE_MIRROR_CONFIRM_LEGACY_UPGRADE"
MANIFEST_SCHEMA_VERSION = 1
MANIFEST_HANDLER = "upgrade_manifest"
HANDOFF_LABEL = "state-mirror.nvidia.com/upgrade-handoff"
HANDOFF_LABEL_VALUE = "true"
HANDOFF_SELECTOR = f"{HANDOFF_LABEL}={HANDOFF_LABEL_VALUE}"
HANDOFF_DIR_ENV = "STATE_MIRROR_UPGRADE_HANDOFF_DIR"
HANDOFF_NAME_ENV = "STATE_MIRROR_HANDOFF_CONFIGMAP"
DEFAULT_HANDOFF_DIR = "/var/run/state-mirror-upgrade"
TARGET_VERSION_ENV = "STATE_MIRROR_TARGET_VERSION"

_VERSION_RE = re.compile(r"^[0-9]+(?:\.[0-9]+)*(?:[-+][0-9A-Za-z][0-9A-Za-z.-]*)?$")
_OPERATION_ID_RE = re.compile(r"^[0-9a-f]{32}$")


class UpgradeError(RuntimeError):
    """An unsafe or inconsistent upgrade state was detected."""


class ConfigMapApi(Protocol):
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

    def list_cms(self, label_selector: str) -> list[dict]: ...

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


@dataclass(frozen=True)
class UpgradeManifest:
    source_version: str
    target_version: str
    operation_id: str
    committed_at: str
    schema_version: int = MANIFEST_SCHEMA_VERSION

    def to_bytes(self) -> bytes:
        return json.dumps(
            {
                "schema_version": self.schema_version,
                "source_version": self.source_version,
                "target_version": self.target_version,
                "operation_id": self.operation_id,
                "committed_at": self.committed_at,
            },
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")

    @staticmethod
    def from_bytes(raw: bytes) -> "UpgradeManifest":
        try:
            data = json.loads(raw)
            manifest = UpgradeManifest(
                schema_version=int(data["schema_version"]),
                source_version=_validated_version(data["source_version"], "manifest source"),
                target_version=_validated_version(data["target_version"], "manifest target"),
                operation_id=_validated_operation_id(data["operation_id"]),
                committed_at=_validated_timestamp(data["committed_at"]),
            )
        except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
            raise UpgradeError(f"durable upgrade manifest is corrupt: {exc}") from exc
        if manifest.schema_version != MANIFEST_SCHEMA_VERSION:
            raise UpgradeError(
                "unsupported durable upgrade manifest schema "
                f"{manifest.schema_version} (expected {MANIFEST_SCHEMA_VERSION})"
            )
        if compare_versions(manifest.source_version, manifest.target_version) > 0:
            raise UpgradeError("durable upgrade manifest records a downgrade")
        return manifest


@dataclass(frozen=True)
class UpgradeTransaction:
    source_version: str
    target_version: str
    operation_id: str


def _utcnow_iso() -> str:
    return (
        datetime.datetime.now(datetime.timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _validated_version(value: object, description: str) -> str:
    if not isinstance(value, str) or not _VERSION_RE.fullmatch(value.strip()):
        raise UpgradeError(f"{description} version is missing or invalid: {value!r}")
    return value.strip()


def _validated_operation_id(value: object) -> str:
    if not isinstance(value, str) or not _OPERATION_ID_RE.fullmatch(value):
        raise UpgradeError(f"invalid StateMirror operation ID: {value!r}")
    return value


def _validated_timestamp(value: object, description: str = "manifest") -> str:
    if not isinstance(value, str) or not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", value
    ):
        raise UpgradeError(f"invalid {description} timestamp: {value!r}")
    try:
        datetime.datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError as exc:
        raise UpgradeError(f"invalid {description} timestamp: {value!r}") from exc
    return value


def _version_parts(value: str) -> tuple[tuple[int, ...], Optional[str]]:
    value = _validated_version(value, "UFM")
    release, sep, suffix = value.partition("-")
    if not sep:
        release, _plus, suffix = value.partition("+")
        suffix = None  # build metadata does not affect ordering
    parts = tuple(int(part) for part in release.split("."))
    while len(parts) > 1 and parts[-1] == 0:
        parts = parts[:-1]
    return parts, suffix or None


def compare_versions(left: str, right: str) -> int:
    """Compare strict numeric UFM versions, with a suffix treated as pre-release."""
    left_release, left_suffix = _version_parts(left)
    right_release, right_suffix = _version_parts(right)
    width = max(len(left_release), len(right_release))
    left_release += (0,) * (width - len(left_release))
    right_release += (0,) * (width - len(right_release))
    if left_release != right_release:
        return -1 if left_release < right_release else 1
    if left_suffix == right_suffix:
        return 0
    if left_suffix is None:
        return 1
    if right_suffix is None:
        return -1
    left_tokens = tuple(_natural_tokens(left_suffix))
    right_tokens = tuple(_natural_tokens(right_suffix))
    if left_tokens != right_tokens:
        return -1 if left_tokens < right_tokens else 1
    left_normalized = left_suffix.lower()
    right_normalized = right_suffix.lower()
    if left_normalized == right_normalized:
        return 0
    return -1 if left_normalized < right_normalized else 1


def _natural_tokens(value: str):
    for token in re.findall(r"[0-9]+|[A-Za-z]+", value.lower()):
        yield (0, int(token)) if token.isdigit() else (1, token)


def preserve_paths(classifier: Classifier) -> list[str]:
    """Return canonical classifier paths relative to ``/opt/ufm/files``."""
    root = os.path.realpath(FILES_ROOT)
    paths: set[str] = set()
    for entry in classifier.entries:
        path = os.path.realpath(entry.path)
        try:
            relative = os.path.relpath(path, root)
        except ValueError as exc:
            raise UpgradeError(f"classifier path is outside {FILES_ROOT}: {entry.path}") from exc
        if relative in (".", "..") or relative.startswith(".." + os.sep):
            raise UpgradeError(f"classifier path is outside {FILES_ROOT}: {entry.path}")
        paths.add(relative.replace(os.sep, "/"))
    return sorted(paths)


def validate_path_ownership(classifier: Classifier) -> None:
    """Reject classifier entries that can own files controlled by Helm/UFM."""
    conflicts: list[str] = []
    reserved = {MANIFEST_KEY, keys.upgrade_key(classifier.deployment_id)}
    reserved.update(wire.meta_key(key) for key in tuple(reserved))
    for entry in classifier.entries:
        for owned in HELM_OWNED_PATHS:
            if _entry_owns_path(entry, owned):
                conflicts.append(f"{entry.path} overlaps Helm-owned {owned}")
        key = entry.redis_key_prefix if entry.is_directory else entry.redis_key
        assert key is not None
        for candidate in (key, entry.legacy_key):
            if candidate is None:
                continue
            scope = keys.scope_of(candidate)
            if (
                (scope and scope.kind == keys.KIND_UPGRADE)
                or (
                    entry.is_directory
                    and any(
                        candidate.startswith(item) or item.startswith(candidate)
                        for item in reserved
                    )
                )
                or (not entry.is_directory and candidate in reserved)
            ):
                conflicts.append(f"backend key {candidate!r} overlaps the durable upgrade manifest")
    if conflicts:
        raise UpgradeError("classifier/Helm path ownership conflict: " + "; ".join(conflicts))


def _entry_owns_path(entry: Entry, candidate: str) -> bool:
    entry_path = os.path.realpath(entry.path)
    candidate_path = os.path.realpath(candidate)
    if entry_path == candidate_path:
        return True
    if not entry.is_directory:
        return False
    try:
        relative = os.path.relpath(candidate_path, entry_path)
    except ValueError:
        return False
    if relative == ".." or relative.startswith(".." + os.sep):
        return False
    return entry.recursive or os.sep not in relative


def _load_manifest_record(
    store: Store,
    key: str,
) -> tuple[Optional[UpgradeManifest], Optional[tuple[bytes, wire.Meta]]]:
    result = store.get(key)
    if result is None:
        listed = set(store.list_keys(key))
        if key in listed or wire.meta_key(key) in listed:
            raise UpgradeError("durable upgrade manifest is missing body or metadata")
        return None, None
    body, meta = result
    if meta.handler != MANIFEST_HANDLER:
        raise UpgradeError(f"durable upgrade manifest has unexpected handler {meta.handler!r}")
    manifest = UpgradeManifest.from_bytes(body)
    if meta.ufm_version != manifest.target_version:
        raise UpgradeError("durable upgrade manifest metadata version is inconsistent")
    return manifest, (body, meta)


def load_manifest(store: Store, deployment_id: Optional[str] = None) -> Optional[UpgradeManifest]:
    return _load_manifest_record(store, keys.upgrade_key(deployment_id))[0]


def initialize_manifest(
    store: Store, deployment_id: Optional[str], version: str, operation_id: Optional[str] = None
) -> None:
    """Record a baseline when no migration is needed. Never replace an existing record."""
    version = _validated_version(version, "initial")
    manifest = UpgradeManifest(version, version, operation_id or uuid.uuid4().hex, _utcnow_iso())
    body = manifest.to_bytes()
    meta = wire.build_meta(body, MANIFEST_HANDLER, version, "state-mirror:upgrade")
    if not store.put_if_unchanged(keys.upgrade_key(deployment_id), None, body, meta):
        raise UpgradeError("durable upgrade manifest changed during initialization")


def _entry_store_keys(raw_keys: set[str], entry: Entry) -> set[str]:
    """Stored objects of ``entry``, under its key and under its old key (1.3).

    A version 2 classifier names the key its path had in the ``entries``
    classifier. Until the sidecar has republished the state, the old objects are
    the only ones that carry the UFM version that wrote it.
    """
    key = entry.redis_key_prefix if entry.is_directory else entry.redis_key
    assert key is not None
    found = _stored_keys(raw_keys, key, entry.is_directory)
    if entry.legacy_key is not None:
        # As restore reads them: an old prefix can be the beginning of an
        # owner's prefix, and what that owner published is not old state.
        found |= {
            stored
            for stored in _stored_keys(raw_keys, entry.legacy_key, entry.is_directory)
            if keys.scope_of(stored) is None
        }
    return found


def _stored_keys(raw_keys: set[str], key: str, is_directory: bool) -> set[str]:
    if is_directory:
        return {
            candidate[: -len(wire.META_SUFFIX)]
            if candidate[len(key) :].endswith(wire.META_SUFFIX)
            else candidate
            for candidate in raw_keys
            if candidate.startswith(key)
            if candidate != MANIFEST_KEY and candidate != wire.meta_key(MANIFEST_KEY)
        }
    if key in raw_keys or wire.meta_key(key) in raw_keys:
        return {key}
    return set()


def resolve_legacy_source_version(
    store: Store,
    classifier: Classifier,
    *,
    missing_handoff: bool = False,
    committed_version: Optional[str] = None,
) -> Optional[str]:
    """Resolve the source version from verified legacy classifier objects.

    Each object records the UFM version that last wrote it, and the sidecar only
    rewrites an object whose content changed.  A backend that has served more
    than one UFM release therefore legitimately holds several version stamps.
    The most recently written stamp is the version the durable state was last
    maintained by; an older stamp only means "unchanged since".  Missing
    optional classifier objects are valid.  Any object which is present must
    have a valid body/metadata pair.  No objects means this is genuinely fresh
    durable state.  Once a transaction commits, the manifest is authoritative
    and this legacy resolution path is no longer used. When checking a
    committed version, validate all files but resolve the version only
    from keys owned by this deployment.
    """
    candidates: list[tuple[str, str]] = []
    raw_keys = set(store.list_keys(""))
    for entry in classifier.entries:
        for key in sorted(_entry_store_keys(raw_keys, entry)):
            result = store.get(key)
            if result is None:
                raise UpgradeError(f"persisted object {key!r} is missing metadata")
            _body, meta = result
            version = _validated_version(meta.ufm_version, f"persisted object {key!r}")
            stamp = (
                ""
                if meta.written_at is None
                else _validated_timestamp(meta.written_at, f"persisted object {key!r}")
            )
            if committed_version:
                if compare_versions(version, committed_version) > 0:
                    raise UpgradeError("stored files are newer than the committed upgrade handoff")
                # A legacyKey can be shared. Only this deployment's own
                # files can independently corroborate an unscoped handoff.
                if keys.scope_of(key) is None:
                    continue
            candidates.append((stamp, version))
    if not candidates:
        return None
    if (
        missing_handoff
        and classifier.deployment_id
        and (MANIFEST_KEY in raw_keys or wire.meta_key(MANIFEST_KEY) in raw_keys)
    ):
        raise UpgradeError(
            "legacy upgrade record and stored files found without a release handoff. "
            "Recover the matching handoff before upgrading"
        )
    newest = max(stamp for stamp, _version in candidates)
    resolved = ""
    for stamp, version in candidates:
        if stamp == newest and (not resolved or compare_versions(version, resolved) > 0):
            resolved = version
    distinct = sorted({version for _stamp, version in candidates})
    if len(distinct) > 1:
        log.info(
            "durable state spans UFM versions %s; migrating from the most recently written %s",
            ", ".join(distinct),
            resolved,
        )
    return resolved


def _parse_env(raw: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for number, line in enumerate(raw.splitlines(), 1):
        if not line:
            continue
        if "=" not in line:
            raise UpgradeError(f"invalid upgrade.env line {number}")
        key, value = line.split("=", 1)
        if not key or key in values or not re.fullmatch(r"[A-Z0-9_]+", key):
            raise UpgradeError(f"invalid or duplicate upgrade.env key on line {number}")
        values[key] = value
    return values


def _validate_handoff_payload(data: object) -> dict[str, str]:
    if not isinstance(data, dict):
        raise UpgradeError("handoff ConfigMap data is missing or invalid")
    raw = data.get("upgrade.env")
    if not isinstance(raw, str):
        raise UpgradeError("handoff ConfigMap is missing text key 'upgrade.env'")
    values = _parse_env(raw)
    mode = values.get("STATE_MIRROR_UPGRADE_MODE")
    common = {
        "STATE_MIRROR_UPGRADE_MODE",
        "STATE_MIRROR_TARGET_VERSION",
        "STATE_MIRROR_OPERATION_ID",
    }
    if mode == "upgrade":
        expected_env = common | {"STATE_MIRROR_SOURCE_VERSION"}
        expected_files = {"upgrade.env", "source-gv.cfg", "preserve-paths.txt"}
    elif mode in ("fresh", "committed"):
        expected_env = common
        expected_files = {"upgrade.env"}
    else:
        raise UpgradeError(f"handoff ConfigMap has unsupported mode {mode!r}")
    if set(values) != expected_env:
        raise UpgradeError(f"handoff {mode} environment keys are invalid: {sorted(values)!r}")
    if set(data) != expected_files or any(not isinstance(data[name], str) for name in data):
        raise UpgradeError(f"handoff {mode} payload files are invalid: {sorted(map(str, data))!r}")
    _validated_version(values["STATE_MIRROR_TARGET_VERSION"], "handoff target")
    _validated_operation_id(values["STATE_MIRROR_OPERATION_ID"])
    if mode == "upgrade":
        _validated_version(values["STATE_MIRROR_SOURCE_VERSION"], "handoff source")
    return values


def _upgrade_env(transaction: UpgradeTransaction, mode: str = "upgrade") -> str:
    lines = [f"STATE_MIRROR_UPGRADE_MODE={mode}"]
    if mode == "upgrade":
        lines.append(f"STATE_MIRROR_SOURCE_VERSION={transaction.source_version}")
    lines.extend(
        [
            f"STATE_MIRROR_TARGET_VERSION={transaction.target_version}",
            f"STATE_MIRROR_OPERATION_ID={transaction.operation_id}",
        ]
    )
    return "\n".join(lines) + "\n"


def _handoff_data(
    mode: str,
    transaction: UpgradeTransaction,
    *,
    source_gv: Optional[str] = None,
    paths: Optional[list[str]] = None,
) -> dict[str, str]:
    if mode in ("fresh", "committed"):
        return {"upgrade.env": _upgrade_env(transaction, mode=mode)}
    assert source_gv is not None
    assert paths is not None
    return {
        "upgrade.env": _upgrade_env(transaction),
        "source-gv.cfg": source_gv,
        "preserve-paths.txt": "".join(f"{path}\n" for path in paths),
    }


def _read_source_gv(api: ConfigMapApi, name: str, key: str) -> str:
    cm = api.read_cm(name)
    if cm is None:
        raise UpgradeError(f"source gv.cfg ConfigMap {name!r} does not exist")
    value = (cm.get("data") or {}).get(key)
    if isinstance(value, str):
        return value
    encoded = (cm.get("binary_data") or {}).get(key)
    if isinstance(encoded, str):
        try:
            return base64.b64decode(encoded, validate=True).decode("utf-8")
        except ValueError as exc:
            raise UpgradeError(
                f"source ConfigMap {name!r} key {key!r} is not decodable UTF-8 text: {exc}"
            ) from exc
    raise UpgradeError(f"source ConfigMap {name!r} is missing text key {key!r}")


def _handoff_labels(deployment_id: Optional[str]) -> dict[str, str]:
    # Older images validate the exact upgrade.env keys of every handoff.
    labels = {HANDOFF_LABEL: HANDOFF_LABEL_VALUE}
    if deployment_id is not None:
        labels[DEPLOYMENT_LABEL] = deployment_id
    return labels


def _handoff_scope(cm: dict) -> Optional[str]:
    deployment = (cm.get("labels") or {}).get(DEPLOYMENT_LABEL)
    if deployment is not None and not NAME_RE.fullmatch(deployment):
        raise UpgradeError("invalid handoff deployment ID")
    return deployment


def _handoffs(api: ConfigMapApi, expected_name: Optional[str] = None) -> list[dict]:
    """Redis charts supply the one handoff name, avoiding namespace-wide reads.

    Older charts keep the global conflict check until they supply a name.
    ConfigMap-backed state already requires namespace-wide inventory access.
    """
    name = os.environ.get(HANDOFF_NAME_ENV)
    if not name:
        return api.list_cms(HANDOFF_SELECTOR)
    if expected_name is not None and name != expected_name:
        raise UpgradeError(f"{HANDOFF_NAME_ENV} conflicts with requested handoff {expected_name!r}")
    cm = api.read_cm(name)
    if cm is None:
        return []
    if (cm.get("labels") or {}).get(HANDOFF_LABEL) != HANDOFF_LABEL_VALUE:
        raise UpgradeError(f"ConfigMap {name!r} is not a StateMirror upgrade handoff")
    return [cm]


def _operation_for_preflight(
    api: ConfigMapApi,
    handoff_name: str,
    mode: str,
    source_version: str,
    target_version: str,
    requested_operation_id: Optional[str],
    deployment_id: Optional[str],
    source_gv: Optional[str] = None,
    paths: Optional[list[str]] = None,
) -> tuple[str, Optional[str]]:
    """Reuse an identical retry and reject active conflicts in the same deployment."""
    named_handoff = None
    for existing in _handoffs(api, handoff_name):
        scope = _handoff_scope(existing)
        if existing.get("name") == handoff_name:
            named_handoff = existing
        elif scope != deployment_id:
            continue
        values = _validate_handoff_payload(existing.get("data"))
        live_mode = values["STATE_MIRROR_UPGRADE_MODE"]
        if scope != deployment_id:
            # Only the named handoff may cross scopes during an ID change.
            if live_mode != "committed":
                raise UpgradeError("finish the pending upgrade before changing deployment")
            if compare_versions(values["STATE_MIRROR_TARGET_VERSION"], target_version) > 0:
                raise UpgradeError("downgrade refused across deployments")
            continue
        if live_mode == "committed":
            if existing.get("name") != handoff_name:
                continue
            live_operation = values["STATE_MIRROR_OPERATION_ID"]
            live_target = values["STATE_MIRROR_TARGET_VERSION"]
            if mode == "committed":
                if requested_operation_id != live_operation or live_target != target_version:
                    raise UpgradeError("committed handoff conflicts with durable manifest")
                transaction = UpgradeTransaction(source_version, target_version, live_operation)
                if (existing.get("data") or {}) != _handoff_data(mode, transaction):
                    raise UpgradeError("committed handoff payload is inconsistent")
                return live_operation, _resource_version(existing)
            if live_target == target_version:
                raise UpgradeError("committed handoff conflicts with requested transaction")
            continue
        operation_id = values["STATE_MIRROR_OPERATION_ID"]
        if existing.get("name") != handoff_name:
            raise UpgradeError(
                "active upgrade handoff "
                f"{existing.get('name')!r} conflicts with {handoff_name!r}"
            )
        if mode == "committed":
            if (
                requested_operation_id == operation_id
                and values["STATE_MIRROR_TARGET_VERSION"] == target_version
            ):
                return operation_id, _resource_version(existing)
            raise UpgradeError("active handoff conflicts with committed transaction")
        identity = (
            live_mode,
            values.get("STATE_MIRROR_SOURCE_VERSION") if live_mode == "upgrade" else "",
            values["STATE_MIRROR_TARGET_VERSION"],
        )
        requested = (mode, source_version if mode == "upgrade" else "", target_version)
        if identity != requested:
            raise UpgradeError(
                "existing handoff conflicts with requested transaction: "
                f"stored={identity!r}, requested={requested!r}"
            )
        if requested_operation_id is not None and requested_operation_id != operation_id:
            raise UpgradeError("requested operation ID conflicts with existing handoff")
        transaction = UpgradeTransaction(source_version, target_version, operation_id)
        expected_data = _handoff_data(mode, transaction, source_gv=source_gv, paths=paths)
        if (existing.get("data") or {}) != expected_data:
            raise UpgradeError("existing handoff payload conflicts with requested transaction")
        return operation_id, _resource_version(existing)
    resource_version = _resource_version(named_handoff) if named_handoff is not None else None
    return _validated_operation_id(requested_operation_id or uuid.uuid4().hex), resource_version


def _resource_version(configmap: dict) -> str:
    value = configmap.get("resource_version")
    if not isinstance(value, str) or not value:
        raise UpgradeError(f"ConfigMap {configmap.get('name')!r} is missing resourceVersion")
    return value


def _write_preflight_handoff(
    api: ConfigMapApi,
    *,
    handoff_name: str,
    mode: str,
    source_version: str,
    target_version: str,
    requested_operation_id: Optional[str],
    deployment_id: Optional[str],
    source_gv: Optional[str] = None,
    paths: Optional[list[str]] = None,
) -> UpgradeTransaction:
    operation_id = requested_operation_id
    for _attempt in range(3):
        operation_id, resource_version = _operation_for_preflight(
            api,
            handoff_name,
            mode,
            source_version,
            target_version,
            operation_id,
            deployment_id,
            source_gv,
            paths,
        )
        transaction = UpgradeTransaction(source_version, target_version, operation_id)
        data = _handoff_data(mode, transaction, source_gv=source_gv, paths=paths)
        if api.write_cm_cas(
            handoff_name,
            expected_resource_version=resource_version,
            labels=_handoff_labels(deployment_id),
            annotations={},
            data=data,
            binary_data={},
        ):
            return transaction
    raise UpgradeError("handoff ConfigMap changed during preflight")


def _missing_manifest(name: Optional[str]) -> UpgradeError:
    target = shlex.quote(name) if name else f"-l {shlex.quote(HANDOFF_SELECTOR)}"
    return UpgradeError(
        "committed handoff has no durable upgrade manifest. Inspect with "
        f"kubectl -n {shlex.quote(detect_namespace())} get configmap {target} -o yaml. "
        "For a live deployment check backend selection and recover the original state. "
        "Do not delete shared metadata. See StateMirror README, Stale handoff recovery."
    )


def _preflight_source(
    store: Store, api: ConfigMapApi, handoff_name: str, classifier: Classifier
) -> tuple[Optional[UpgradeManifest], Optional[str]]:
    """Check the release handoff before trusting a version from another key layout."""
    deployment_id = classifier.deployment_id
    manifest = load_manifest(store, deployment_id)
    handoff = next(
        (cm for cm in _handoffs(api, handoff_name) if cm.get("name") == handoff_name), None
    )
    if handoff is None:
        return manifest, manifest.target_version if manifest else resolve_legacy_source_version(
            store, classifier, missing_handoff=True
        )

    values = _validate_handoff_payload(handoff.get("data"))
    previous = _handoff_scope(handoff)
    mode = values["STATE_MIRROR_UPGRADE_MODE"]
    if mode != "committed" and previous != deployment_id:
        raise UpgradeError("finish the pending upgrade before changing deployment")
    if mode == "committed" and previous == deployment_id:
        if manifest is None:
            raise _missing_manifest(handoff_name)
        _check_committed(handoff, manifest)
    if manifest:
        return manifest, manifest.target_version

    # A switch to another ID or back to entries uses the destination files.
    # Only an old unlabelled transaction can supply a migration baseline.
    baseline = None
    if deployment_id and previous is None:
        legacy = load_manifest(store)
        if legacy is None:
            raise _missing_manifest(handoff_name)
        _check_committed(handoff, legacy)
        baseline = legacy.target_version
    elif deployment_id and mode == "upgrade":
        # Retry before commit, after preflight replaced the legacy handoff.
        baseline = values["STATE_MIRROR_SOURCE_VERSION"]
    files = resolve_legacy_source_version(store, classifier, committed_version=baseline)
    if deployment_id and previous is None and files != baseline:
        # Old preflight could copy both the operation and target from
        # another release. Unchanged files may also legitimately be older.
        operation = values["STATE_MIRROR_OPERATION_ID"]
        confirmation = f"{deployment_id}:{baseline}:{operation}"
        if os.environ.get(CONFIRM_LEGACY_ENV) != confirmation:
            raise UpgradeError(
                f"cannot verify legacy upgrade {handoff_name!r} for {deployment_id!r} "
                f"(deployment file version {files!r}, legacy target {baseline!r}). "
                "Check this release's migration history independently. Only if verified, "
                f"retry with stateMirror.upgrade.confirmLegacyUpgrade={confirmation} "
                f"({CONFIRM_LEGACY_ENV}). Otherwise recover the matching backup."
            )
    return None, baseline or files


def _check_committed(handoff: dict, manifest: UpgradeManifest) -> None:
    transaction = UpgradeTransaction(
        manifest.source_version, manifest.target_version, manifest.operation_id
    )
    if handoff["data"] != _handoff_data("committed", transaction):
        raise UpgradeError("committed handoff conflicts with durable upgrade manifest")


def _check_sharing(
    classifier: Classifier,
    store: Store,
    configmaps: ConfigMapApi,
    report_configmap: Optional[str],
    fail_on_uncovered: bool,
    claimant: str,
) -> None:
    """Validate identity, export retirement and inventory before writing the handoff.

    A different deployment ID than the sidecar last started with, and the old
    keys that no export takes over. Both raise, and the running pod is untouched.
    """
    if classifier.identity is not None:
        identity.check(store, claimant, classifier.identity)
        claims = Claims.for_classifier(
            classifier,
            store,
            ufm_version="preflight",
            written_by="preflight",
            claimant=claimant or default_claimant(classifier),
        )
        claims.claim(classifier, dry_run=True)
        from state_mirror.publisher import Publisher

        Publisher(
            classifier, store, ufm_version="preflight", written_by="preflight"
        ).validate_retirement()
    inventory.run(
        classifier,
        store,
        report_configmap=report_configmap,
        configmaps=configmaps,
        fail_on_uncovered=fail_on_uncovered,
    )


def preflight(
    *,
    classifier: Classifier,
    target_version: str,
    handoff_configmap: str,
    source_gv_configmap: str,
    source_gv_key: str,
    store: Store,
    configmaps: ConfigMapApi,
    operation_id: Optional[str] = None,
    report_configmap: Optional[str] = None,
    fail_on_uncovered: bool = False,
    claimant: str = "",
) -> Optional[UpgradeTransaction]:
    target_version = _validated_version(target_version, "target")
    if handoff_configmap == source_gv_configmap:
        raise UpgradeError("handoff and source gv.cfg ConfigMaps must be different")
    if report_configmap and report_configmap in (handoff_configmap, source_gv_configmap):
        raise UpgradeError(
            f"the migration report ConfigMap {report_configmap} must differ from the "
            "handoff and the source gv.cfg ConfigMaps"
        )
    store.probe()
    validate_path_ownership(classifier)
    paths = preserve_paths(classifier)
    _check_sharing(classifier, store, configmaps, report_configmap, fail_on_uncovered, claimant)

    deployment_id = classifier.deployment_id
    manifest, source_version = _preflight_source(store, configmaps, handoff_configmap, classifier)
    if source_version is None:
        _write_preflight_handoff(
            configmaps,
            handoff_name=handoff_configmap,
            deployment_id=deployment_id,
            mode="fresh",
            source_version="",
            target_version=target_version,
            requested_operation_id=operation_id,
        )
        log.info("fresh durable state: no upgrade transaction required")
        return None

    comparison = compare_versions(target_version, source_version)
    if comparison < 0:
        raise UpgradeError(
            "downgrade refused: durable source "
            f"{source_version} is newer than target {target_version}"
        )
    if comparison == 0:
        if target_version != source_version:
            raise UpgradeError(
                "target/source version conflict: versions compare equal but are not identical "
                f"({source_version!r} != {target_version!r})"
            )
        requested_operation = manifest.operation_id if manifest is not None else uuid.uuid4().hex
        operation, _resource_version_before_manifest = _operation_for_preflight(
            configmaps,
            handoff_configmap,
            "committed",
            source_version,
            target_version,
            requested_operation,
            deployment_id,
        )
        if manifest is None:
            # A same-version Helm change needs no UFM migration, but it still
            # needs durable authority so the committed handoff remains valid
            # across pod restarts.
            initialize_manifest(store, deployment_id, target_version, operation)
        _write_preflight_handoff(
            configmaps,
            handoff_name=handoff_configmap,
            deployment_id=deployment_id,
            mode="committed",
            source_version=source_version,
            target_version=target_version,
            requested_operation_id=operation,
        )
        log.info(
            "target %s already matches durable state; migration will not replay", target_version
        )
        return None

    source_gv = _read_source_gv(configmaps, source_gv_configmap, source_gv_key)
    transaction = _write_preflight_handoff(
        configmaps,
        handoff_name=handoff_configmap,
        deployment_id=deployment_id,
        mode="upgrade",
        source_version=source_version,
        target_version=target_version,
        requested_operation_id=operation_id,
        source_gv=source_gv,
        paths=paths,
    )
    log.info(
        "prepared StateMirror upgrade %s -> %s (%s)",
        source_version,
        target_version,
        transaction.operation_id,
    )
    return transaction


def _read_handoff_dir(path: str) -> tuple[dict[str, str], dict[str, str]]:
    env_path = os.path.join(path, "upgrade.env")
    try:
        with open(env_path, encoding="utf-8") as fh:
            raw = fh.read()
    except OSError as exc:
        raise UpgradeError(f"cannot read mounted handoff {env_path}: {exc}") from exc
    values = _parse_env(raw)
    data = {"upgrade.env": raw}
    if values.get("STATE_MIRROR_UPGRADE_MODE") == "upgrade":
        for name in ("source-gv.cfg", "preserve-paths.txt"):
            file_path = os.path.join(path, name)
            try:
                with open(file_path, encoding="utf-8") as fh:
                    data[name] = fh.read()
            except OSError as exc:
                raise UpgradeError(f"cannot read mounted handoff {file_path}: {exc}") from exc
    return _validate_handoff_payload(data), data


def _find_handoff(api: ConfigMapApi, operation_id: str) -> dict:
    matches: list[dict] = []
    expected = os.environ.get(DEPLOYMENT_ENV)
    scan_by_scope = expected is not None and not os.environ.get(HANDOFF_NAME_ENV)
    for cm in _handoffs(api):
        if scan_by_scope and _handoff_scope(cm) != expected:
            continue
        values = _validate_handoff_payload(cm.get("data"))
        if values.get("STATE_MIRROR_OPERATION_ID") == operation_id:
            matches.append(cm)
    if not matches and scan_by_scope:
        raise UpgradeError(
            f"no live handoff for deployment {expected!r} and operation {operation_id}"
        )
    if len(matches) != 1:
        raise UpgradeError(
            "mounted transaction conflicts with live state: "
            f"expected one handoff ConfigMap for operation {operation_id}, found {len(matches)}"
        )
    return matches[0]


def _validate_live_handoff(
    handoff: dict,
    *,
    mounted_mode: str,
    source_version: str,
    target_version: str,
    operation_id: str,
    existing: Optional[UpgradeManifest],
    mounted_data: dict[str, str],
) -> None:
    values = _validate_handoff_payload(handoff.get("data"))
    live_mode = values.get("STATE_MIRROR_UPGRADE_MODE")
    live_target = values.get("STATE_MIRROR_TARGET_VERSION")
    live_operation = values.get("STATE_MIRROR_OPERATION_ID")
    if live_target != target_version or live_operation != operation_id:
        raise UpgradeError("live handoff ConfigMap conflicts with mounted transaction")
    if live_mode == "committed":
        identity = (source_version, target_version, operation_id)
        if (
            existing is None
            or (
                existing.source_version,
                existing.target_version,
                existing.operation_id,
            )
            != identity
        ):
            raise UpgradeError("committed handoff conflicts with durable upgrade manifest")
        transaction = UpgradeTransaction(source_version, target_version, operation_id)
        expected_data = _handoff_data("committed", transaction)
        if (handoff.get("data") or {}) != expected_data:
            raise UpgradeError("committed handoff payload is inconsistent")
        if mounted_mode == "committed" and mounted_data != expected_data:
            raise UpgradeError("mounted committed handoff payload is inconsistent")
        return
    if (handoff.get("data") or {}) != mounted_data:
        raise UpgradeError("live handoff payload conflicts with mounted transaction")
    if live_mode != mounted_mode:
        raise UpgradeError(
            f"live handoff mode {live_mode!r} conflicts with mounted mode {mounted_mode!r}"
        )
    if live_mode == "upgrade" and values.get("STATE_MIRROR_SOURCE_VERSION") != source_version:
        raise UpgradeError("live handoff source version conflicts with mounted transaction")


def commit(
    *,
    handoff_dir: str,
    target_version: str,
    store: Store,
    configmaps: ConfigMapApi,
) -> UpgradeManifest:
    target_version = _validated_version(target_version, "target")
    values, mounted_data = _read_handoff_dir(handoff_dir)
    mode = values.get("STATE_MIRROR_UPGRADE_MODE")
    handoff_target = _validated_version(values.get("STATE_MIRROR_TARGET_VERSION"), "handoff target")
    operation_id = _validated_operation_id(values.get("STATE_MIRROR_OPERATION_ID"))
    if handoff_target != target_version:
        raise UpgradeError(
            "target version conflict: handoff has "
            f"{handoff_target}, environment has {target_version}"
        )
    if mode not in ("fresh", "upgrade", "committed"):
        raise UpgradeError(f"handoff is not an upgrade transaction (mode={mode!r})")

    store.probe()
    handoff = _find_handoff(configmaps, operation_id)
    deployment_id = _handoff_scope(handoff)
    expected = os.environ.get(DEPLOYMENT_ENV)
    if expected is not None and expected != deployment_id:
        raise UpgradeError("live handoff deployment ID differs from the expected deployment")
    existing, existing_record = _load_manifest_record(store, keys.upgrade_key(deployment_id))
    write_manifest = False
    if mode == "committed":
        if existing is None:
            raise _missing_manifest(os.environ.get(HANDOFF_NAME_ENV))
        if existing.target_version != target_version or existing.operation_id != operation_id:
            raise UpgradeError("committed handoff conflicts with durable upgrade manifest")
        source_version = existing.source_version
        manifest = existing
    elif mode == "fresh":
        source_version = target_version
    else:
        source_version = _validated_version(values.get("STATE_MIRROR_SOURCE_VERSION"), "source")
        if compare_versions(source_version, target_version) >= 0:
            raise UpgradeError(
                f"invalid transaction versions: source {source_version}, target {target_version}"
            )

    if mode in ("fresh", "upgrade") and existing is not None:
        identity = (existing.source_version, existing.target_version, existing.operation_id)
        requested = (source_version, target_version, operation_id)
        if identity == requested:
            manifest = existing
        elif mode == "fresh" or existing.target_version != source_version:
            raise UpgradeError(
                "durable manifest conflicts with requested transaction: "
                f"stored={identity!r}, requested={requested!r}"
            )
        else:
            manifest = UpgradeManifest(
                source_version=source_version,
                target_version=target_version,
                operation_id=operation_id,
                committed_at=_utcnow_iso(),
            )
            write_manifest = True
    elif mode in ("fresh", "upgrade"):
        manifest = UpgradeManifest(
            source_version=source_version,
            target_version=target_version,
            operation_id=operation_id,
            committed_at=_utcnow_iso(),
        )
        write_manifest = True

    # Validate the authoritative live object before changing durable state.
    # The mounted ConfigMap can lag an earlier successful API update, so a live
    # committed mode is accepted only when the durable manifest already agrees.
    _validate_live_handoff(
        handoff,
        mounted_mode=mode,
        source_version=source_version,
        target_version=target_version,
        operation_id=operation_id,
        existing=existing,
        mounted_data=mounted_data,
    )

    if write_manifest:
        body = manifest.to_bytes()
        meta = wire.build_meta(body, MANIFEST_HANDLER, target_version, "state-mirror:upgrade")
        if not store.put_if_unchanged(keys.upgrade_key(deployment_id), existing_record, body, meta):
            raise UpgradeError("durable upgrade manifest changed during commit")

    transaction = UpgradeTransaction(source_version, target_version, operation_id)
    if not configmaps.write_cm_cas(
        handoff["name"],
        expected_resource_version=_resource_version(handoff),
        labels=_handoff_labels(deployment_id),
        annotations={},
        data={"upgrade.env": _upgrade_env(transaction, mode="committed")},
        binary_data={},
    ):
        raise UpgradeError("handoff ConfigMap changed during commit")
    log.info("committed StateMirror upgrade to %s (%s)", target_version, operation_id)
    return manifest


def _runtime(namespace: str) -> tuple[Store, ConfigMapApi]:
    api = configmap_api_from_env(namespace)
    backend = backend_from_env()
    if backend is Backend.CONFIGMAP:
        from state_mirror.store import ConfigMapStore

        return ConfigMapStore(api), api
    return build_store(backend), api


def _commit_target_from_env() -> str:
    state_mirror_target = os.environ.get(TARGET_VERSION_ENV)
    ufm_target = os.environ.get("UFM_VERSION")
    if state_mirror_target and ufm_target and state_mirror_target != ufm_target:
        raise UpgradeError(
            f"target version conflict: {TARGET_VERSION_ENV}={state_mirror_target!r}, "
            f"UFM_VERSION={ufm_target!r}"
        )
    target = state_mirror_target or ufm_target
    if not target:
        raise UpgradeError(f"{TARGET_VERSION_ENV} or UFM_VERSION must specify the commit target")
    return _validated_version(target, "target")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="StateMirror UFM upgrade transaction")
    subparsers = parser.add_subparsers(dest="command", required=True)
    pre = subparsers.add_parser("preflight")
    pre.add_argument("--classifier", required=True)
    pre.add_argument("--target-version", required=True)
    pre.add_argument("--namespace", required=True)
    pre.add_argument("--handoff-configmap", required=True)
    pre.add_argument("--source-gv-configmap", required=True)
    pre.add_argument("--source-gv-key", required=True)
    pre.add_argument(
        "--migration-report-configmap",
        default=os.environ.get(inventory.REPORT_CONFIGMAP_ENV),
        help="ConfigMap that receives the inventory of old keys",
    )
    pre.add_argument(
        "--fail-on-uncovered",
        action="store_true",
        default=inventory.fail_on_uncovered_from_env(),
        help="fail when an old key is taken over by no export",
    )
    subparsers.add_parser("commit")
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    setup_logging("state_mirror.upgrade")
    args = _parser().parse_args(argv)
    try:
        if args.command == "preflight":
            classifier = Classifier.load_file(args.classifier)
            store, api = _runtime(args.namespace)
            preflight(
                classifier=classifier,
                target_version=args.target_version,
                handoff_configmap=args.handoff_configmap,
                source_gv_configmap=args.source_gv_configmap,
                source_gv_key=args.source_gv_key,
                store=store,
                configmaps=api,
                report_configmap=args.migration_report_configmap,
                fail_on_uncovered=args.fail_on_uncovered,
                claimant=default_claimant(classifier),
            )
        else:
            namespace = detect_namespace()
            store, api = _runtime(namespace)
            commit(
                handoff_dir=os.environ.get(HANDOFF_DIR_ENV, DEFAULT_HANDOFF_DIR),
                target_version=_commit_target_from_env(),
                store=store,
                configmaps=api,
            )
    except Exception as exc:
        log.error("StateMirror upgrade %s failed: %s", args.command, exc)
        return 1
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
