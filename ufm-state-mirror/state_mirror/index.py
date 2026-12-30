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

"""The deployment index: who owns which shared path (HLD 9.2, 9.3).

One object per deployment, ``ufm:<deploymentId>:state-mirror:index``. Every
sidecar writes the exports of its classifier into it before it publishes them.
The record of an export is its ownership claim.

Two pods never share a local path and their backend keys include the owner, so
a claim is made on the *shared path*: the path of the file in the UFM files
tree. Two claims conflict when their shared paths are equal, or one lies inside
the other's recursive directory.

A claim is one loop: read the index, check, write with ``put_if_unchanged``. A
refused write means another sidecar wrote in between; read again and repeat. So
two sidecars that claim the same path at the same moment cannot both succeed.

Rules:

* Between two plugins the first claim wins.
* UFM's claim has priority over a plugin's: the plugin's record is marked
  ``rejected``. Without this a plugin installed first could keep UFM from
  starting.
* A record with the same ``claimant`` is the sidecar's own, so a restart, a node
  move or disable and enable is not rejected. The same owner name with another
  claimant is a second install and is rejected, whatever its export names and
  paths: the exports of one owner share one publisher record.
* A rejected export is not published as a whole.

Subscribers do not use the index to find a manifest; they build the manifest
key from the deployment, the owner and the export name. A damaged index cannot
send a subscriber to the wrong data.

``python -m state_mirror.index show`` prints the index. ``release --owner``
removes the claims of an owner that is gone; it does not delete data.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from contextlib import suppress
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Any, Optional

from state_mirror import keys, wire
from state_mirror.classifier import OWNER_UFM, Classifier, Export, Handler
from state_mirror.store import Store

log = logging.getLogger(__name__)

INDEX_SCHEMA_VERSION = 1
INDEX_HANDLER = "state_mirror_index"
STATE_CLAIMED = "claimed"
STATE_REJECTED = "rejected"

_MAX_ATTEMPTS = 20
# An owner whose heartbeat is older than this is shown as not running. The
# heartbeat is written once per full scan (60 seconds by default).
DEFAULT_STALE_AFTER_S = 180.0


class IndexUnusable(wire.WireError):
    """The index is malformed, of a newer schema, or of another deployment."""


def default_claimant(classifier: Classifier, env: Optional[dict] = None) -> str:
    """``<namespace>/<Helm release>/<workload>``, from ``STATE_MIRROR_CLAIMANT``.

    The value has to be the same after a pod restart and different for a second
    install. Without the variable the owner name is used, which is stable but
    cannot tell two installs apart.
    """
    env = os.environ if env is None else env
    value = (env.get("STATE_MIRROR_CLAIMANT") or "").strip()
    if value:
        return value
    owner = classifier.identity.owner if classifier.identity else "unknown"
    return fallback_claimant(owner)


def fallback_claimant(owner: str) -> str:
    """The claimant of a sidecar that runs without ``STATE_MIRROR_CLAIMANT``."""
    return f"unset/{owner}"


def warn_if_default_claimant(classifier: Classifier, env: Optional[dict] = None) -> bool:
    """Log a warning when the claimant is the fallback; return whether it is.

    With the fallback, two installs of one plugin claim as the same claimant, so
    the index cannot tell them apart and rejects neither.
    """
    env = os.environ if env is None else env
    if classifier.identity is None or (env.get("STATE_MIRROR_CLAIMANT") or "").strip():
        return False
    log.warning(
        "STATE_MIRROR_CLAIMANT is not set; claiming as %s. A second install of this owner "
        "cannot be told apart from this one and would not be rejected. The Helm charts set it.",
        default_claimant(classifier, env),
    )
    return True


@dataclass(frozen=True)
class SharedPath:
    path: str
    recursive: bool = False

    def covers(self, other: "SharedPath") -> bool:
        if self.path == other.path:
            return True
        return self.recursive and other.path.startswith(self.path.rstrip("/") + "/")

    def conflicts(self, other: "SharedPath") -> bool:
        return self.covers(other) or other.covers(self)


def shared_paths_of(export: Export) -> tuple[SharedPath, ...]:
    """What an export claims. A directory claims everything below it."""
    return tuple(
        SharedPath(export.shared_path(member), member.handler is Handler.DIRECTORY)
        for member in export.members
    )


@dataclass
class ExportRecord:
    owner: str
    export: str
    claimant: str
    shared_paths: tuple[SharedPath, ...]
    manifest_key: str
    claimed_at: str
    # ``sharedRoot`` of the export: shared path of a file = shared_root + its path.
    shared_root: str = ""
    state: str = STATE_CLAIMED
    rejected_by: Optional[dict[str, str]] = None
    rejected_at: Optional[str] = None

    @property
    def name(self) -> str:
        return f"{self.owner}/{self.export}"

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "owner": self.owner,
            "export": self.export,
            "claimant": self.claimant,
            "shared_paths": [{"path": p.path, "recursive": p.recursive} for p in self.shared_paths],
            "manifest_key": self.manifest_key,
            "claimed_at": self.claimed_at,
            "shared_root": self.shared_root,
            "state": self.state,
        }
        if self.state == STATE_REJECTED:
            out["rejected_by"] = self.rejected_by
            out["rejected_at"] = self.rejected_at
        return out

    @staticmethod
    def from_dict(raw: dict[str, Any]) -> "ExportRecord":
        return ExportRecord(
            owner=raw["owner"],
            export=raw["export"],
            claimant=raw.get("claimant") or "unknown",
            shared_paths=tuple(
                SharedPath(p["path"], bool(p.get("recursive"))) for p in raw.get("shared_paths", [])
            ),
            manifest_key=raw.get("manifest_key") or "",
            claimed_at=raw.get("claimed_at") or "",
            shared_root=raw.get("shared_root") or "",
            state=raw.get("state") or STATE_CLAIMED,
            rejected_by=raw.get("rejected_by"),
            rejected_at=raw.get("rejected_at"),
        )


@dataclass
class Subscription:
    subscriber: str
    import_name: str
    claimant: str
    owner: str
    export: str
    required: bool
    recorded_at: str

    @property
    def name(self) -> str:
        return f"{self.subscriber}/{self.import_name}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "subscriber": self.subscriber,
            "import": self.import_name,
            "claimant": self.claimant,
            "owner": self.owner,
            "export": self.export,
            "required": self.required,
            "recorded_at": self.recorded_at,
        }

    @staticmethod
    def from_dict(raw: dict[str, Any]) -> "Subscription":
        return Subscription(
            subscriber=raw["subscriber"],
            import_name=raw["import"],
            claimant=raw.get("claimant") or "unknown",
            owner=raw["owner"],
            export=raw["export"],
            required=bool(raw.get("required")),
            recorded_at=raw.get("recorded_at") or "",
        )


@dataclass
class Index:
    deployment_id: str
    revision: int = 0
    exports: dict[str, ExportRecord] = field(default_factory=dict)
    subscriptions: dict[str, Subscription] = field(default_factory=dict)

    def to_body(self) -> bytes:
        payload = {
            "schema_version": INDEX_SCHEMA_VERSION,
            "deployment_id": self.deployment_id,
            "revision": self.revision,
            "exports": {name: record.to_dict() for name, record in self.exports.items()},
            "subscriptions": {name: sub.to_dict() for name, sub in self.subscriptions.items()},
        }
        return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")

    @staticmethod
    def from_body(raw: bytes, key: str, deployment_id: str) -> "Index":
        try:
            data = json.loads(raw)
            version = data["schema_version"]
            if not isinstance(version, int) or version < 1:
                raise ValueError("invalid schema_version")
            if version > INDEX_SCHEMA_VERSION:
                raise ValueError(
                    f"schema_version {version} is newer than supported {INDEX_SCHEMA_VERSION}"
                )
            if data["deployment_id"] != deployment_id:
                raise ValueError(
                    f"index is of deployment {data['deployment_id']!r}, expected {deployment_id!r}"
                )
            return Index(
                deployment_id=deployment_id,
                revision=int(data["revision"]),
                exports={
                    name: ExportRecord.from_dict(record)
                    for name, record in data.get("exports", {}).items()
                },
                subscriptions={
                    name: Subscription.from_dict(sub)
                    for name, sub in data.get("subscriptions", {}).items()
                },
            )
        except (ValueError, TypeError, KeyError, AttributeError) as exc:
            log.error("%s: index cannot be used: %s", key, exc)
            raise IndexUnusable(f"{key}: index cannot be used: {exc}") from exc

    def owner_of(self, owner: str, export: str) -> Optional[ExportRecord]:
        record = self.exports.get(f"{owner}/{export}")
        return record if record is not None and record.state == STATE_CLAIMED else None


@dataclass(frozen=True)
class Conflict:
    """Why an export was rejected: the path and who holds it."""

    export: str
    path: str
    holder_owner: str
    holder_export: str
    holder_claimant: str

    def __str__(self) -> str:
        return (
            f"export {self.export}: shared path {self.path} is held by "
            f"{self.holder_owner}/{self.holder_export} (claimant {self.holder_claimant})"
        )

    def as_reason(self) -> dict[str, str]:
        return {
            "owner": self.holder_owner,
            "export": self.holder_export,
            "claimant": self.holder_claimant,
            "path": self.path,
        }


@dataclass
class ClaimResult:
    accepted: tuple[str, ...] = ()
    rejected: dict[str, Conflict] = field(default_factory=dict)
    # Imports whose owner has no claimed export in the index: name -> required.
    unowned: dict[str, bool] = field(default_factory=dict)
    # Records of plugins that this (UFM) claim took over.
    displaced: tuple[str, ...] = ()
    # Records of this owner that were held without a claimant name and now
    # carry this sidecar's (see ``Claims._adopt``).
    adopted: int = 0
    wrote: bool = False
    # Whether another install of this owner (another claimant) holds a claim.
    # The manifests and the publisher record under this owner's keys are then
    # that install's, and this sidecar leaves them alone.
    other_install: bool = False

    @property
    def blocking(self) -> bool:
        """A new classifier needs a claim for every required import."""
        return self.blocks_readiness(set())

    def blocks_readiness(self, synced_imports: set[str]) -> bool:
        """Only an already synced view can tolerate losing its owner."""
        return bool(self.rejected) or any(
            required and name not in synced_imports for name, required in self.unowned.items()
        )


def read_index(store: Store, deployment_id: str) -> tuple[Index, Optional[tuple[bytes, wire.Meta]]]:
    """The index and the stored object it was read from (``None`` if absent)."""
    key = keys.index_key(deployment_id)
    stored = store.get(key)
    if stored is None:
        return Index(deployment_id), None
    return Index.from_body(stored[0], key, deployment_id), stored


class Claims:
    """The claims and subscriptions of one sidecar in the index."""

    def __init__(
        self,
        store: Store,
        deployment_id: str,
        owner: str,
        claimant: str,
        *,
        ufm_version: str,
        written_by: str,
    ):
        self._store = store
        self.deployment_id = deployment_id
        self.owner = owner
        self.claimant = claimant
        self._ufm_version = ufm_version
        self._written_by = written_by
        self._key = keys.index_key(deployment_id)

    @staticmethod
    def for_classifier(
        classifier: Classifier, store: Store, *, ufm_version: str, written_by: str, claimant: str
    ) -> Optional["Claims"]:
        """``None`` for an ``entries`` classifier, which shares nothing."""
        if classifier.identity is None:
            return None
        return Claims(
            store,
            classifier.identity.deployment_id,
            classifier.identity.owner,
            claimant,
            ufm_version=ufm_version,
            written_by=written_by,
        )

    def claim(self, classifier: Classifier, *, dry_run: bool = False) -> ClaimResult:
        """Write the exports and imports of ``classifier`` into the index.

        Returns which exports this sidecar may publish. Exports of this owner
        and claimant that the classifier no longer has are released. With
        ``dry_run`` nothing is written. Raises on a backend failure or an
        unusable index; the caller then publishes nothing new.
        """
        for _attempt in range(_MAX_ATTEMPTS):
            index, stored = read_index(self._store, self.deployment_id)
            before = index.to_body()
            result = self._apply(index, classifier)
            if dry_run or index.to_body() == before:
                return result
            index.revision += 1
            body = index.to_body()
            meta = wire.build_meta(body, INDEX_HANDLER, self._ufm_version, self._written_by)
            if self._store.put_if_unchanged(self._key, stored, body, meta):
                result.wrote = True
                if result.adopted:
                    log.warning(
                        "took over %d index record(s) of %s that were held as %s (a sidecar "
                        "without STATE_MIRROR_CLAIMANT); they are held as %s now",
                        result.adopted,
                        self.owner,
                        fallback_claimant(self.owner),
                        self.claimant,
                    )
                return result
            log.info("index changed while claiming; reading it again")
        raise IndexUnusable(f"{self._key}: could not write the claim, the index keeps changing")

    def _needs_retirement(self, record: ExportRecord, classifier: Classifier) -> bool:
        from state_mirror.publisher import PublisherRecord, read_manifest

        if record.state == STATE_CLAIMED:
            # A killed reload can leave a claim behind before activation.
            # Require positive evidence from the same writer protocol.
            identity = classifier.identity
            key = keys.publisher_key(identity.deployment_id, identity.owner)
            stored = self._store.get(key)
            if stored is None:
                return True
            wire.verify_identity(stored[1], key, identity)
            holder = PublisherRecord.from_body(stored[0], key)
            if (
                holder.claimant != self.claimant
                or holder.exports is None
                or record.export in holder.exports
            ):
                return True
            manifest = read_manifest(self._store, identity, record.export)
            return manifest is not None and not manifest.provisional
        # A rejected export may have a withheld manifest from before it lost
        # ownership. Never-published conflicts can still be corrected in place.
        manifest = read_manifest(self._store, classifier.identity, record.export)
        return bool(
            manifest and not manifest.provisional and (manifest.files or not manifest.complete)
        )

    def _apply(self, index: Index, classifier: Classifier) -> ClaimResult:
        now = wire.utcnow_iso()
        result = ClaimResult(adopted=self._adopt(index))
        accepted: list[str] = []
        displaced: list[str] = []
        wanted = {export.name for export in classifier.exports}
        # Validate the entire change before releasing any path or recording new claims.
        classifier.require_retirement(
            record.export
            for record in index.exports.values()
            if record.owner == self.owner
            and record.claimant == self.claimant
            and record.export not in wanted
            and self._needs_retirement(record, classifier)
        )
        for name, record in list(index.exports.items()):
            if (
                record.owner == self.owner
                and record.claimant == self.claimant
                and record.export not in wanted
            ):
                del index.exports[name]
        for export in classifier.exports:
            mine = ExportRecord(
                owner=self.owner,
                export=export.name,
                claimant=self.claimant,
                shared_paths=shared_paths_of(export),
                manifest_key=keys.manifest_key(self.deployment_id, self.owner, export.name),
                claimed_at=now,
                shared_root=export.shared_root,
            )
            existing = index.exports.get(mine.name)
            conflict, losers = self._conflict(index, mine)
            if conflict is not None:
                result.rejected[export.name] = conflict
                if existing is None or existing.claimant == self.claimant:
                    same = (
                        existing is not None
                        and existing.state == STATE_REJECTED
                        and existing.rejected_by == conflict.as_reason()
                        and existing.shared_paths == mine.shared_paths
                    )
                    if same:
                        continue
                    mine.state = STATE_REJECTED
                    mine.rejected_by = conflict.as_reason()
                    mine.rejected_at = now
                    index.exports[mine.name] = mine
                continue
            for loser in losers:
                loser.state = STATE_REJECTED
                loser.rejected_by = {
                    "owner": self.owner,
                    "export": export.name,
                    "claimant": self.claimant,
                    "path": _first_conflict(mine, loser),
                }
                loser.rejected_at = now
                displaced.append(loser.name)
            if (
                existing is not None
                and existing.claimant == self.claimant
                and existing.state == STATE_CLAIMED
            ):
                mine.claimed_at = existing.claimed_at
            index.exports[mine.name] = mine
            accepted.append(export.name)
        self._subscribe(index, classifier, result, now)
        result.other_install = any(
            record.owner == self.owner
            and record.claimant != self.claimant
            and record.state == STATE_CLAIMED
            for record in index.exports.values()
        )
        result.accepted = tuple(accepted)
        result.displaced = tuple(displaced)
        return result

    def _adopt(self, index: Index) -> int:
        """Take over what this owner held without a claimant name; return how many.

        A sidecar that ran without ``STATE_MIRROR_CLAIMANT`` claimed as
        ``unset/<owner>``. When the chart starts to set the variable, the
        replacement pod is the same install under a new name, and its own old
        claim must not reject it. The fallback name stands for "an install that
        did not say which one it is", so a named claimant of the same owner
        takes its records over. The other direction is not taken over: a
        sidecar without the variable cannot show that it is the named install.
        """
        fallback = fallback_claimant(self.owner)
        if self.claimant == fallback:
            return 0
        adopted = 0
        for record in index.exports.values():
            if record.owner == self.owner and record.claimant == fallback:
                record.claimant = self.claimant
                adopted += 1
        for sub in index.subscriptions.values():
            if sub.subscriber == self.owner and sub.claimant == fallback:
                sub.claimant = self.claimant
                adopted += 1
        return adopted

    def _conflict(
        self, index: Index, mine: ExportRecord
    ) -> tuple[Optional[Conflict], list[ExportRecord]]:
        """The claim that stops ``mine``, or the plugin claims that ``mine`` takes over."""
        losers: list[ExportRecord] = []
        for record in index.exports.values():
            if record.state != STATE_CLAIMED:
                continue
            if record.owner == self.owner and record.claimant == self.claimant:
                continue
            if record.owner == self.owner:
                # Another install of this owner, whatever its export names and
                # paths: both would share one publisher record, and the newer
                # one would take its epoch and retire the exports of the first.
                path = mine.shared_paths[0].path if mine.shared_paths else ""
            else:
                path = _first_conflict(mine, record)
                if path is None:
                    continue
            if self.owner == OWNER_UFM and record.owner != OWNER_UFM:
                losers.append(record)
                continue
            return (
                Conflict(mine.export, path, record.owner, record.export, record.claimant),
                [],
            )
        return None, losers

    def _subscribe(
        self, index: Index, classifier: Classifier, result: ClaimResult, now: str
    ) -> None:
        wanted = {imp.name for imp in classifier.imports}
        for name, sub in list(index.subscriptions.items()):
            if (
                sub.subscriber == self.owner
                and sub.claimant == self.claimant
                and sub.import_name not in wanted
            ):
                del index.subscriptions[name]
        for imp in classifier.imports:
            sub = Subscription(
                subscriber=self.owner,
                import_name=imp.name,
                claimant=self.claimant,
                owner=imp.owner.label,
                export=imp.export,
                required=imp.required,
                recorded_at=now,
            )
            existing = index.subscriptions.get(sub.name)
            if existing is not None:
                sub.recorded_at = existing.recorded_at
            index.subscriptions[sub.name] = sub
            if index.owner_of(sub.owner, sub.export) is None:
                result.unowned[imp.name] = imp.required

    def release(self, owner: str, claimant: Optional[str] = None) -> int:
        """Remove the claims and subscriptions of ``owner``; return how many.

        Used when an owner is uninstalled. Stored data is not touched.
        """
        for _attempt in range(_MAX_ATTEMPTS):
            index, stored = read_index(self._store, self.deployment_id)
            exports = [
                name
                for name, record in index.exports.items()
                if record.owner == owner and claimant in (None, record.claimant)
            ]
            subs = [
                name
                for name, sub in index.subscriptions.items()
                if sub.subscriber == owner and claimant in (None, sub.claimant)
            ]
            if not exports and not subs:
                return 0
            for name in exports:
                del index.exports[name]
            for name in subs:
                del index.subscriptions[name]
            index.revision += 1
            body = index.to_body()
            meta = wire.build_meta(body, INDEX_HANDLER, self._ufm_version, self._written_by)
            if self._store.put_if_unchanged(self._key, stored, body, meta):
                log.info(
                    "released %d claim(s) and %d subscription(s) of %s",
                    len(exports),
                    len(subs),
                    owner,
                )
                return len(exports) + len(subs)
        raise IndexUnusable(f"{self._key}: could not release, the index keeps changing")

    def release_claimants(
        self, prefix: str, keep_owners: tuple[str, ...] = (), keep_claimants: tuple[str, ...] = ()
    ) -> int:
        """Release removed plugins of exactly one namespace/Helm release.

        The trailing slash is mandatory, so release ``a`` cannot match ``ab``.
        Both exports and subscriptions are removed in one CAS; bodies remain.
        """
        parts = prefix.split("/")
        if len(parts) != 3 or not all(parts[:2]) or parts[2]:
            raise ValueError("claimant prefix must be <namespace>/<release>/")
        for _attempt in range(_MAX_ATTEMPTS):
            index, stored = read_index(self._store, self.deployment_id)
            exports = [
                name
                for name, record in index.exports.items()
                if record.claimant.startswith(prefix)
                and record.owner.startswith("plugin:")
                and record.owner not in keep_owners
                and record.claimant not in keep_claimants
            ]
            subs = [
                name
                for name, sub in index.subscriptions.items()
                if sub.claimant.startswith(prefix)
                and sub.subscriber.startswith("plugin:")
                and sub.subscriber not in keep_owners
                and sub.claimant not in keep_claimants
            ]
            if not exports and not subs:
                return 0
            for name in exports:
                del index.exports[name]
            for name in subs:
                del index.subscriptions[name]
            index.revision += 1
            body = index.to_body()
            meta = wire.build_meta(body, INDEX_HANDLER, self._ufm_version, self._written_by)
            if self._store.put_if_unchanged(self._key, stored, body, meta):
                return len(exports) + len(subs)
        raise IndexUnusable(f"{self._key}: could not release, the index keeps changing")


def describe(
    store: Store, deployment_id: str, *, stale_after_s: float = DEFAULT_STALE_AFTER_S
) -> dict[str, Any]:
    """The index joined with the manifests and the publisher records.

    Per file: its shared path, the owner, the subscribers and the revision in
    which it was last published. Per owner: whether it is running, taken from
    the heartbeat in its publisher record (written once per full scan).
    """
    from state_mirror.publisher import PublisherRecord, read_manifest

    index, _stored = read_index(store, deployment_id)
    now = datetime.now(timezone.utc)
    owners: dict[str, Any] = {}
    for owner in sorted({record.owner for record in index.exports.values()}):
        key = keys.publisher_key(deployment_id, owner)
        stored = store.get(key)
        info: dict[str, Any] = {"running": False, "epoch": None, "heartbeat_at": None}
        if stored is not None:
            record = PublisherRecord.from_body(stored[0], key)
            info.update(
                epoch=record.epoch, heartbeat_at=record.heartbeat_at, pod_uid=record.pod_uid
            )
            with suppress(ValueError):
                beat = datetime.fromisoformat(record.heartbeat_at.replace("Z", "+00:00"))
                info["running"] = (now - beat).total_seconds() <= stale_after_s
        owners[owner] = info
    subscriptions = []
    for sub in index.subscriptions.values():
        entry = sub.to_dict()
        entry["owned"] = index.owner_of(sub.owner, sub.export) is not None
        subscriptions.append(entry)
    files = []
    for record in index.exports.values():
        if record.state != STATE_CLAIMED:
            continue
        manifest = read_manifest(store, wire.Identity(deployment_id, record.owner), record.export)
        subscribers = sorted(
            sub.subscriber
            for sub in index.subscriptions.values()
            if (sub.owner, sub.export) == (record.owner, record.export)
        )
        for path, entry in sorted((manifest.published_files if manifest else {}).items()):
            files.append(
                {
                    "shared_path": os.path.normpath(os.path.join(record.shared_root, path)),
                    "owner": record.owner,
                    "export": record.export,
                    "revision": entry.revision,
                    "subscribers": subscribers,
                    "owner_running": owners[record.owner]["running"],
                }
            )
    return {
        "deployment_id": deployment_id,
        "revision": index.revision,
        "owners": owners,
        "exports": {name: record.to_dict() for name, record in sorted(index.exports.items())},
        "subscriptions": sorted(subscriptions, key=lambda s: (s["subscriber"], s["import"])),
        "files": sorted(files, key=lambda f: f["shared_path"]),
    }


def _first_conflict(a: ExportRecord, b: ExportRecord) -> Optional[str]:
    for mine in a.shared_paths:
        for theirs in b.shared_paths:
            if mine.conflicts(theirs):
                return mine.path
    return None


def active_classifier(classifier: Classifier, result: ClaimResult) -> Classifier:
    """``classifier`` without the exports whose claim was rejected."""
    if not result.rejected:
        return classifier
    return replace(
        classifier,
        exports=tuple(e for e in classifier.exports if e.name not in result.rejected),
        entries=[e for e in classifier.entries if e.export not in result.rejected],
    )


def _reset_identity(claimant: Optional[str], store: Store) -> int:
    from state_mirror import identity

    if not identity.usable(claimant or ""):
        print("no claimant: pass --claimant or set STATE_MIRROR_CLAIMANT", file=sys.stderr)
        return 2
    removed = identity.reset(store, claimant)
    print("removed the identity record" if removed else "no identity record to remove")
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    from state_mirror.backends import backend_from_env, build_store
    from state_mirror.logconfig import setup_logging

    parser = argparse.ArgumentParser(
        prog="python -m state_mirror.index",
        description="Show the deployment index, or release the claims of an owner.",
    )
    parser.add_argument(
        "--deployment-id",
        default=os.environ.get("STATE_MIRROR_DEPLOYMENT_ID"),
        help="deployment ID (default: $STATE_MIRROR_DEPLOYMENT_ID, else the classifier's)",
    )
    parser.add_argument(
        "--classifier",
        default=os.environ.get("CLASSIFIER_PATH"),
        help="classifier to take the deployment ID from",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    show = sub.add_parser(
        "show",
        help="print, per file, the owner, the subscribers and the last published revision",
    )
    show.add_argument(
        "--stale-after",
        type=float,
        default=DEFAULT_STALE_AFTER_S,
        help="seconds without a heartbeat after which an owner is shown as not running",
    )
    release = sub.add_parser("release", help="remove the claims of an owner; keeps its data")
    release.add_argument("--owner", required=True, help="ufm or plugin:<name>")
    release.add_argument("--claimant", help="only the records of this claimant")
    sub.add_parser("check-index", help="read and validate the ownership index without changing it")
    releases = sub.add_parser("release-claimants", help="release removed plugins of a Helm release")
    releases.add_argument("--claimant-prefix", required=True, help="<namespace>/<release>/")
    releases.add_argument("--keep-owner", action="append", default=[])
    releases.add_argument("--keep-claimant", action="append", default=[])
    ident = sub.add_parser(
        "identity",
        help="forget the deployment ID this claimant last started with (after an intended change)",
    )
    ident.add_argument("--reset", action="store_true", required=True)
    ident.add_argument(
        "--claimant",
        default=os.environ.get("STATE_MIRROR_CLAIMANT"),
        help="default: $STATE_MIRROR_CLAIMANT",
    )
    args = parser.parse_args(argv)

    setup_logging("state_mirror.index")
    if args.command == "identity":
        return _reset_identity(args.claimant, build_store(backend_from_env()))
    deployment_id = args.deployment_id
    if not deployment_id and args.classifier:
        deployment_id = Classifier.load_file(args.classifier).deployment_id
    if not deployment_id:
        print("no deployment ID: pass --deployment-id or --classifier", file=sys.stderr)
        return 2
    try:
        store = build_store(backend_from_env())
        if args.command == "check-index":
            read_index(store, deployment_id)
            return 0
        if args.command == "show":
            shown = describe(store, deployment_id, stale_after_s=args.stale_after)
            print(json.dumps(shown, indent=2, sort_keys=True))
            return 0
        claims = Claims(
            store,
            deployment_id,
            getattr(args, "owner", ""),
            getattr(args, "claimant", "") or "",
            ufm_version=os.environ.get("UFM_VERSION", "unknown"),
            written_by="state-mirror:" + os.environ.get("STATE_MIRROR_GIT_SHA", "dev"),
        )
        if args.command == "release-claimants":
            count = claims.release_claimants(
                args.claimant_prefix, tuple(args.keep_owner), tuple(args.keep_claimant)
            )
            print(f"released {count} record(s) under {args.claimant_prefix}")
            return 0
        count = claims.release(args.owner, args.claimant)
        print(f"released {count} record(s) of {args.owner}")
        return 0
    except Exception as exc:
        log.exception("index command failed")
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
