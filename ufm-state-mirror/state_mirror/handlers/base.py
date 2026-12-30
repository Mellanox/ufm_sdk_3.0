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

"""Base handler: shared restore/mirror/delete logic over a pluggable store.

A handler is the per-path policy object (HLD 5.3.2): it knows how to read a
classified file, push it to the store (only when changed), restore it on
startup, seed a first-install baseline, and propagate deletes. Subclasses
specialize the read/snapshot behavior (atomic blob, directory fan-out, sqlite
online backup). *Where* the bytes are persisted is the store's concern, not the
handler's (see :mod:`state_mirror.store`).
"""

from __future__ import annotations

import logging
import os
import secrets
import sqlite3
import stat
from dataclasses import dataclass
from enum import Enum
from typing import Any, Optional, Protocol

from state_mirror import restore_owner, wire
from state_mirror.classifier import Baseline, Entry
from state_mirror.redis_errors import LOCAL_IO_REASON
from state_mirror.store import ConfigMapStore, Store

log = logging.getLogger(__name__)


def path_exists(path: str) -> bool:
    """Check presence without hiding local inspection failures.

    ``os.path.exists`` converts every ``OSError`` to ``False``. That is too
    permissive for reconciliation: only true absence is a local no-op;
    permission and I/O failures must propagate and keep startup fail-closed.
    """
    try:
        os.stat(path)
        return True
    except (FileNotFoundError, NotADirectoryError):
        # Not a directory: a directory of the path is a file now, so nothing
        # can be at the path. That is absence as well, not a failure.
        return False


class MirrorOutcome(str, Enum):
    """Highest-precedence successful activity from one mirror pass."""

    WROTE = "wrote"
    READ_OK = "read_ok"
    LOCAL_NOOP = "local_noop"


@dataclass(frozen=True)
class MirrorResult:
    """Backend activity and failures produced by one handler pass.

    Counts make directory aggregation unambiguous: writes dominate successful
    reads, which dominate a purely local no-op. Failures are deliberately kept
    separate so a partially successful directory pass can advance the last
    write timestamp while still failing the reconcile. Only failures caused by
    backend activity affect backend reachability; local filesystem and SQLite
    failures remain fail-closed for startup without misreporting the backend.
    """

    writes: int = 0
    reads: int = 0
    failures: tuple[BaseException, ...] = ()

    @property
    def outcome(self) -> MirrorOutcome:
        if self.writes:
            return MirrorOutcome.WROTE
        if self.reads:
            return MirrorOutcome.READ_OK
        return MirrorOutcome.LOCAL_NOOP

    @property
    def backend_ops(self) -> int:
        return self.writes + self.reads

    @property
    def succeeded(self) -> bool:
        return not self.failures

    @staticmethod
    def failure_affects_backend(exc: BaseException) -> bool:
        """Return whether ``exc`` invalidates backend health."""
        return not isinstance(exc, (OSError, sqlite3.Error)) and getattr(
            exc, "reason", None
        ) not in (LOCAL_IO_REASON, "toolarge")

    @property
    def backend_failures(self) -> tuple[BaseException, ...]:
        """Failures that mean the storage operation did not complete.

        Local filesystem and SQLite errors prevent a complete reconcile, but
        they say nothing about Redis or the Kubernetes API. Unknown failures
        remain backend-affecting conservatively so an unclassified store error
        cannot be reported as healthy.
        """
        return tuple(exc for exc in self.failures if self.failure_affects_backend(exc))

    def plus(self, other: "MirrorResult") -> "MirrorResult":
        """Combine sibling operations while retaining every failure."""
        return MirrorResult(
            writes=self.writes + other.writes,
            reads=self.reads + other.reads,
            failures=self.failures + other.failures,
        )


@dataclass(frozen=True)
class PublishedFile:
    """One file of an export as it is in the backend after a mirror pass."""

    export: str
    path: str  # relative to the export root
    key: str  # backend key of the body
    content_hash: str
    size: int
    mode: int
    uid: Optional[int] = None
    gid: Optional[int] = None
    # Directories above the file, below the member root: (path, mode, uid, gid).
    dirs: tuple[tuple[str, int, int, int], ...] = ()

    def dirs_map(self) -> Optional[dict[str, dict[str, int]]]:
        if not self.dirs:
            return None
        return {path: {"mode": mode, "uid": uid, "gid": gid} for path, mode, uid, gid in self.dirs}


