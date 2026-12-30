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

"""Publisher of a version 2 classifier: export manifests, epoch and fencing.

An owner publishes each export as file bodies plus one **export manifest** that
lists every file with its hash, size and mode. The manifest is the commit
point: a subscriber acts on a manifest it has read and verified, never on a
body appearing or disappearing. Order of one publish cycle:

1. the handlers write the changed bodies;
2. :meth:`Publisher.commit` writes the manifest of every export whose file list
   changed, with a conditional write and the next ``revision``;
3. on Redis/Valkey the same script announces the new revision on the owner's
   channel (on ConfigMaps the manifest write is itself what a watch sees);
4. bodies that the manifest no longer lists are deleted after a grace period.

The manifest a publisher writes when it starts for the first time has revision
0 and no files: the owner has not scanned them yet. A subscriber does not apply
it. The first scan without a failure is followed by a manifest write for every
export that is still at revision 0, also when the export has no files.

Every manifest says whether it is **complete**: whether the last full scan of
the export published every file without a failure. A file that cannot be read
locally, or that the backend refuses (too large, for example), is not in the
manifest, and neither is a file that a failed write left unpublished. The
manifest is still written, because restore brings back only what it lists, but
it is marked incomplete. A subscriber then knows that a file missing from the
list may still exist at the owner: it adds and updates what is listed and
removes nothing. The mark is decided by full scans only; it changes with the
manifest write that follows the scan.

Two publishers for one owner can exist for a while (a replacement pod starts
while the old one is still terminating, or a partitioned node keeps running).
Each publisher start takes the next **epoch** from the owner's publisher record
and rewrites every manifest with it. From then on the older publisher's
conditional manifest write is refused; it reads the record, sees the higher
epoch, and stops writing for good (it is *fenced*) while staying alive.
"""

from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Optional
from uuid import uuid4

from state_mirror import keys, wire
from state_mirror.classifier import Classifier, Export, Handler, RetirementError
from state_mirror.handlers.base import MirrorResult, PublishedFile
from state_mirror.store import Store

log = logging.getLogger(__name__)

MANIFEST_HANDLER = "export_manifest"
PUBLISHER_HANDLER = "publisher_record"
MANIFEST_SCHEMA_VERSION = 1
PUBLISHER_SCHEMA_VERSION = 1

# How long the body of a deleted file stays in the backend after the manifest
# that no longer lists it was written. A subscriber that is still applying the
# previous manifest can then finish reading it.
DEFAULT_DELETE_GRACE_S = 10.0

# A refused conditional write is retried after re-reading; this bounds the loop
# so two publishers starting together cannot spin forever.
_MAX_ATTEMPTS = 10


class PublisherError(wire.WireError):
    """A control object is malformed or belongs to someone else."""


class PublisherRetirementError(PublisherError, RetirementError):
    """A stored publication would be removed without authorization."""