class Publication(Protocol):
    """What a handler needs from the publisher of a version 2 classifier.

    The publisher owns the epoch and the export manifests; a handler asks it
    for the numbers to stamp on a body and tells it which files are published.
    """

    identity: wire.Identity

    def stamp(self, export: str) -> tuple[int, int]:
        """Return the publisher epoch and the revision of the next manifest."""

    def published(self, file: PublishedFile) -> None:
        """Record that ``file`` is in the backend with this content."""


class BaseHandler:
    def __init__(
        self,
        entry: Entry,
        store: Store,
        ufm_version: str,
        written_by: str,
        *,
        publication: Optional[Publication] = None,
        identity: Optional[wire.Identity] = None,
    ):
        self.entry = entry
        self.store = store
        self.ufm_version = ufm_version
        self.written_by = written_by
        # Set for an export member of a version 2 classifier. ``publication`` is
        # given to the runtime sidecar only: the restore init container reads
        # with ``identity`` and never publishes.
        self.publication = publication
        self.identity = publication.identity if publication is not None else identity
        # Restore only: the export manifest (``publisher.Manifest``), when the
        # owner has written one. A body it does not list belongs to a deleted
        # file whose body was not removed yet, and must not come back; a body
        # it lists must be there.
        self.manifest: Optional[Any] = None
        self._manifest_keys: Optional[tuple] = None
        # Set by a full scan: also compare with what the backend holds, where a
        # handler would otherwise skip the entry as unchanged.
        self.verify_stored = False
        # Directory event passes compare local descriptors with the last
        # successful ConfigMap publication. Never cache bodies or write tokens.
        self._verified_children: dict[str, PublishedFile] = {}
        # The entry whose export root is checked. It is this entry, except for the
        # handler that reads the old key of a member: that one has no export, and
        # takes the boundary of the member it stands in for.
        self.boundary: Entry = entry
        # Restore only: this handler reads the key an ``entries`` classifier
        # used. Nothing an owner published is ever taken from there.
        self.reads_old_keys = False
        # Where the export root led when this handler first used it (see
        # ``check_inside_export_root``).
        self._trusted_root: Optional[str] = None

    def check_inside_export_root(self) -> None:
        """Refuse an export member whose path leads out of its export root.

        The classifier checks the path as it is written. A symlink at the path
        or at one of its parents, made after the classifier was loaded, would
        make a mirror pass publish a file from outside the export and make a
        restore write outside it. The path is resolved here, each time the
        file is about to be opened. A symlink that stays inside the root is
        allowed. The members of an ``entries`` classifier have no root and are
        not checked.

        The root itself is held to where it led at the first check. Resolving
        it anew each time would follow a root that was replaced by a symlink
        to another directory, and every path below it would then pass.
        """
        entry = self.boundary
        if entry.export is None or entry.export_path is None:
            return
        if entry.export_path == os.curdir:
            configured = entry.path
        else:
            suffix = os.sep + entry.export_path
            if not entry.path.endswith(suffix):
                return
            # A file right under "/" leaves an empty string, and realpath("") is
            # the working directory, not the root.
            configured = entry.path[: -len(suffix)] or os.sep
        root = os.path.realpath(configured)
        if self._trusted_root is None:
            self._trusted_root = root
        elif root != self._trusted_root:
            raise OSError(
                f"the root {configured} of export {entry.export} resolves to {root} now; "
                f"it was {self._trusted_root} when this sidecar started"
            )
        resolved = os.path.realpath(entry.path)
        if os.path.commonpath([root, resolved]) != root:
            raise OSError(
                f"{entry.path} resolves to {resolved}, outside the root {root} "
                f"of export {entry.export}"
            )

    def restore(self) -> bool:
        """Materialize this entry's file(s) from the store.

        Returns True if a stored object was restored, False if the store has no
        object yet (first install -> caller should bootstrap).
        """
        self.check_inside_export_root()
        if not self.is_listed():
            log.info("restore: %s is not in its export manifest, skipping", self.entry.path)
            return False
        result = self.store.get(self.entry.redis_key)
        if result is None:
            self.require_unlisted(self.entry.redis_key)
            log.debug("restore: no stored object for %s", self.entry.path)
            return False
        body, meta = result
        self._verify_owner(meta, self.entry.redis_key)
        self.compare_with_manifest(self.entry.redis_key, body)
        self._write_file(self.entry.path, body, meta)
        log.info(
            "restore: wrote %s (%d bytes) from %s", self.entry.path, len(body), self.entry.redis_key
        )
        return True

    def bootstrap(self) -> None:
        """First-install: seed the file from its baseline and push to Redis."""
        self.check_inside_export_root()
        if self.entry.baseline is Baseline.SKIP:
            log.debug("bootstrap: %s baseline=skip, nothing to seed", self.entry.path)
            return
        if self.entry.baseline is Baseline.EMPTY:
            body = b""
        elif self.entry.baseline is Baseline.IMAGE:
            try:
                with open(self.entry.baseline_path, "rb") as f:
                    body = f.read()
            except OSError as exc:
                log.error("bootstrap: cannot read baseline %s: %s", self.entry.baseline_path, exc)
                raise
        else:
            raise ValueError(f"unknown baseline {self.entry.baseline}")
        self._write_file(self.entry.path, body)
        if self.entry.export is None:
            self._push(self.entry.redis_key, body)
        # An export member is published by the runtime sidecar's first scan: the
        # init container holds no publisher epoch and must not write.
        log.info(
            "bootstrap: seeded %s (%d bytes, baseline=%s)",
            self.entry.path,
            len(body),
            self.entry.baseline.value,
        )

    def mirror(self) -> MirrorResult:
        """Push the current file to the store if it differs.

        Idempotent: compares the stored content hash before writing so an
        unchanged file is a cheap backend read; a missing local file is a true
        local no-op and does not imply anything about backend reachability.
        """
        self.check_inside_export_root()
        if not path_exists(self.entry.path):
            log.debug("mirror: %s does not exist yet, skipping", self.entry.path)
            return MirrorResult()
        body, status = self._read_file_and_status(self.entry.path)
        sent = self._ship(self.entry.redis_key, body, self.entry.path, status=status)
        if sent:
            log.info(
                "mirror: shipped %s (%d bytes) -> %s",
                self.entry.path,
                len(body),
                self.entry.redis_key,
            )
        return MirrorResult(writes=1) if sent else MirrorResult(reads=1)

    def on_delete(self) -> None:
        """Propagate a local delete to the store (HLD 5.3.9).

        Deletes are NOT durable across restarts for entries with
        ``baseline=image`` or ``baseline=empty``: dropping the key means the next
        startup finds no stored object, :meth:`restore` returns ``False``, and
        ``bootstrap`` re-seeds the file from its baseline -- so a deliberately
        deleted file reappears. This is consistent with the "backend wins on
        ambiguity" policy; making deletes survive a restore would require writing
        a tombstone key (future work).
        """
        log.info("on_delete: dropping %s from store", self.entry.redis_key)
        self.store.delete(self.entry.redis_key)

    def key_for_fs_path(self, fs_path: str) -> str:
        """Store key for a deleted local path. Single-file handlers ignore the
        path and use their one key; the directory handler derives a per-child key.
        """
        return self.entry.redis_key

    def drift_keys(self) -> list[str]:
        """Keys present in the backend but whose local file is gone (HLD 5.3.7).

        Reports drift without deleting -- the caller surfaces it via
        ``state_mirror_unexpected_delete_total`` and the backend object wins on
        ambiguity (the next restore re-materializes the file). An empty list means
        no drift.
        """
        return self.drift_scan()[0]

    def drift_scan(self) -> tuple[list[str], int]:
        """Return drift keys and the number of backend reads performed."""
        if path_exists(self.entry.path):
            return [], 0
        if self.store.get_meta(self.entry.redis_key) is None:
            return [], 1
        return [self.entry.redis_key], 1

    def _ship(
        self,
        key: str,
        body: bytes,
        fs_path: str,
        child: Optional[str] = None,
        status: Optional[os.stat_result] = None,
    ) -> Optional[bool]:
        """Write ``body`` if it changed and report the file to the publisher.

        ``child`` is the path below a directory entry. ``status`` is the
        ``fstat`` of the descriptor ``body`` was read from, so the mode and
        owner describe the same file as the body even when the path is
        removed or replaced after the read. Returns True for a write,
        False for a backend comparison and None for a local match.
        Report every file so the publisher can reconcile member changes.
        """
        if self.publication is None:
            return self._push_if_changed(key, body)
        if status is None:
            # No descriptor to ask (a SQLite snapshot is taken by path). A
            # single file is read through a symlink, so its mode and owner are
            # taken through the symlink too: the link's own say nothing about
            # the file.
            status = os.stat(fs_path)
        mode = stat.S_IMODE(status.st_mode)
        if mode & ~restore_owner.MAX_MODE:
            log.warning("publishing %s without special permission bits (mode %#o)", fs_path, mode)
            mode &= restore_owner.MAX_MODE
        file = PublishedFile(
            export=self.entry.export,
            path=self.export_path_of(child),
            key=key,
            content_hash=wire.content_hash(body),
            size=len(body),
            mode=mode,
            uid=status.st_uid,
            gid=status.st_gid,
            dirs=self._dirs_above(child),
        )
        remember = child is not None and isinstance(self.store, ConfigMapStore)
        if remember:
            # Forget the old result before a write that might fail after
            # reaching the server. Retrying must resolve an ambiguous result.
            previous = self._verified_children.pop(key, None)
            if not self.verify_stored and previous == file:
                self.publication.published(file)
                self._verified_children[key] = file
                return None
        sent = self._push_if_changed(key, body, file)
        self.publication.published(file)
        if remember and len(self._verified_children) < 1024:
            self._verified_children[key] = file
        return sent

    def invalidate_children(self) -> None:
        """A directory delete can remove a subtree from the manifest."""
        self._verified_children.clear()

    def _dirs_above(self, child: Optional[str]) -> tuple[tuple[str, int, int, int], ...]:
        """Mode and owner of the directories between the member root and ``child``."""
        if not child:
            return ()
        parts = os.path.dirname(child).split(os.sep)
        # "." is the member directory itself: restore creates it too.
        rels = ["."] + [os.sep.join(parts[:i]) for i in range(1, len(parts) + 1) if parts[i - 1]]
        found = []
        for rel in rels:
            # An error fails the publication of the child, so the modes and
            # owners already stored are not replaced by none.
            info = os.lstat(os.path.join(self.entry.path, rel))
            # Only the permission bits: a volume with fsGroup has setgid
            # directories, and restore refuses any bit above 0o777.
            found.append((rel, stat.S_IMODE(info.st_mode) & 0o777, info.st_uid, info.st_gid))
        return tuple(found)

    def export_path_of(self, child: Optional[str] = None) -> str:
        """Path relative to the export root, as the manifest names the file."""
        if child is None:
            return self.entry.export_path
        return os.path.normpath(os.path.join(self.entry.export_path, child))

    def is_listed(self, child: Optional[str] = None, key: Optional[str] = None) -> bool:
        """Whether restore may materialize this file (see ``manifest``).

        The manifest lists it by its path or by its backend ``key`` (the key of
        the entry when not given). The key counts because a classifier can
        move a member to another path and keep its ``key``: the manifest then
        still names the old path, and the body under that key is the state of
        the file at its new path.
        """
        if self.manifest is None or self.export_path_of(child) in self.manifest.files:
            return True
        return (self.entry.redis_key if key is None else key) in self._listed_keys()

    def _listed_keys(self) -> frozenset:
        """Backend keys of the bodies that ``manifest`` lists."""
        manifest = self.manifest
        if self._manifest_keys is None or self._manifest_keys[0] is not manifest:
            listed = frozenset(manifest.key_of(path) for path in manifest.files)
            self._manifest_keys = (manifest, listed)
        return self._manifest_keys[1]

    def deleted_by_owner(self) -> bool:
        """Whether the manifest records that the owner deleted this file.

        Restore then leaves it absent instead of seeding it from its baseline.
        Only a single-file member is ever recorded.
        """
        return self.manifest is not None and self.entry.export_path in self.manifest.deleted

    def require_unlisted(self, key: str, child: Optional[str] = None) -> None:
        """Fail closed when the manifest lists a file whose body ``key`` is gone.

        The owner committed that file, so its absence is lost state, not a
        first install: seeding a baseline over it, or skipping it, would start
        the consumer on less than what was published. A file the manifest
        records under another key (the classifier changed since) is not judged;
        one it records under this key at another path (the member moved) is.
        """
        if self.manifest is None:
            return
        path = self.export_path_of(child)
        if key in self._listed_keys():
            raise wire.WireError(
                f"{key}: export manifest revision {self.manifest.revision} lists {path!r} "
                "but its body is not in the backend"
            )

    def compare_with_manifest(self, key: str, body: bytes, child: Optional[str] = None) -> None:
        """Report a body that is not the one its manifest entry describes.

        Not a failure: the owner writes a body before the manifest that lists
        it, so after a crash between the two the body is the newer state, and
        refusing it would keep the pod from ever starting again. The same
        difference is left by a publisher that wrote while it was being
        replaced; the two cannot be told apart here, so it is logged.
        """
        if self.manifest is None:
            return
        path = self.export_path_of(child)
        listed = self.manifest.files.get(path)
        if listed is None or self.manifest.key_of(path) != key:
            return
        found = (wire.content_hash(body), len(body))
        if found != (listed.hash, listed.size):
            log.warning(
                "restore: body %s (%s, %d bytes) is not what export manifest revision %d lists "
                "for %r (%s, %d bytes); restoring the body, the owner publishes it again on "
                "its first scan",
                key,
                found[0],
                found[1],
                self.manifest.revision,
                path,
                listed.hash,
                listed.size,
            )

    def _verify_owner(self, meta: wire.Meta, key: str) -> None:
        """Fail closed on an object of another deployment or owner."""
        if self.reads_old_keys and meta.identity is not None:
            # An ``entries`` classifier never wrote an owner. This body was
            # published by an owner, under a key that only looks like an old one.
            raise wire.WireError(
                f"{key}: named as an old key (legacyKey), but its body was published by "
                f"{meta.identity.owner} of deployment {meta.identity.deployment_id}"
            )
        if self.identity is not None:
            wire.verify_identity(meta, key, self.identity)

    def _push_if_changed(self, key: str, body: bytes, file: Optional[PublishedFile] = None) -> bool:
        digest = file.content_hash if file else wire.content_hash(body)
        for _ in range(3):
            if isinstance(self.store, ConfigMapStore):
                meta, version = self.store.metadata_for_write(key)
            else:
                meta = self.store.get_meta(key)
            if (
                meta is not None
                and meta.content_hash == digest
                and (file is None or self._describes(meta, file))
            ):
                return False
            if not isinstance(self.store, ConfigMapStore):
                self._push(key, body, file)
                return True
            # Recheck the current contents after a concurrent create or replace.
            desired = self._metadata(body, file)
            if self.store.put_at_version(key, body, desired, version):
                return True
        raise wire.WireError(f"{key}: concurrent ConfigMap updates", reason="conflict")

    def _describes(self, meta: wire.Meta, file: PublishedFile) -> bool:
        """Whether stored metadata names ``file`` as the publisher will list it.

        The manifest gets the file's current path and mode. A body whose bytes
        are unchanged but whose metadata still has the old ones (after a chmod
        or a chown, or after a member was renamed and kept its key) is written
        again, so the two never disagree.
        """
        if meta.handler != self.entry.handler.value:
            return False
        return (meta.identity, meta.export, meta.path, meta.mode, meta.uid, meta.gid) == (
            self.identity,
            file.export,
            file.path,
            file.mode,
            file.uid,
            file.gid,
        ) and (meta.dirs or None) == file.dirs_map()

    def _push(self, key: str, body: bytes, file: Optional[PublishedFile] = None) -> None:
        self.store.put(key, body, self._metadata(body, file))

    def _metadata(self, body: bytes, file: Optional[PublishedFile]) -> wire.Meta:
        if file is None:
            meta = wire.build_meta(
                body,
                handler=self.entry.handler.value,
                ufm_version=self.ufm_version,
                written_by=self.written_by,
            )
        else:
            epoch, revision = self.publication.stamp(file.export)
            meta = wire.build_meta(
                body,
                handler=self.entry.handler.value,
                ufm_version=self.ufm_version,
                written_by=self.written_by,
                identity=self.identity,
                export=file.export,
                path=file.path,
                mode=file.mode,
                uid=file.uid,
                gid=file.gid,
                dirs=file.dirs_map(),
                epoch=epoch,
                revision=revision,
            )
        return meta

    @staticmethod
    def _read_file_and_status(path: str) -> tuple[bytes, os.stat_result]:
        """Content and ``fstat`` of ``path``, from one open descriptor.

        Both describe the same file even when ``path`` is a symlink, or is
        replaced or removed while it is read.
        """
        try:
            with open(path, "rb") as f:
                status = os.fstat(f.fileno())
                return f.read(), status
        except OSError as exc:
            log.debug("read of %s failed: %s", path, exc)
            raise

    @staticmethod
    def _write_file(path: str, body: bytes, meta: Optional[wire.Meta] = None) -> None:
        """Write atomically (tmp + os.replace) so readers never see a torn file.

        The tmp+rename creates a *new* inode owned by the writer. During the
        root-run restore init this would strip the destination's original owner
        (e.g. ``conf/*`` and ``sqlite/*`` are ufmapp 731:731), leaving UFM unable
        to write its own state after a restart. So if the destination already
        exists we capture its uid/gid/mode first and re-apply them after the
        rename (HLD: restore must be transparent to the consumer).

        A file that does not exist yet gets the mode and owner recorded in
        ``meta``, after the checks of :mod:`state_mirror.restore_owner`.
        """
        directory = os.path.dirname(path)
        if directory:
            if meta and meta.identity and meta.identity.owner.startswith("plugin:"):
                restore_owner.ensure_directory(directory)
            else:
                os.makedirs(directory, exist_ok=True)
        prev = BaseHandler._stat_or_none(path)
        recorded = restore_owner.NOTHING
        if meta is not None:
            # Checked whether or not it is applied, so a tampered value is not silent.
            recorded = restore_owner.for_file(meta, path, restore_owner.allowed_owners())
        # A fresh name that nobody can have prepared, opened with O_EXCL: that never
        # follows a symlink and never reuses a file, so a planted
        # ``<path>.statemirror.tmp`` cannot make the write land outside the export.
        # The name does not contain the file's name, so a file whose name is
        # close to the filesystem's limit can still be written.
        tmp = os.path.join(directory, f".{secrets.token_hex(8)}.statemirror.tmp")
        # The body is private until its mode and owner are set, and they are set
        # on the temporary file, before the rename: an interrupted write never
        # leaves a private body readable under ``path``. Without anything to
        # apply, the file gets the default mode of the process, as before.
        private = prev is not None or recorded is not restore_owner.NOTHING
        try:
            fd = os.open(
                tmp,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                0o600 if private else 0o666,
            )
            with os.fdopen(fd, "wb") as f:
                f.write(body)
                f.flush()
                os.fsync(f.fileno())
                if prev is not None:
                    # One that exists keeps the mode and owner on disk.
                    BaseHandler._reapply_identity(f.fileno(), path, prev)
                elif private:
                    restore_owner.apply(f.fileno(), recorded, path, default_mode=0o644)
            os.replace(tmp, path)
        except OSError as exc:
            log.error("atomic write of %s failed: %s", path, exc)
            if os.path.lexists(tmp):
                os.remove(tmp)
            raise

    @staticmethod
    def _stat_or_none(path: str) -> Optional[os.stat_result]:
        try:
            return os.stat(path)
        except FileNotFoundError:
            return None
        except OSError as exc:
            log.debug("stat of %s before restore failed: %s", path, exc)
            return None

    @staticmethod
    def _reapply_identity(fd: int, path: str, prev: os.stat_result) -> None:
        """Restore the pre-existing owner/group/mode onto the freshly written file.

        Best-effort and guarded: ``chown`` needs root, so when not effectively
        root (unit tests, or the non-root sidecar) it is skipped and logged at
        debug rather than raising -- the restore init runs as root, which is where
        it matters. ``chmod`` is attempted regardless (the writer owns the new
        inode) and failures are non-fatal.
        """
        mode = stat.S_IMODE(prev.st_mode)
        try:
            os.fchmod(fd, mode)
        except OSError as exc:
            log.debug("chmod of %s to %o failed: %s", path, mode, exc)
        euid = os.geteuid() if hasattr(os, "geteuid") else -1
        if euid != 0:
            log.debug(
                "not root (euid=%s); leaving %s owned by writer (was %d:%d)",
                euid,
                path,
                prev.st_uid,
                prev.st_gid,
            )
            return
        try:
            os.fchown(fd, prev.st_uid, prev.st_gid)
        except OSError as exc:
            log.warning("chown of %s to %d:%d failed: %s", path, prev.st_uid, prev.st_gid, exc)

    @staticmethod
    def _restore_one(store: Store, key: str, dest_path: str) -> Optional[wire.Meta]:
        result = store.get(key)
        if result is None:
            return None
        body, meta = result
        BaseHandler._write_file(dest_path, body, meta)
        return meta