def _dumps(payload: dict[str, Any]) -> bytes:
    """Sorted keys and no whitespace, so equal content gives equal bytes."""
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _loads(raw: bytes, key: str, schema_version: int) -> dict[str, Any]:
    try:
        data = json.loads(raw)
    except (ValueError, TypeError) as exc:
        raise PublisherError(f"{key}: not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise PublisherError(f"{key}: must be a JSON object")
    version = data.get("schema_version")
    if not isinstance(version, int) or isinstance(version, bool) or version < 1:
        raise PublisherError(f"{key}: missing or invalid schema_version")
    if version > schema_version:
        raise PublisherError(
            f"{key}: schema_version {version} is newer than supported {schema_version}"
        )
    return data


def _int(data: dict[str, Any], name: str, key: str) -> int:
    value = data.get(name)
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise PublisherError(f"{key}: '{name}' must be a non-negative integer, got {value!r}")
    return value


def _str(data: dict[str, Any], name: str, key: str) -> str:
    value = data.get(name)
    if not isinstance(value, str) or not value:
        raise PublisherError(f"{key}: '{name}' must be a non-empty string, got {value!r}")
    return value


@dataclass
class ManifestFile:
    hash: str
    size: int
    mode: int
    revision: int
    # Full backend key of the body; None when it is the manifest's key_prefix + path.
    key: Optional[str] = None

    def same_content(self, other: "ManifestFile") -> bool:
        return (self.hash, self.size, self.mode, self.key) == (
            other.hash,
            other.size,
            other.mode,
            other.key,
        )


@dataclass
class Manifest:
    """The polled record of one export: which files it has, at which revision."""

    deployment_id: str
    owner: str
    export: str
    epoch: int
    revision: int
    key_prefix: str
    state_mirror_version: str
    updated_at: Optional[str] = None
    files: dict[str, ManifestFile] = field(default_factory=dict)
    # Single-file members the owner deleted and did not publish again. Restore
    # does not seed these from their baseline: an absent path that is not named
    # here was never published (a first install, or a member added later).
    deleted: tuple[str, ...] = ()
    # True once the export was published completely under these keys; restore
    # then stops reading the keys of the ``entries`` classifier it came from.
    legacy_migrated: bool = False
    # Whether the last full scan of the export published every file. In an
    # incomplete manifest a file that is not listed may still exist at the owner.
    complete: bool = False
    # The old keys that the mark covers. An old key that a later classifier
    # adds is not in it, and restore still reads that one. ``None`` in a
    # manifest written before the keys were recorded: the mark covers all.
    legacy_keys: Optional[tuple[str, ...]] = None
    # The old keys that restore read at the start of the pod (``record_restored``).
    # A member with an old key that is not in it was added by a reload, and its
    # state was never put on this pod's disk. ``None``: not recorded.
    restored_keys: Optional[tuple[str, ...]] = None
    # The ownership claim of the export is rejected: it is not published, and
    # ``files`` is kept only so that restore finds the state of the owner again.
    withheld: bool = False
    # Export-wide, including members that have no file yet. None indicates
    # a legacy manifest whose contents cannot be classified by an importer.
    handlers: Optional[tuple[str, ...]] = None

    # A reload prepared this new export, but no publication has committed.
    # It can survive an aborted reload or a crash before the first scan. Unlike
    # an established incomplete export, it has never described stored state.
    provisional: bool = False

    @property
    def published_files(self) -> dict[str, ManifestFile]:
        """What a reader of the export may see: nothing while it is withheld."""
        return {} if self.withheld else self.files

    def migrated(self, legacy_key: str) -> bool:
        """Whether the state under ``legacy_key`` was republished under this export."""
        return self.legacy_migrated and (self.legacy_keys is None or legacy_key in self.legacy_keys)

    def key_of(self, path: str) -> str:
        """Backend key of the body of ``path``."""
        return self.files[path].key or self.key_prefix + path

    def to_body(self) -> bytes:
        files = {}
        for path, entry in self.files.items():
            item: dict[str, Any] = {
                "hash": entry.hash,
                "size": entry.size,
                "mode": entry.mode,
                "revision": entry.revision,
            }
            if entry.key is not None:
                item["key"] = entry.key
            files[path] = item
        payload: dict[str, Any] = {}
        if self.provisional:
            payload["provisional"] = True
        if self.handlers is not None:
            payload["handlers"] = list(self.handlers)
        if self.deleted:
            payload["deleted"] = sorted(self.deleted)
        if self.withheld:
            payload["withheld"] = True
        return _dumps(
            {
                **payload,
                "schema_version": MANIFEST_SCHEMA_VERSION,
                "deployment_id": self.deployment_id,
                "owner": self.owner,
                "export": self.export,
                "epoch": self.epoch,
                "revision": self.revision,
                "updated_at": self.updated_at,
                "state_mirror_version": self.state_mirror_version,
                "key_prefix": self.key_prefix,
                "complete": self.complete and not self.withheld,
                "files": files,
                **({"legacy_migrated": True} if self.legacy_migrated else {}),
                **(
                    {"restored_keys": sorted(self.restored_keys)}
                    if self.restored_keys is not None
                    else {}
                ),
                **(
                    {"legacy_keys": sorted(self.legacy_keys)}
                    if self.legacy_migrated and self.legacy_keys is not None
                    else {}
                ),
            }
        )

    @staticmethod
    def from_body(raw: bytes, key: str) -> "Manifest":
        data = _loads(raw, key, MANIFEST_SCHEMA_VERSION)
        raw_files = data.get("files")
        if not isinstance(raw_files, dict):
            raise PublisherError(f"{key}: 'files' must be an object")
        files = {}
        for path, item in raw_files.items():
            if not isinstance(item, dict):
                raise PublisherError(f"{key}: file {path!r} must be an object")
            where = f"{key}: file {path!r}"
            file_key = item.get("key")
            if file_key is not None and not isinstance(file_key, str):
                raise PublisherError(f"{where}: 'key' must be a string")
            files[path] = ManifestFile(
                hash=_str(item, "hash", where),
                size=_int(item, "size", where),
                mode=_int(item, "mode", where),
                revision=_int(item, "revision", where),
                key=file_key,
            )
        deleted = data.get("deleted", [])
        if not isinstance(deleted, list) or not all(isinstance(p, str) and p for p in deleted):
            raise PublisherError(f"{key}: 'deleted' must be a list of paths")
        withheld = data.get("withheld", False)
        if not isinstance(withheld, bool):
            raise PublisherError(f"{key}: 'withheld' must be true or false")
        provisional = data.get("provisional", False)
        if not isinstance(provisional, bool):
            raise PublisherError(f"{key}: 'provisional' must be true or false")
        if provisional and (
            files
            or deleted
            or _int(data, "revision", key) != 0
            or data.get("complete") is True
            or data.get("legacy_migrated") is True
        ):
            raise PublisherError(f"{key}: a provisional manifest cannot contain published state")
        return Manifest(
            provisional=provisional,
            deployment_id=_str(data, "deployment_id", key),
            owner=_str(data, "owner", key),
            export=_str(data, "export", key),
            epoch=_int(data, "epoch", key),
            revision=_int(data, "revision", key),
            key_prefix=_str(data, "key_prefix", key),
            state_mirror_version=data.get("state_mirror_version") or "unknown",
            updated_at=data.get("updated_at"),
            files=files,
            deleted=tuple(deleted),
            withheld=withheld,
            handlers=_key_list(data.get("handlers"), key, "handlers"),
            legacy_migrated=data.get("legacy_migrated") is True,
            legacy_keys=_legacy_keys(data.get("legacy_keys"), key),
            restored_keys=_key_list(data.get("restored_keys"), key, "restored_keys"),
            # Absent in a manifest written before the mark existed: not known
            # to be complete.
            complete=data.get("complete") is True,
        )


def _legacy_keys(raw: Any, key: str) -> Optional[tuple[str, ...]]:
    return _key_list(raw, key, "legacy_keys")


def _key_list(raw: Any, key: str, field_name: str) -> Optional[tuple[str, ...]]:
    if raw is None:
        return None
    if not isinstance(raw, list) or not all(isinstance(item, str) and item for item in raw):
        raise PublisherError(f"{key}: '{field_name}' must be a list of keys")
    return tuple(raw)


@dataclass
class PublisherRecord:
    """Who holds the epoch of one owner, and when it last showed it is running."""

    epoch: int
    claimant: str
    pod_uid: str
    started_at: str
    heartbeat_at: str
    state_mirror_version: str
    # Exports activated by this epoch, registered before their first publish.
    # None denotes a legacy record without the activation barrier.
    exports: Optional[tuple[str, ...]] = None
    # A fresh token on activation/undo prevents an uncertain, delayed CAS from
    # succeeding after rollback, even if all timestamps fall in the same second.
    activation_id: str = ""

    def to_body(self) -> bytes:
        payload = {
            "schema_version": PUBLISHER_SCHEMA_VERSION,
            "epoch": self.epoch,
            "claimant": self.claimant,
            "pod_uid": self.pod_uid,
            "started_at": self.started_at,
            "heartbeat_at": self.heartbeat_at,
            "state_mirror_version": self.state_mirror_version,
        }
        if self.exports is not None:
            payload["exports"] = list(self.exports)
        if self.activation_id:
            payload["activation_id"] = self.activation_id
        return _dumps(payload)

    @staticmethod
    def from_body(raw: bytes, key: str) -> "PublisherRecord":
        data = _loads(raw, key, PUBLISHER_SCHEMA_VERSION)
        return PublisherRecord(
            epoch=_int(data, "epoch", key),
            claimant=data.get("claimant") or "unknown",
            pod_uid=data.get("pod_uid") or "unknown",
            started_at=data.get("started_at") or "",
            heartbeat_at=data.get("heartbeat_at") or "",
            state_mirror_version=data.get("state_mirror_version") or "unknown",
            exports=_key_list(data.get("exports"), key, "exports"),
            activation_id=_str(data, "activation_id", key) if "activation_id" in data else "",
        )


def read_manifest(store: Store, identity: wire.Identity, export: str) -> Optional[Manifest]:
    """Read and verify the manifest of ``export`` of the owner ``identity``.

    Returns ``None`` when the owner never published this export. Raises on a
    manifest that is corrupt, of a newer schema, or of another deployment, owner
    or export: the caller keeps what it has.
    """
    stored = _read(store, keys.manifest_key(identity.deployment_id, identity.owner, export))
    return None if stored is None else _manifest_of(stored, identity, export)


def _read(store: Store, key: str) -> Optional[tuple[bytes, wire.Meta]]:
    return store.get(key)


def _manifest_of(stored: tuple[bytes, wire.Meta], identity: wire.Identity, export: str) -> Manifest:
    key = keys.manifest_key(identity.deployment_id, identity.owner, export)
    body, meta = stored
    wire.verify_identity(meta, key, identity)
    manifest = Manifest.from_body(body, key)
    if (manifest.deployment_id, manifest.owner, manifest.export) != (
        identity.deployment_id,
        identity.owner,
        export,
    ):
        raise PublisherError(
            f"{key}: manifest is for {manifest.owner}/{manifest.export} in deployment "
            f"{manifest.deployment_id}, expected {identity.owner}/{export} "
            f"in {identity.deployment_id}"
        )
    return manifest


def record_restored(
    store: Store,
    identity: wire.Identity,
    export: str,
    legacy_keys: set[str],
    ufm_version: str,
    written_by: str,
) -> bool:
    """Record in the manifest the old keys that restore read; say whether it wrote.

    Called by restore after it restored every entry of ``export``. The sidecar
    goes by this record, and not by its classifier, to know which old keys
    are on this pod's disk: a sidecar that starts again in the same pod runs
    without a restore. The manifest keeps its epoch and revision. An export
    without a manifest needs no record: its first sidecar writes one. Raises
    when the manifest keeps changing, so that restore fails and runs again.
    """
    key = keys.manifest_key(identity.deployment_id, identity.owner, export)
    wanted = tuple(sorted(legacy_keys))
    for _attempt in range(_MAX_ATTEMPTS):
        stored = _read(store, key)
        if stored is None:
            return False
        manifest = _manifest_of(stored, identity, export)
        if manifest.restored_keys is not None and tuple(sorted(manifest.restored_keys)) == wanted:
            return False
        manifest.restored_keys = wanted
        body = manifest.to_body()
        meta = wire.build_meta(body, MANIFEST_HANDLER, ufm_version, written_by, identity=identity)
        if store.put_if_unchanged(key, stored, body, meta):
            return True
    raise PublisherError(f"{key}: could not record the restore, the manifest keeps changing")


def old_children(store: Store, prefix: str):
    """Paths, below ``prefix``, of the bodies an ``entries`` classifier stored there.

    Keys of the state-sharing layout are left out: an old prefix can be the
    beginning of an owner's prefix, and what lies there is not old state.
    """
    for key in store.list_keys(prefix):
        child = key[len(prefix) :]
        if keys.scope_of(key) is None and not child.endswith(wire.META_SUFFIX):
            yield child


def _legacy_members(export: Export) -> frozenset:
    """The members of ``export`` that name an old key, with the root they are under."""
    return frozenset((export.root, member) for member in export.members if member.legacy_key)


def _member_paths(classifier: Classifier, export: str) -> frozenset[str]:
    """Paths of the single-file members of ``export`` (see ``Manifest.deleted``)."""
    return frozenset(
        entry.export_path
        for entry in classifier.entries
        if entry.export == export and not entry.is_directory
    )


@dataclass
class _ExportState:
    export: Export
    manifest_key: str
    revision: int = 0
    files: dict[str, ManifestFile] = field(default_factory=dict)
    # Keep the previous classification until a successful scan replaces
    # the previous publisher's list, including during a handler change.
    previous_handlers: Optional[tuple[str, ...]] = ()
    # The manifest object as last read or written; what the conditional write expects.
    stored: Optional[tuple[bytes, wire.Meta]] = None
    dirty: bool = False
    # Keys of bodies removed from ``files`` since the last manifest write.
    removed_keys: list[str] = field(default_factory=list)
    # Paths of single-file members: the only ones restore may seed from a baseline.
    member_paths: frozenset[str] = frozenset()
    # Those of them whose delete was observed (``Manifest.deleted``).
    deleted: set[str] = field(default_factory=set)
    # Every path whose delete this pod observed, a directory's children
    # included. Not stored: it only tells a deliberate delete from a file that
    # went missing while its old key is still the one restore reads.
    observed_deletes: set[str] = field(default_factory=set)
    # The export left the classifier; its manifest is being written empty, or
    # with its files and ``withheld`` when its ownership claim is rejected.
    retired: bool = False
    withheld: bool = False
    # Added by a reload and not committed yet: the publisher record is read
    # once more before the first manifest write (see ``Publisher.commit``).
    unconfirmed: bool = False
    # The export was published completely under its own keys at least once, so
    # restore no longer reads the keys of the ``entries`` classifier (1.3).
    legacy_migrated: bool = False
    # Paths of a member that a reload changed, listed until it is published again.
    stale: set[str] = field(default_factory=set)
    # Listed paths that no member covers any more, by the backend key that a
    # member still uses (it moved and kept its key): key -> old path.
    moved: dict[str, str] = field(default_factory=dict)
    # The old keys restore read at the pod start (``Manifest.restored_keys``).
    restored: Optional[set[str]] = None
    # The old keys the mark covers (``Manifest.legacy_keys``).
    migrated_keys: Optional[set[str]] = None
    # Whether the last full scan published every file of the export.
    complete: bool = False
    # The stored manifest carries the mark for every old key of the export.
    # ``legacy_migrated`` alone is the intention: it is set before the
    # manifest write, which can fail.
    migrated_stored: bool = False

    @property
    def has_legacy_keys(self) -> bool:
        return any(member.legacy_key for member in self.export.members)

    @property
    def unmigrated(self) -> set[str]:
        """The old keys of the export that the mark does not cover."""
        current = {member.legacy_key for member in self.export.members if member.legacy_key}
        if not self.legacy_migrated:
            return current
        return set() if self.migrated_keys is None else current - self.migrated_keys

    def take_mark(self, manifest: "Manifest") -> None:
        self.legacy_migrated = manifest.legacy_migrated
        self.migrated_keys = None if manifest.legacy_keys is None else set(manifest.legacy_keys)
        self.restored = None if manifest.restored_keys is None else set(manifest.restored_keys)


def _covered(path: str, members) -> bool:
    """Whether a manifest path belongs to one of ``members`` of its export."""
    for member in members:
        if member.handler is not Handler.DIRECTORY:
            if path == member.path:
                return True
        elif member.path == "." or path.startswith(member.path.rstrip("/") + "/"):
            return True
    return False


def _scanned_by(path: str, members) -> bool:
    """Whether a scan of one of ``members`` reaches ``path``.

    Like :func:`_covered`, but a directory member that is not recursive
    reaches only the files directly in it.
    """
    for member in members:
        if member.handler is not Handler.DIRECTORY:
            if path == member.path:
                return True
            continue
        if member.path == ".":
            rest = path
        elif path.startswith(member.path.rstrip("/") + "/"):
            rest = path[len(member.path.rstrip("/")) + 1 :]
        else:
            continue
        if member.recursive or "/" not in rest:
            return True
    return False


class Publisher:
    """Epoch, manifests and fencing for the exports of one owner.

    Implements :class:`state_mirror.handlers.base.Publication` for the
    handlers. Used from the mirror loop thread only.
    """

    def __init__(
        self,
        classifier: Classifier,
        store: Store,
        *,
        ufm_version: str,
        written_by: str,
        claimant: str = "unknown",
        pod_uid: str = "unknown",
        delete_grace_s: float = DEFAULT_DELETE_GRACE_S,
        on_fenced: Optional[Callable[[int, str], None]] = None,
        on_revision: Optional[Callable[[str, int], None]] = None,
        monotonic: Callable[[], float] = time.monotonic,
    ):
        if classifier.identity is None:
            raise ValueError("a publisher needs a version 2 classifier with an owner")
        self.identity = classifier.identity
        self._store = store
        self._ufm_version = ufm_version
        self._written_by = written_by
        self._claimant = claimant
        self._pod_uid = pod_uid
        self._delete_grace_s = max(0.0, delete_grace_s)
        self._on_fenced = on_fenced
        self._on_revision = on_revision
        self._monotonic = monotonic
        self._record_key = keys.publisher_key(self.identity.deployment_id, self.identity.owner)
        self._channel = keys.events_channel(self.identity.deployment_id, self.identity.owner)
        self._exports = {
            export.name: _ExportState(
                export,
                keys.manifest_key(self.identity.deployment_id, self.identity.owner, export.name),
            )
            for export in classifier.exports
        }
        # Exports that a reload removed and whose manifest still lists files.
        # Their manifest is written once more, with no files, and then forgotten.
        self._retired: dict[str, _ExportState] = {}
        # Exports whose manifest is not written until the next reconfigure.
        self._suspended: set[str] = set()
        # Exports of the classifier whose ownership claim is rejected.
        self._rejected: frozenset[str] = frozenset()
        # The members with an old key that this pod was started with: restore
        # read those old keys. One that a reload adds later (in a new export or
        # in one that was there) was not restored, so the migration of its
        # export cannot be completed by this pod (see ``complete_migration``).
        self._restored_at_start = {
            name: _legacy_members(state.export) for name, state in self._exports.items()
        }
        self._entries = list(classifier.entries)
        self._retired_exports = classifier.retired_exports
        for state in self._exports.values():
            state.member_paths = _member_paths(classifier, state.export.name)
        # A classifier without exports (imports only). The publisher then only
        # takes the files out of the manifests an earlier pod of this owner
        # left, and holds the publisher record no longer than that takes.
        self.retire_only = not classifier.exports
        # Another install of this owner holds a claim (``set_other_install``).
        self._other_install = False
        # Directory members already reported by ``_report_uncovered``.
        self._uncovered_reported: set[str] = set()
        self.epoch: Optional[int] = None
        self.fenced = False
        self._record: Optional[PublisherRecord] = None
        self._record_stored: Optional[tuple[bytes, wire.Meta]] = None
        # Previous, attempted and rollback records survive an unavailable
        # readback. Claims and later writes must reconcile this transaction first.
        self._pending_activation_restore: Optional[
            tuple[PublisherRecord, PublisherRecord, PublisherRecord]
        ] = None
        # Bodies to delete: backend key -> monotonic time from which it may go.
        self._garbage: dict[str, float] = {}

    # --- start: take the epoch --------------------------------------------

    @property
    def started(self) -> bool:
        return self.epoch is not None

    def start(self) -> None:
        """Take the next epoch and stamp it on every manifest of this owner.

        Until every manifest carries the new epoch an older publisher could
        still pass its conditional write on one of them, so the publisher is not
        started (and publishes nothing) before this has completed. Raises on a
        backend failure; the caller retries.
        """
        loaded = {name: self._load(state) for name, state in self._exports.items()}
        left = self._find_left()
        if self.retire_only and (not left or self._other_install):
            # Nothing was published by this owner and nothing will be: no
            # epoch is taken, so its pods do not fence each other. The same
            # when another install of this owner holds a claim: the manifests
            # found are its own, and taking the epoch would stop it.
            self.epoch = 0
            log.info(
                "publisher %s has no exports and %s",
                self.identity.owner,
                "leaves the manifests to the other install of this owner"
                if left
                else "nothing to retire",
            )
            return
        # A smaller or older classifier cannot declare missing exports empty.
        self._validate_left(left)
        # The manifest of a removed export counts too: it is written once more,
        # and its epoch must not go down.
        highest = max(
            [m.epoch for m in loaded.values() if m is not None]
            + [manifest.epoch for _state, manifest in left.values()],
            default=0,
        )
        epoch = self._take_epoch(highest)
        # A reload may have registered another export after our first snapshot.
        # The record CAS validated its retirement; include its manifest in the
        # epoch stamp so an already in-flight old commit cannot publish it later.
        left = self._find_left()
        for name, state in self._exports.items():
            # No record yet (a first start, or a manifest from before the
            # record): restore ran with this classifier just before.
            named = {m.legacy_key for m in state.export.members if m.legacy_key}
            self._stamp_manifest(state, loaded[name], epoch, restored=named)
            self._take_restore_record(name, state)
            self._drop_uncovered(state)
        retired: dict[str, _ExportState] = {}
        for name, (state, manifest) in left.items():
            # Every manifest of this owner gets the epoch, an empty one too: a
            # pod that is being replaced could otherwise still write to an
            # export that this one no longer has, and nothing would undo it.
            state.withheld = manifest.withheld
            state.member_paths = frozenset(manifest.deleted)
            self._stamp_manifest(
                state, manifest, epoch, provisional=manifest.provisional, retiring=True
            )
            if self._retire(name, state):
                retired[name] = state
        self._retired = retired
        self.epoch = epoch
        log.info(
            "publisher %s started with epoch %d (%d export(s))",
            self.identity.owner,
            epoch,
            len(self._exports),
        )

    def _validate_left(self, left) -> None:
        self._require_retirement(
            name
            for name, (_state, manifest) in left.items()
            if not manifest.provisional and (manifest.files or not manifest.complete)
        )

    def _validate_holder(self, holder, left=None) -> None:
        self._require_retirement(set(holder.exports or ()) - set(self._exports))
        if holder.exports is None:
            # A legacy writer has no activation barrier. Its prepared
            # exports cannot be assumed abandoned while it can publish.
            self._require_retirement(
                name
                for name, (_state, manifest) in (
                    self._find_left() if left is None else left
                ).items()
                if manifest.provisional
            )

    def validate_retirement(self) -> None:
        """Read-only preflight. Startup repeats these checks during takeover."""
        left = self._find_left()
        self._validate_left(left)
        stored = self._store.get(self._record_key)
        if stored is not None:
            wire.verify_identity(stored[1], self._record_key, self.identity)
            holder = PublisherRecord.from_body(stored[0], self._record_key)
            self._validate_holder(holder, left)

    def _require_retirement(self, names, classifier=None) -> None:
        allowed = set(
            classifier.retired_exports if classifier is not None else self._retired_exports
        )
        missing = sorted(set(names) - allowed - self._rejected)
        if missing:
            raise PublisherRetirementError(
                "export(s) "
                + ", ".join(missing)
                + " are absent from this classifier; preserve them or explicitly name them "
                "in retiredExports to retire them and empty subscriber views"
            )

    def _drop_uncovered(self, state: _ExportState) -> None:
        """Take out of the file list what no member of the export covers.

        A member can be removed from an export together with a pod restart, and
        then no running sidecar saw it go. Its files leave the manifest with
        the first write of this pod, so subscribers stop seeing them. The
        bodies stay in the backend, as after a reload.

        A path whose body a member of the export still uses stays for now: the
        member moved and kept its key. Its old listing is what makes restore
        find the saved body, so it leaves only when the body is published at
        the new path (see ``published``).
        """
        entries = [entry for entry in self._entries if entry.export == state.export.name]
        dropped = []
        for path, listed in state.files.items():
            if _covered(path, state.export.members):
                continue
            key = listed.key or state.export.key_prefix + path
            if any(
                key.startswith(entry.redis_key_prefix)
                if entry.is_directory
                else key == entry.redis_key
                for entry in entries
            ):
                state.moved[key] = path
            else:
                dropped.append(path)
        for path in dropped:
            del state.files[path]
        if dropped:
            state.dirty = True
            log.warning(
                "export %s no longer has the member(s) of %d listed file(s); taking them "
                "out of its manifest (their stored bodies are kept)",
                state.export.name,
                len(dropped),
            )

    def _find_left(self) -> dict[str, tuple[_ExportState, Manifest]]:
        """The manifests of this owner for exports that its classifier does not have.

        An export can be removed from the classifier together with a pod
        restart, and then no running sidecar saw it go. ``start`` stamps each
        of them and retires those that still list files (see ``_retire``).
        """
        prefix = keys.manifest_prefix(self.identity.deployment_id, self.identity.owner)
        left: dict[str, tuple[_ExportState, Manifest]] = {}
        for key in self._store.list_keys(prefix):
            name = key[len(prefix) :]
            if name.endswith(wire.META_SUFFIX) or name in self._exports:
                continue
            state = _ExportState(Export(name, "", "", "", ()), key)
            manifest = self._load(state)
            if manifest is None:
                continue
            state.export = Export(name, "", "", manifest.key_prefix, ())
            left[name] = (state, manifest)
        return left

    def _retire(self, name: str, state: _ExportState) -> bool:
        """Prepare the next write of a manifest that was left; say whether it needs one.

        Its files leave the manifest, so subscribers stop seeing them. The
        bodies stay in the backend, as after a reload. An export whose claim is
        rejected is still in the classifier: it keeps its file list for restore
        and is marked withheld.
        """
        if not state.files and (state.complete or name in self._rejected):
            # Nothing is listed and the empty list already says so (or there
            # is nothing to withhold). An empty list that is not complete
            # removes nothing at a reader: it is written again as complete.
            return False
        state.retired = True
        if name in self._rejected:
            if state.withheld:
                return False
            state.withheld = True
            state.dirty = True
            log.warning(
                "the ownership claim of export %s is rejected; withholding its %d "
                "file(s) from readers (the list is kept for restore)",
                name,
                len(state.files),
            )
            return True
        log.warning(
            "export %s is no longer in the classifier; taking its %d file(s) out of "
            "its manifest (their stored bodies are kept)",
            name,
            len(state.files),
        )
        state.files = {}
        state.withheld = False
        # The export is gone on purpose: its empty list is the whole truth.
        state.complete = True
        state.dirty = True
        return True

    def _load(self, state: _ExportState) -> Optional[Manifest]:
        state.stored = _read(self._store, state.manifest_key)
        if state.stored is None:
            return None
        return _manifest_of(state.stored, self.identity, state.export.name)

    def _take_epoch(self, at_least: int) -> int:
        """Write the publisher record with the next epoch; the last writer wins.

        The epoch is also raised above every epoch found in a manifest, so a
        lost publisher record cannot make this owner publish with a number that
        subscribers would ignore as old.
        """
        for _attempt in range(_MAX_ATTEMPTS):
            stored = _read(self._store, self._record_key)
            previous = 0
            if stored is not None:
                wire.verify_identity(stored[1], self._record_key, self.identity)
                holder = PublisherRecord.from_body(stored[0], self._record_key)
                previous = holder.epoch
                # Activation and takeover CAS the same record. If the live pod
                # activated an export after our manifest reads, refuse before
                # fencing it; if takeover wins, activation must fail instead.
                self._validate_holder(holder)
            now = wire.utcnow_iso()
            record = PublisherRecord(
                epoch=max(previous, at_least) + 1,
                claimant=self._claimant,
                pod_uid=self._pod_uid,
                started_at=now,
                heartbeat_at=now,
                state_mirror_version=self._written_by,
                exports=tuple(sorted(self._exports)),
            )
            written = self._put_control(
                self._record_key, stored, record.to_body(), PUBLISHER_HANDLER
            )
            if written is not None:
                self._record, self._record_stored = record, written
                return record.epoch
            log.info("publisher record changed while taking the epoch; reading it again")
        raise PublisherError(f"{self._record_key}: could not take an epoch, record keeps changing")

    def _activate_exports(self, names: set[str]) -> None:
        """Register a reload before activation, serialized against epoch takeover."""
        self.reconcile_activation()
        # A heartbeat may have reached the store without its reply. Refresh
        # the CAS input for removals as well as additions.
        if self._check_fence():
            raise PublisherError("a newer publisher took the epoch before export activation")
        for _attempt in range(_MAX_ATTEMPTS):
            record = replace(self._record, exports=tuple(sorted(names)), activation_id=uuid4().hex)
            try:
                written = self._put_control(
                    self._record_key, self._record_stored, record.to_body(), PUBLISHER_HANDLER
                )
            except Exception:
                previous = PublisherRecord.from_body(self._record_stored[0], self._record_key)
                rollback = replace(previous, activation_id=uuid4().hex)
                self._pending_activation_restore = previous, record, rollback
                if self.reconcile_activation(complete=True):
                    return
                raise
            if written is not None:
                self._record, self._record_stored = record, written
                return
            if self._check_fence():
                raise PublisherError("a newer publisher took the epoch before export activation")
        raise PublisherError(
            f"{self._record_key}: could not activate exports, record keeps changing"
        )

    def reconcile_activation(self, complete: bool = False) -> bool:
        """Confirm an uncertain activation or undo it before rolling claims back.

        Only the still-running reload may complete activation. Later callers
        retain the old classifier and CAS-undo its registration instead. A total
        backend outage keeps this pending; it is never reported as rolled back.
        """
        if self._pending_activation_restore is None:
            return False
        previous, attempted, rollback = self._pending_activation_restore
        undo_error = None
        for _attempt in range(_MAX_ATTEMPTS):
            stored = _read(self._store, self._record_key)
            if stored is None:
                raise PublisherError("publisher record disappeared during activation readback")
            wire.verify_identity(stored[1], self._record_key, self.identity)
            current = PublisherRecord.from_body(stored[0], self._record_key)
            if current.epoch > previous.epoch:
                self._pending_activation_restore = None
                self._check_fence(stored)
                raise PublisherError("a newer publisher took the epoch during activation readback")
            if stored[0] == rollback.to_body() or (complete and stored[0] == attempted.to_body()):
                self._record, self._record_stored = current, stored
                self._pending_activation_restore = None
                return stored[0] == attempted.to_body()
            # Ignore only heartbeat drift. Epoch, pod, exports and activation
            # token must still match before undoing the uncertain write.
            if (
                current != replace(previous, heartbeat_at=current.heartbeat_at)
                and current != attempted
            ):
                self.fenced = True
                if self._on_fenced is not None:
                    self._on_fenced(current.epoch, current.pod_uid)
                log.error("publisher fenced after unexpected activation readback")

                raise PublisherError(
                    "publisher record changed unexpectedly during activation readback"
                )
            if undo_error is not None:
                # One confirmation read is enough; leave uncertain undo work
                # pending rather than repeatedly issuing failing writes.
                raise undo_error
            try:
                written = self._put_control(
                    self._record_key, stored, rollback.to_body(), PUBLISHER_HANDLER
                )
            except Exception as exc:
                undo_error = exc
                continue
            if written is not None:
                self._record, self._record_stored = rollback, written
                self._pending_activation_restore = None
                return False
        raise PublisherError("could not reconcile activation: publisher record keeps changing")

    def _stamp_manifest(
        self,
        state: _ExportState,
        manifest: Optional[Manifest],
        epoch: int,
        restored: Optional[set[str]] = None,
        replace_restored: bool = False,
        provisional: bool = False,
        retiring: bool = False,
    ) -> None:
        """Rewrite the manifest with ``epoch``; same files, same revision.

        A manifest that already carries a higher epoch belongs to a publisher
        that started after this one took ``epoch``. It is left as it is and the
        stamp fails: the epoch in a manifest never goes down.

        ``restored`` is written as the record of the old keys that restore read
        when the manifest has none (or, with ``replace_restored``, in any
        case). It goes out with the stamp, so it does not depend on a later
        manifest write.
        """
        for _attempt in range(_MAX_ATTEMPTS):
            # A prepared export can become established after the startup read.
            # Revalidate on every CAS retry before a smaller classifier stamps
            # or retires state published by the previous pod in that window.
            if (
                retiring
                and manifest is not None
                and not manifest.provisional
                and (manifest.files or not manifest.complete)
            ):
                self._require_retirement((state.export.name,))
            if manifest is not None and manifest.epoch > epoch:
                raise PublisherError(
                    f"{state.manifest_key}: written with epoch {manifest.epoch} by a newer "
                    f"publisher; this publisher took epoch {epoch} and does not overwrite it"
                )
            if manifest is not None:
                state.previous_handlers = manifest.handlers
                state.files = dict(manifest.files)
                state.revision = manifest.revision
                state.deleted = set(manifest.deleted) & state.member_paths
                state.take_mark(manifest)
                state.complete = manifest.complete
            if restored is not None and (replace_restored or state.restored is None):
                state.restored = set(restored)
            # Only a newly created, never-published reload manifest may carry
            # this mark. A CAS collision can reveal an established manifest;
            # never relabel that manifest as provisional, even if it is empty.
            prepared = self._manifest(state, epoch, state.revision)
            body = replace(
                prepared,
                provisional=provisional and (manifest is None or manifest.provisional),
            ).to_body()
            written = self._put_control(state.manifest_key, state.stored, body, MANIFEST_HANDLER)
            if written is not None:
                state.stored = written
                state.dirty = False
                state.migrated_stored = state.legacy_migrated and not state.unmigrated
                self._report_revision(state)
                return
            manifest = self._load(state)
        raise PublisherError(f"{state.manifest_key}: could not stamp the epoch, it keeps changing")

    # --- reload: a changed classifier while running --------------------------

    def reconfigure(
        self, classifier: Classifier, progress: Optional[Callable[[], None]] = None
    ) -> list[str]:
        """Switch to the exports of a reloaded classifier; return the removed names.

        ``progress`` is called after each export that was read and stamped, so a
        caller with a liveness deadline can show that the reload is still moving.

        A new export gets its manifest stamped with the current epoch before
        anything is published to it. The prepared export set is then registered
        in the publisher record before activation, serializing it with takeover.
        Both operations can fail; they run before changing the active exports,
        so the caller keeps the previous classifier on failure.

        Files that the new classifier no longer names leave the manifest with the
        next write, so subscribers stop seeing them. Their bodies stay in the
        backend: a mistake in a classifier change must not destroy stored state.

        An export that is gone because its ownership claim is rejected (see
        :meth:`set_rejected`) keeps its file list: its manifest is written with
        ``withheld``, so readers see no files and restore still finds them.
        """
        self.reconcile_activation()
        if self.fenced:
            raise PublisherError("a fenced publisher cannot reload its exports")
        if classifier.identity != self.identity:
            raise PublisherError(
                f"a reload cannot change the deployment or the owner "
                f"({self.identity} to {classifier.identity})"
            )
        wanted = {export.name: export for export in classifier.exports}
        self._require_retirement(set(self._exports) - set(wanted), classifier)
        if self.retire_only and wanted:
            raise PublisherError(
                "this publisher was started without exports; restart the pod to publish exports"
            )
        adds = self.started and any(name not in self._exports for name in wanted)
        # A replacement pod may hold the publisher record and not know the
        # export that is added here; no manifest of it would stop this pod.
        if adds and self._check_fence():
            raise PublisherError(
                "a newer publisher holds the record of this owner; no export is added"
            )
        added: dict[str, _ExportState] = {}
        for name, export in wanted.items():
            if name in self._exports:
                continue
            state = self._retired.get(name) or self._new_state(export)
            # Before the stamp, which keeps the recorded deletes of these paths only.
            state.member_paths = _member_paths(classifier, name)
            if self.started and state.stored is None:
                manifest = self._load(state)
                if manifest is not None and manifest.epoch > self.epoch:
                    self._check_fence()
                    raise PublisherError(
                        f"{state.manifest_key}: written with epoch {manifest.epoch}, "
                        f"this publisher has epoch {self.epoch}"
                    )
                # An export that the classifier file adds was not restored
                # into this pod. One that was declared at the start and is only
                # accepted now was, and keeps the record it has.
                new = name not in self._restored_at_start
                self._stamp_manifest(
                    state,
                    manifest,
                    self.epoch,
                    restored=set() if new else None,
                    replace_restored=new,
                    provisional=True,
                )
                self._take_restore_record(name, state)
            added[name] = state
            if progress is not None:
                progress()

        if self.started and set(wanted) != set(self._exports):
            self._activate_exports(set(wanted))

        removed = [name for name in self._exports if name not in wanted]
        for name in removed:
            state = self._exports.pop(name)
            if state.files or state.dirty or (not state.complete and name not in self._rejected):
                if name in self._rejected:
                    state.withheld = True
                else:
                    state.files = {}
                    state.removed_keys = []
                    state.complete = True
                state.dirty = True
                state.retired = True
                self._retired[name] = state
        for name, state in self._exports.items():
            self._narrow(state, wanted[name])
        for name, state in added.items():
            self._retired.pop(name, None)
            state.retired = False
            state.unconfirmed = self.started
            if state.withheld:
                state.withheld = False
                state.dirty = True
            self._narrow(state, wanted[name])
            self._exports[name] = state
        self._entries = list(classifier.entries)
        self._retired_exports = classifier.retired_exports
        for name, state in sorted(self._exports.items()):
            if self._not_restored(name, state) and state.unmigrated:
                log.warning(
                    "export %s got old keys (legacyKey) while running; they are read at the "
                    "next pod start, and its migration completes after that",
                    name,
                )
        for name, state in self._exports.items():
            # A member added here is recorded when it is deleted later; the
            # record of a member that is gone leaves the manifest.
            state.member_paths = _member_paths(classifier, name)
            if state.deleted - state.member_paths:
                state.deleted &= state.member_paths
                state.dirty = True
        # The classifier decides again which exports are published.
        self._suspended = set()
        return removed

    def set_rejected(self, names: set[str]) -> None:
        """Name the exports of the classifier whose ownership claim is rejected.

        Called before the reconfigure that drops them, and before the start.
        Such an export is not removed by the operator, so its manifest keeps
        its file list and is marked ``withheld``: when the conflict is solved,
        a new pod restores the state of the owner and nothing is swept.
        """
        self._rejected = frozenset(names)

    def set_other_install(self, present: bool) -> None:
        """Say whether another install of this owner holds a claim in the index."""
        self._other_install = present

    def withhold_unstarted(self, names: set[str]) -> int:
        """Mark the stored manifests of ``names`` withheld, without taking an epoch.

        For a sidecar that finds every export rejected at its start: the
        publisher is then not started, and the manifests that an earlier pod
        of this claimant wrote would go on listing files. Each is rewritten
        with the epoch it has, one revision up and ``withheld``; the file list
        stays for restore. A write that is refused is tried again by the next
        call. The caller names only exports that another *owner* holds: where
        another install of this owner holds the path, the manifests are its own.
        Returns how many manifests were written.
        """
        if self.started:
            return 0
        written = 0
        for name in sorted(names):
            key = keys.manifest_key(self.identity.deployment_id, self.identity.owner, name)
            stored = _read(self._store, key)
            if stored is None:
                continue
            manifest = _manifest_of(stored, self.identity, name)
            if manifest.withheld or not manifest.files:
                continue
            manifest.withheld = True
            manifest.revision += 1
            manifest.updated_at = wire.utcnow_iso()
            event = _dumps({"export": name, "epoch": manifest.epoch, "revision": manifest.revision})
            if self._put_control(
                key, stored, manifest.to_body(), MANIFEST_HANDLER, event=(self._channel, event)
            ):
                written += 1
                log.warning(
                    "the ownership claim of export %s is rejected; withholding its %d file(s) "
                    "from readers (the list is kept for restore)",
                    name,
                    len(manifest.files),
                )
        return written

    def suspend(self, names: set[str]) -> None:
        """Write no manifest of the exports ``names`` until the next reconfigure.

        For an export that must stop at once while the reconfigure that drops
        it cannot run: a manifest change that was already waiting is not
        written either. The stored manifest stays as it is.
        """
        self._suspended |= names & self._exports.keys()

    def _new_state(self, export: Export) -> _ExportState:
        return _ExportState(
            export,
            keys.manifest_key(self.identity.deployment_id, self.identity.owner, export.name),
        )

    @staticmethod
    def _narrow(state: _ExportState, export: Export) -> None:
        """Keep in the file list only what a member of ``export`` covers.

        The files of a member that was removed leave the manifest. The files of
        a member that changed are published again by the scan that follows the
        reload; what that scan does not find leaves the list then, and not
        before, so a scan that fails does not take a saved file out of it.
        """
        old = {member.handler.value for member in state.export.members}
        if old != {member.handler.value for member in export.members}:
            if state.previous_handlers is not None:
                state.previous_handlers = tuple(sorted(old.union(state.previous_handlers)))
            state.dirty = True
        unchanged = set(state.export.members) & set(export.members)
        if state.export.root != export.root:
            unchanged = set()
        state.export = export
        dropped = []
        for path in state.files:
            if _covered(path, unchanged):
                continue
            if _covered(path, export.members):
                # The member changed and still has this path. The listing is
                # what restore goes by, so it stays until the member has been
                # published again (see ``settled``).
                state.stale.add(path)
            else:
                dropped.append(path)
        for path in dropped:
            del state.files[path]
        state.stale &= state.files.keys()
        if dropped:
            state.dirty = True
            if set(export.members) - unchanged:
                # Files of a member that changed are off the list until the scan
                # that follows has published them again. Until then the list
                # must not be read as "these files are gone".
                state.complete = False

    # --- Publication, for the handlers -------------------------------------

    def stamp(self, export: str) -> tuple[int, int]:
        """Epoch and the revision of the manifest that will list the body."""
        return self.epoch, self._exports[export].revision + 1

    def published(self, file: PublishedFile) -> None:
        state = self._exports[file.export]
        key = None if file.key == state.export.key_prefix + file.path else file.key
        entry = ManifestFile(file.content_hash, file.size, file.mode, state.revision + 1, key)
        current = state.files.get(file.path)
        if current is None or not current.same_content(entry):
            state.files[file.path] = entry
            state.dirty = True
        if file.path in state.deleted:
            state.deleted.discard(file.path)
            state.dirty = True
        state.stale.discard(file.path)
        # The body of a member that moved is listed at its new path now.
        old = state.moved.pop(file.key, None)
        if old is not None and old != file.path and old in state.files:
            del state.files[old]
            state.dirty = True
        # A file that is published again is no longer waiting to be deleted.
        self._garbage.pop(file.key, None)
        if file.key in state.removed_keys:
            state.removed_keys.remove(file.key)

    def removed(self, export: str, path: str) -> int:
        """Take ``path``, or every file below it, out of the next manifest.

        Called only for a delete the sidecar observed. Returns how many files
        left the manifest. Their bodies are deleted later, after the manifest
        that no longer lists them has been written.
        """
        state = self._exports[export]
        if path in state.files:
            # A file was deleted. Files that are listed below its name were
            # published after it: a directory took the name. They stay.
            targets = [path]
        else:
            below = path.rstrip("/") + "/"
            targets = [p for p in state.files if p.startswith(below)]
        for target in targets:
            entry = state.files.pop(target)
            state.stale.discard(target)
            state.removed_keys.append(entry.key or state.export.key_prefix + target)
            state.dirty = True
        if path in state.member_paths and path not in state.deleted:
            state.deleted.add(path)
            state.dirty = True
        if state.unmigrated:
            state.observed_deletes.add(path)
        return len(targets)

    def settled(self, entry: Any) -> None:
        """``entry`` was published without a failure: drop what it no longer has.

        After a reload changed the member, its earlier files stayed listed.
        Those that this pass did not publish again leave the list now. Their
        bodies stay in the backend.
        """
        state = self._exports.get(entry.export)
        if state is None or not state.stale:
            return
        path = entry.export_path
        below = "" if path == "." else path.rstrip("/") + "/"
        gone = []
        # A path that a scan of another member of the export reaches (a
        # database below a directory that is not recursive) is that member's
        # to settle. One that no member's scan reaches is settled here.
        others = [member for member in state.export.members if member.path != path]
        for p in state.stale:
            if not (p.startswith(below) if entry.is_directory else p == path):
                continue
            if _scanned_by(p, others):
                continue
            rest = p[len(below) :]
            if entry.is_directory and not entry.recursive and "/" in rest:
                # The member no longer reaches this path: later scans skip it,
                # so its listing must go now, whether or not the file exists.
                gone.append(p)
                continue
            local = os.path.join(entry.path, rest) if entry.is_directory else entry.path
            if not os.path.lexists(local):
                # Nothing was published for it and its file is not there: a
                # deletion nobody observed. The listing (and the body it points
                # at) stays until the file is published again or its deletion
                # is confirmed, so the next pod still restores it.
                continue
            gone.append(p)
        for p in gone:
            state.stale.discard(p)
            if state.files.pop(p, None) is not None:
                state.dirty = True

    def listed_keys(self) -> set[str]:
        """Backend keys of every body a manifest of this owner lists."""
        return {
            entry.key or state.export.key_prefix + path
            for state in self._exports.values()
            for path, entry in state.files.items()
        }

    def awaiting_delete(self) -> set[str]:
        """Keys of bodies that left a manifest and are not deleted yet."""
        waiting = set(self._garbage)
        for state in self._exports.values():
            waiting.update(state.removed_keys)
        return waiting

    # --- migration from the keys of an ``entries`` classifier ---------------

    def migration_pending(self) -> list[str]:
        """Exports that restore still reads from the old keys.

        An export counts until the manifest that carries its mark is stored.
        """
        return sorted(
            name
            for name, state in self._exports.items()
            if state.has_legacy_keys and (not state.migrated_stored or state.unmigrated)
        )

    def complete_migration(self) -> list[str]:
        """Mark every export as migrated; the next manifest write records it.

        Called after a full scan in which every body was written. From the
        manifest that carries the mark on, restore reads only this owner's own
        keys. The old keys are left as they are, for a rollback.

        An export that got an old key by a reload while running is left out,
        whether the reload added the export or only a member (or a
        ``legacyKey``) of it. That old key was not restored into this pod, so a
        file that exists only there is not local and was not copied. The
        export stays pending until the next pod start, where restore reads
        the old keys first.

        The old key of a single file is covered only when nothing can be lost
        with it (see ``_copied``). The others of the export are marked; the
        export is returned once all of them are.
        """
        marked = []
        for name, state in sorted(self._exports.items()):
            pending = state.unmigrated
            if not pending or self._not_restored(name, state):
                continue
            copied = {
                member.legacy_key
                for member in state.export.members
                if member.legacy_key in pending and self._copied(state, member)
            }
            if not copied:
                continue
            state.migrated_keys = (state.migrated_keys or set()) | copied
            state.legacy_migrated = True
            state.dirty = True
            if copied == pending:
                marked.append(name)
        return marked

    def _copied(self, state: _ExportState, member: Any) -> bool:
        """Whether restore can stop reading the old key of ``member``.

        A single file that is in the manifest was published under its own key.
        One whose delete was observed is gone on purpose. Otherwise the file is
        missing here without a word (a SQLite database that was deleted keeps
        its snapshot for recovery, and a file can vanish before the first
        scan): if the old key still holds a body, that body is the only copy
        and restore must go on reading it. A directory is held to the same
        rule for each child stored under its old prefix.
        """
        try:
            if member.handler is Handler.DIRECTORY:
                missing = [
                    child
                    for child in old_children(self._store, member.legacy_key)
                    if not self._accounted_for(
                        state, os.path.normpath(os.path.join(member.path, child))
                    )
                ]
                self._report_uncovered(state, member, missing)
                return not missing
            if member.path in state.files or member.path in state.deleted:
                return True
            return self._store.get_meta(member.legacy_key) is None
        except Exception:
            log.exception("cannot read old key %s; its migration stays pending", member.legacy_key)
            return False

    def _report_uncovered(self, state: _ExportState, member: Any, missing: list[str]) -> None:
        """Say once which old children a directory that is not recursive cannot publish.

        An ``entries`` classifier may have stored the directory recursively. A
        member without ``recursive: true`` never scans a child in a
        subdirectory, so that child is restored from the old key at every start
        and never published: its migration cannot complete, and changes to it
        are lost at the next restart.
        """
        nested = sorted(child for child in missing if "/" in child)
        if member.recursive or not nested or member.legacy_key in self._uncovered_reported:
            return
        self._uncovered_reported.add(member.legacy_key)
        shown = ", ".join(nested[:5]) + (" ..." if len(nested) > 5 else "")
        log.warning(
            "export %s: directory %s is not recursive, and its old key %s holds %d file(s) in "
            "subdirectories (%s). They are restored but never published, so the migration "
            "of this export stays pending. Set 'recursive: true' on the member to keep "
            "them, or delete them from the old key if they are no longer needed",
            state.export.name,
            member.path,
            member.legacy_key,
            len(nested),
            shown,
        )

    @staticmethod
    def _accounted_for(state: _ExportState, path: str) -> bool:
        """Whether the old child ``path`` is published, replaced, or deleted on purpose."""
        parts = path.split(os.sep)
        above = {os.sep.join(parts[:n]) for n in range(1, len(parts) + 1)}
        if above & state.files.keys() or above & state.observed_deletes:
            # Listed itself, below a file that took its place, or deleted (alone
            # or with a directory above it).
            return True
        below = path + os.sep
        return any(listed.startswith(below) for listed in state.files)

    def old_key_holds_state(self, entry: Any) -> bool:
        """Read whether the old key (``legacyKey``) of ``entry`` holds state.

        This is the only backend read of the decision in
        :meth:`holds_unrestored_state`. A reload makes it before it changes
        anything, so a backend error leaves the previous classifier in place.
        """
        if entry.is_directory:
            return any(True for _ in old_children(self._store, entry.legacy_key))
        return self._store.get_meta(entry.legacy_key) is not None

    def holds_unrestored_state(self, entry: Any, old_key_holds_state: bool) -> bool:
        """Whether ``entry`` must not be published by this pod.

        True for a member with an old key (``legacyKey``) that a reload added
        while running, as long as that old key holds state
        (``old_key_holds_state``, read with :meth:`old_key_holds_state`).
        Restore did not read it into this pod, so what is on disk at the
        member's path is not that state (it may be a default from the image).
        Publishing it would put it under the new key, where the next restore
        prefers it to the old key. The member is published after the next pod
        start. This reads nothing from the backend.
        """
        if entry.legacy_key is None or entry.export not in self._exports:
            return False
        state = self._exports[entry.export]
        if entry.legacy_key not in state.unmigrated:
            return False
        restored = self._restored_at_start.get(entry.export, frozenset())
        member = next((m for m in state.export.members if m.legacy_key == entry.legacy_key), None)
        if member is None or (state.export.root, member) in restored:
            return False
        return old_key_holds_state

    def was_restored(self, entry: Any) -> bool:
        """Whether restore read the old key of ``entry`` at the start of this pod."""
        state = self._exports.get(entry.export)
        if state is None or entry.legacy_key is None:
            return True
        restored = self._restored_at_start.get(entry.export, frozenset())
        return any(
            member.legacy_key == entry.legacy_key and (state.export.root, member) in restored
            for member in state.export.members
        )

    def _not_restored(self, name: str, state: _ExportState) -> bool:
        """Whether ``state`` names an old key that restore did not read at pod start."""
        restored = self._restored_at_start.get(name, frozenset())
        return bool(_legacy_members(state.export) - restored)

    def _take_restore_record(self, name: str, state: _ExportState) -> None:
        """Go by the manifest's record of what restore read, where it has one.

        The classifier alone says too much after a reload added a member with
        an old key and only the sidecar started again: the member is in the
        classifier, and restore did not run for it.
        """
        if state.restored is None or name not in self._restored_at_start:
            return
        self._restored_at_start[name] = frozenset(
            (root, member)
            for root, member in self._restored_at_start[name]
            if member.legacy_key in state.restored
        )

    def scan_finished(self, failed_exports: set[str]) -> list[str]:
        """Record which exports the full scan that just ended published completely.

        ``failed_exports`` are the exports with a file the scan could not
        publish. The next commit writes the manifest of every export whose mark
        changed, and the first revision of an export that has none: an export
        without files would otherwise stay at revision 0, which a subscriber
        reads as "not published yet". Returns the names of those exports.
        """
        changed = []
        for name, state in sorted(self._exports.items()):
            self._settle_path_types(state)
            complete = name not in failed_exports
            if complete and not state.moved and not state.stale:
                current = {member.handler.value for member in state.export.members}
                previous = state.previous_handlers
                if previous is None or not current.issuperset(previous):
                    state.dirty = True
                state.previous_handlers = ()
            if state.complete != complete or (complete and state.revision == 0):
                state.complete = complete
                state.dirty = True
                changed.append(name)
        return changed

    @staticmethod
    def _settle_path_types(state: _ExportState) -> None:
        """Take a path off the list that a newer entry contradicts.

        A path that changed between a file and a directory while no watcher saw
        the deletion leaves both names listed: ``tree/x`` and ``tree/x/z``. No
        reader can apply that list. The entry published later is the one the
        files hold now; the older one goes, and its body is deleted after the
        manifest that no longer lists it, as for a deletion that was seen.
        """
        for path in sorted(state.files):
            entry = state.files.get(path)
            if entry is None:
                continue
            parts = path.split("/")
            for depth in range(1, len(parts)):
                parent = "/".join(parts[:depth])
                above = state.files.get(parent)
                if above is None or above.revision == entry.revision:
                    continue
                gone = parent if above.revision < entry.revision else path
                dropped = state.files.pop(gone)
                state.stale.discard(gone)
                state.removed_keys.append(dropped.key or state.export.key_prefix + gone)
                state.dirty = True
                if gone == path:
                    break

    # --- commit: write the manifests ---------------------------------------

    def commit(self) -> MirrorResult:
        """Write the manifest of every export whose file list changed."""
        try:
            self.reconcile_activation()
        except Exception as exc:
            return MirrorResult(failures=(exc,))
        writes = 0
        failures: list[BaseException] = []
        for state in [*self._exports.values(), *self._retired.values()]:
            if self.fenced:
                break
            if not state.dirty or (not state.retired and state.export.name in self._suspended):
                continue
            try:
                if state.unconfirmed:
                    # First write of an export that a reload added: a newer
                    # publisher that does not have it left nothing in its
                    # manifest to refuse this write.
                    if self._check_fence():
                        break
                    state.unconfirmed = False
                if self._commit_export(state):
                    writes += 1
            except Exception as exc:
                if getattr(exc, "reason", None) == "toolarge":
                    log.error(
                        "export %s lists %d file(s) and its manifest no longer fits in one "
                        "backend object; nothing of this export is published until it has "
                        "fewer files (split the export, or use the redis backend): %s",
                        state.export.name,
                        len(state.files),
                        exc,
                    )
                else:
                    log.exception("manifest write failed for export %s", state.export.name)
                failures.append(exc)
        for name in [name for name, state in self._retired.items() if not state.dirty]:
            del self._retired[name]
        if self.retire_only and not self._retired:
            # Every manifest is empty: stand down, the record is not kept alive.
            self._record = None
        return MirrorResult(writes=writes, failures=tuple(failures))

    def _commit_export(self, state: _ExportState) -> bool:
        revision = state.revision + 1
        manifest = self._manifest(state, self.epoch, revision)
        event = _dumps({"export": state.export.name, "epoch": self.epoch, "revision": revision})
        written = self._put_control(
            state.manifest_key,
            state.stored,
            manifest.to_body(),
            MANIFEST_HANDLER,
            event=(self._channel, event),
        )
        if written is None:
            self._refused(state)
            return False
        state.stored = written
        state.revision = revision
        state.dirty = False
        state.migrated_stored = state.legacy_migrated and not state.unmigrated
        due = self._monotonic() + self._delete_grace_s
        for key in state.removed_keys:
            self._garbage[key] = due
        state.removed_keys = []
        self._report_revision(state)
        log.info(
            "published manifest of export %s: revision %d, %d file(s)",
            state.export.name,
            revision,
            len(state.files),
        )
        return True

    def _refused(self, state: _ExportState) -> None:
        """A manifest write was refused: find out whether this publisher is stale."""
        if self._check_fence():
            return
        # Still the newest publisher: the manifest is not what was expected
        # (an earlier write of ours landed after it was reported failed, or an
        # older publisher wrote before it was fenced). Take what is stored as the
        # new expectation and publish our file list on the next cycle.
        log.warning(
            "manifest of export %s changed under the current publisher; reading it again",
            state.export.name,
        )
        manifest = self._load(state)
        if manifest is not None:
            state.revision = max(state.revision, manifest.revision)
            if manifest.restored_keys is not None:
                # What restore read in the pod that replaces this one: writing
                # the shorter record of this pod over it would make the new
                # sidecar hold a member that was restored, and never save it.
                # The record only grows while a pod lives, so the union is safe.
                state.restored = (state.restored or set()) | set(manifest.restored_keys)

    def pending_manifests(self) -> list[str]:
        """Exports whose latest manifest still needs a successful write."""
        return sorted(
            name
            for exports in (self._exports, self._retired)
            for name, state in exports.items()
            if state.dirty
        )

    def can_flush(self) -> bool:
        """Confirm the epoch before writing even the first body on shutdown."""
        self.reconcile_activation()
        return self.started and not self.fenced and not self._check_fence()

    def _check_fence(self, stored: Optional[tuple[bytes, wire.Meta]] = None) -> bool:
        """Read the publisher record; fence this publisher if a newer one holds it."""
        if self.retire_only and self._record is None:
            return False
        if stored is None:
            stored = _read(self._store, self._record_key)
        if stored is None:
            return False
        record = PublisherRecord.from_body(stored[0], self._record_key)
        if record.epoch <= self.epoch:
            self._record_stored = stored
            return False
        if self.retire_only:
            # Another pod of this owner retires the manifests. This pod has
            # nothing else to publish, so it stands down and is not fenced: it
            # stays ready and keeps its import claims.
            log.info(
                "publisher %s: pod %s took epoch %d; leaving the removed exports to it",
                self.identity.owner,
                record.pod_uid,
                record.epoch,
            )
            self._retired = {}
            self._record = None
            return True
        self.fenced = True
        log.error(
            "publisher %s is fenced: epoch %d was taken by pod %s (%s); this publisher has "
            "epoch %d and stops writing to the backend",
            self.identity.owner,
            record.epoch,
            record.pod_uid,
            record.claimant,
            self.epoch,
        )
        if self._on_fenced is not None:
            self._on_fenced(record.epoch, record.pod_uid)
        return True

    def heartbeat(self) -> MirrorResult:
        """Rewrite the publisher record once per full scan.

        Shows the owner as running, and is the periodic check for a newer
        publisher when no file changes.
        """
        if self.fenced or not self.started or self._record is None:
            return MirrorResult()
        try:
            self.reconcile_activation()
            self._record.heartbeat_at = wire.utcnow_iso()
            written = self._put_control(
                self._record_key, self._record_stored, self._record.to_body(), PUBLISHER_HANDLER
            )
            if written is None:
                self._check_fence()
                return MirrorResult(reads=1)
        except Exception as exc:
            log.exception("publisher heartbeat failed")
            return MirrorResult(failures=(exc,))
        self._record_stored = written
        return MirrorResult(writes=1)

    # --- bodies that no manifest lists --------------------------------------

    def collect_garbage(self) -> MirrorResult:
        """Delete the bodies whose grace period is over."""
        if self.fenced or not self._garbage:
            return MirrorResult()
        now = self._monotonic()
        if any(due <= now for due in self._garbage.values()):
            # A delete is not conditional, and this publisher's file lists are
            # its own view. A newer publisher may list one of these bodies
            # again, so make sure there is none before anything is deleted.
            try:
                if self._check_fence():
                    return MirrorResult(reads=1)
            except Exception as exc:
                log.exception("cannot read the publisher record; deleting nothing this cycle")
                return MirrorResult(failures=(exc,))
        listed = self.listed_keys()
        writes = 0
        failures: list[BaseException] = []
        for key, due in list(self._garbage.items()):
            if key in listed:
                del self._garbage[key]
                continue
            if due > now:
                continue
            try:
                self._store.delete(key)
            except Exception as exc:
                log.exception("delete of unlisted body %s failed; will retry", key)
                failures.append(exc)
                continue
            del self._garbage[key]
            writes += 1
            log.info("deleted body %s: no manifest lists it", key)
        return MirrorResult(writes=writes, failures=tuple(failures))

    def sweep_unlisted(self) -> int:
        """Queue for deletion every body of this owner that no manifest lists.

        Run once after the first complete scan, when every local file is in a
        manifest. What is left are bodies of files whose delete was committed to
        a manifest by an earlier run that stopped before deleting them. A file
        that merely went missing locally is still listed, so it is kept.
        """
        listed = self.listed_keys()
        found = 0
        for entry in self._entries:
            if entry.is_directory:
                stored = [
                    key
                    for key in self._store.list_keys(entry.redis_key_prefix)
                    if not key[len(entry.redis_key_prefix) :].endswith(wire.META_SUFFIX)
                ]
            else:
                present = self._store.get_meta(entry.redis_key) is not None
                stored = [entry.redis_key] if present else []
            for key in stored:
                if key not in listed and key not in self._garbage:
                    self._garbage[key] = self._monotonic() + self._delete_grace_s
                    found += 1
        if found:
            log.warning("found %d stored bodies that no manifest lists; deleting them", found)
        return found

    # --- internals ----------------------------------------------------------

    def _manifest(self, state: _ExportState, epoch: int, revision: int) -> Manifest:
        handlers = {member.handler.value for member in state.export.members}
        previous = state.previous_handlers
        if state.retired and not state.files:
            previous = ()
            handlers.clear()
        return Manifest(
            handlers=None if previous is None else tuple(sorted(handlers.union(previous))),
            deployment_id=self.identity.deployment_id,
            owner=self.identity.owner,
            export=state.export.name,
            epoch=epoch,
            revision=revision,
            key_prefix=state.export.key_prefix,
            state_mirror_version=self._written_by,
            updated_at=wire.utcnow_iso(),
            files=dict(sorted(state.files.items())),
            deleted=tuple(sorted(state.deleted)),
            withheld=state.withheld,
            legacy_migrated=state.legacy_migrated,
            legacy_keys=None if state.migrated_keys is None else tuple(sorted(state.migrated_keys)),
            restored_keys=None if state.restored is None else tuple(sorted(state.restored)),
            complete=state.complete,
        )

    def _put_control(
        self,
        key: str,
        expected: Optional[tuple[bytes, wire.Meta]],
        body: bytes,
        handler: str,
        event: Optional[tuple[str, bytes]] = None,
    ) -> Optional[tuple[bytes, wire.Meta]]:
        """Conditionally write a control object; return it, or ``None`` if refused."""
        meta = wire.build_meta(
            body, handler, self._ufm_version, self._written_by, identity=self.identity
        )
        # Fixed here so the object can be given back as ``expected`` byte for byte.
        meta.written_at = wire.utcnow_iso()
        if not self._store.put_if_unchanged(key, expected, body, meta, event=event):
            return None
        return body, meta

    def _report_revision(self, state: _ExportState) -> None:
        if self._on_revision is not None and not state.retired:
            self._on_revision(state.export.name, state.revision)
