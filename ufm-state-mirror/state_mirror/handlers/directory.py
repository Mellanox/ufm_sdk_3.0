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

"""Directory handler: mirror every child file under a watched directory, one
Redis key per file derived from a key prefix + relative path (HLD 5.3.2).

Used for config trees (e.g. plugin conf directories) where the set of files is
not known in advance. Restore enumerates the Redis keys under the prefix and
recreates the tree; per-child deletes are propagated individually.
"""

from __future__ import annotations

import logging
import os
import stat
from collections import OrderedDict
from contextlib import suppress
from typing import Optional

from state_mirror import keys, restore_owner, wire
from state_mirror.handlers.base import BaseHandler, MirrorResult

log = logging.getLogger(__name__)

DEFAULT_RESTORED_FILE_MODE = 0o644
DEFAULT_RESTORED_DIR_MODE = 0o755


class DirectoryHandler(BaseHandler):
    # Restore of old keys only: the children stored under the new keys of the
    # same member. They are restored after these and take their place.
    superseded: Optional[list[str]] = None

    def _key_for_rel(self, relpath: str) -> str:
        return self.entry.redis_key_prefix + relpath

    def _iter_local_files(self):
        root = self.entry.path
        try:
            root_stat = os.stat(root)
        except FileNotFoundError:
            return
        if not stat.S_ISDIR(root_stat.st_mode):
            raise NotADirectoryError(f"classified directory path is not a directory: {root}")
        if self.entry.recursive:
            for dirpath, _dirs, files in os.walk(root, onerror=self._raise_walk_error):
                for name in sorted(files):
                    full = os.path.join(dirpath, name)
                    if os.path.islink(full):
                        continue
                    yield os.path.relpath(full, root), full
        else:
            with os.scandir(root) as it:
                for de in sorted(it, key=lambda e: e.name):
                    if de.is_file(follow_symlinks=False):
                        yield de.name, de.path

    @staticmethod
    def _raise_walk_error(exc: OSError) -> None:
        """Make an unreadable recursive subtree fail reconciliation."""
        raise exc

    def _iter_redis_relpaths(self):
        prefix = self.entry.redis_key_prefix
        foreign = 0
        for key in self.store.list_keys(prefix):
            if self.reads_old_keys and keys.scope_of(key) is not None:
                # An old prefix can be the beginning of an owner's prefix
                # ("...:owner:plugin:nd" of "...:owner:plugin:ndt:"). What lies
                # there belongs to that owner and is not old state.
                foreign += 1
                continue
            relpath = key[len(prefix) :]
            # Tested on the path below the prefix, not on the whole key: a
            # prefix ends with ':', so the body of a file named ``meta`` right
            # under it has a key that ends with ':meta' too.
            if relpath.endswith(wire.META_SUFFIX):
                continue
            yield relpath
        if foreign:
            log.warning(
                "old key prefix %s (legacyKey) also matches %d key(s) that an owner "
                "published; they are not restored",
                prefix,
                foreign,
            )

    def restore(self) -> bool:
        """Restore children only after every backend path passes containment.

        Validation is deliberately a separate first pass. If one malicious or
        corrupt key escapes the configured root, no earlier safe child should
        already have been written before the entry fails closed.
        """
        self.check_inside_export_root()
        count = 0
        children = self._not_superseded(self.stored_children())
        for relpath in children:
            self._validate_relpath(relpath)
        self._require_listed_children(children)
        allowed = restore_owner.allowed_owners()
        # A directory restore creates is kept writable by its owner while its
        # children are restored; its recorded mode is applied after them,
        # deepest first, so a read-only directory (0500) can still be filled.
        self._final_dir_modes: list[tuple[str, int]] = []
        created = not os.path.lexists(self.entry.path)
        # Always validate the recorded fields. The allow-list governs only
        # assignments, and an existing mount keeps its owner and mode.
        root_recorded = self._member_root_recorded(children, allowed if created else None)
        # With no saved children, let prepare_watch_dirs create a missing
        # plugin directory with the volume's owner and permissions.
        if created:
            parent = os.path.dirname(self.entry.path)
            if self.identity and self.identity.owner.startswith("plugin:"):
                if not children:
                    return False
                restore_owner.ensure_directory(parent)
            else:
                os.makedirs(parent, exist_ok=True)
            os.mkdir(self.entry.path, DEFAULT_RESTORED_DIR_MODE)
        elif not os.path.isdir(self.entry.path):
            raise NotADirectoryError(self.entry.path)
        try:
            if created:
                self._apply_new_dir(self.entry.path, ".", root_recorded)
            for relpath in children:
                if self._restore_child_secure(relpath):
                    count += 1
        finally:
            self._apply_final_dir_modes()
        log.info("restore: %s restored %d child file(s)", self.entry.path, count)
        return count > 0

    def _member_root_recorded(self, children: list[str], allowed) -> restore_owner.Recorded:
        """What the metadata of the children records for the member directory."""
        for relpath in children:
            result = self.store.get_meta(self._key_for_rel(relpath))
            if result is not None and "." in (result.dirs or {}):
                return restore_owner.for_dir(result, ".", self.entry.path, allowed)
        return restore_owner.NOTHING

    def _apply_new_dir(self, where: str, rel: str, recorded: restore_owner.Recorded) -> None:
        """Give a directory restore created its owner, and a mode it can be filled with."""
        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(where, flags)
        try:
            self._apply_new_dir_fd(fd, where, rel, recorded)
        finally:
            os.close(fd)

    def _apply_new_dir_fd(
        self, fd: int, where: str, rel: str, recorded: restore_owner.Recorded
    ) -> None:
        if recorded.mode is not None and recorded.mode & 0o700 != 0o700:
            self._final_dir_modes.append((rel, recorded.mode))
            recorded = restore_owner.Recorded(recorded.mode | 0o700, recorded.uid, recorded.gid)
        restore_owner.apply(fd, recorded, where, default_mode=DEFAULT_RESTORED_DIR_MODE)

    def _apply_final_dir_modes(self) -> None:
        """Apply the recorded modes that were held back while children were restored."""
        pending = sorted(
            self._final_dir_modes,
            key=lambda item: -1 if item[0] == "." else item[0].count(os.sep),
            reverse=True,
        )
        self._final_dir_modes = []
        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        for rel, mode in pending:
            parts = [] if rel == "." else rel.split(os.sep)
            fd = -1
            try:
                fd = os.open(self.entry.path, flags)
                for part in parts:
                    next_fd = os.open(part, flags, dir_fd=fd)
                    os.close(fd)
                    fd = next_fd
                os.fchmod(fd, mode)
            except OSError as exc:
                log.warning(
                    "restore: mode %o of %s could not be applied: %s",
                    mode,
                    os.path.join(self.entry.path, rel),
                    exc,
                )
            finally:
                if fd >= 0:
                    os.close(fd)

    def stored_children(self) -> list[str]:
        """The children restore takes from the backend, as paths below the entry."""
        return [
            rel
            for rel in self._iter_redis_relpaths()
            if self.is_listed(rel, self._key_for_rel(rel))
        ]

    def _not_superseded(self, children: list[str]) -> list[str]:
        """``children`` without those a newer child takes the place of.

        Dropped are the same path, a path below a newer file, and a file where
        a newer path needs a directory (see ``superseded``).
        """
        if not self.superseded:
            return children
        newer = set(self.superseded)
        newer_dirs = {
            os.sep.join(parts[:n])
            for parts in (path.split(os.sep) for path in newer)
            for n in range(1, len(parts))
        }

        def stays(relpath: str) -> bool:
            parts = relpath.split(os.sep)
            own = (os.sep.join(parts[:n]) for n in range(1, len(parts) + 1))
            return relpath not in newer_dirs and not any(path in newer for path in own)

        return [relpath for relpath in children if stays(relpath)]

    def _require_listed_children(self, stored: list[str]) -> None:
        """Fail closed when the manifest lists a child that has no stored body."""
        if self.manifest is None:
            return
        # By key and not by path: a member that moved and kept its key is
        # still listed under its old path, and its bodies are still required.
        prefix = self.entry.redis_key_prefix
        have = set(stored)
        for path in self.manifest.files:
            key = self.manifest.key_of(path)
            if key.startswith(prefix) and key[len(prefix) :] not in have:
                self.require_unlisted(key, key[len(prefix) :])

    @staticmethod
    def _validate_relpath(relpath: str) -> list[str]:
        parts = relpath.split(os.sep)
        if not relpath or os.path.isabs(relpath) or any(part in ("", ".", "..") for part in parts):
            raise wire.WireError(f"directory child has out-of-root path {relpath!r}")
        return parts

    def _open_parent(
        self, relpath: str, *, create: bool, meta: Optional[wire.Meta] = None, allowed=None
    ) -> tuple[int, str]:
        """Open a child's parent via no-follow directory descriptors.

        With ``meta`` (restore), a directory that is created gets the mode and
        owner the metadata records for it, after the checks of ``restore_owner``.
        """
        parts = self._validate_relpath(relpath)
        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        parent_fd = os.open(self.entry.path, flags)
        try:
            for i, part in enumerate(parts[:-1]):
                created = False
                recorded = restore_owner.NOTHING
                if create:
                    rel = os.sep.join(parts[: i + 1])
                    if meta is not None:
                        # Checked before the directory is created, so a refused value
                        # leaves nothing behind.
                        recorded = restore_owner.for_dir(
                            meta, rel, os.path.join(self.entry.path, relpath), allowed
                        )
                    try:
                        os.mkdir(part, DEFAULT_RESTORED_DIR_MODE, dir_fd=parent_fd)
                        created = True
                    except FileExistsError:
                        created = False
                next_fd = os.open(part, flags, dir_fd=parent_fd)
                try:
                    if created:
                        self._apply_new_dir_fd(
                            next_fd,
                            os.path.join(self.entry.path, *parts[: i + 1]),
                            os.sep.join(parts[: i + 1]),
                            recorded,
                        )
                except Exception:
                    os.close(next_fd)
                    raise
                os.close(parent_fd)
                parent_fd = next_fd
            return parent_fd, parts[-1]
        except Exception:
            os.close(parent_fd)
            raise

    def _restore_child_secure(self, relpath: str) -> bool:
        result = self.store.get(self._key_for_rel(relpath))
        if result is None:
            return False
        body, meta = result
        self._verify_owner(meta, self._key_for_rel(relpath))
        self.compare_with_manifest(self._key_for_rel(relpath), body, relpath)
        where = os.path.join(self.entry.path, relpath)
        allowed = restore_owner.allowed_owners()
        recorded = restore_owner.for_file(meta, where, allowed)
        parent_fd, name = self._open_parent(relpath, create=True, meta=meta, allowed=allowed)
        tmp = name + ".statemirror.tmp"
        prev = None
        try:
            try:
                prev = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
                if not stat.S_ISREG(prev.st_mode):
                    raise OSError(f"refusing to replace non-regular file: {relpath}")
            except FileNotFoundError:
                pass
            flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
            # New children must stay readable regardless of the restore process umask.
            fd = os.open(tmp, flags, 0o666, dir_fd=parent_fd)
            try:
                if prev is None:
                    restore_owner.apply(
                        fd, recorded, where, default_mode=DEFAULT_RESTORED_FILE_MODE
                    )
                with os.fdopen(fd, "wb") as fh:
                    fd = -1
                    fh.write(body)
                    fh.flush()
                    os.fsync(fh.fileno())
            finally:
                if fd >= 0:
                    os.close(fd)
            os.replace(tmp, name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
            if prev is not None:
                dest_fd = os.open(
                    name, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0), dir_fd=parent_fd
                )
                try:
                    try:
                        os.fchmod(dest_fd, stat.S_IMODE(prev.st_mode))
                    except OSError as exc:
                        log.debug("fchmod of restored child %s failed: %s", relpath, exc)
                    if hasattr(os, "geteuid") and os.geteuid() == 0:
                        try:
                            os.fchown(dest_fd, prev.st_uid, prev.st_gid)
                        except OSError as exc:
                            log.warning("fchown of restored child %s failed: %s", relpath, exc)
                finally:
                    os.close(dest_fd)
            return True
        except Exception:
            with suppress(FileNotFoundError):
                os.unlink(tmp, dir_fd=parent_fd)
            raise
        finally:
            os.close(parent_fd)

    def mirror(self) -> MirrorResult:
        if self.verify_stored:
            self.invalidate_children()
        writes = 0
        reads = 0
        failures: list[BaseException] = []
        try:
            self.check_inside_export_root()
            for relpath, full in self._iter_local_files():
                if relpath.endswith(wire.META_SUFFIX):
                    # Its key would be the metadata key of the file without
                    # the suffix, and restore could not tell the two apart.
                    log.error(
                        "mirror: %s is not mirrored: a file name cannot end with %r",
                        full,
                        wire.META_SUFFIX,
                    )
                    continue
                try:
                    body, status = self._read_file_nofollow(relpath)
                    key = self._key_for_rel(relpath)
                    sent = self._ship(key, body, full, child=relpath, status=status)
                    if sent:
                        log.info("mirror: shipped %s -> %s", full, key)
                        writes += 1
                    elif sent is False:
                        reads += 1
                    if hasattr(self, "_mirror_failures"):
                        self._mirror_failures.pop(full, None)
                except Exception as exc:
                    self._report_mirror_failure(full, exc)
                    failures.append(exc)
            if hasattr(self, "_mirror_failures"):
                self._mirror_failures.pop(self.entry.path, None)
        except Exception as exc:
            self._report_mirror_failure(self.entry.path, exc)
            failures.append(exc)
        return MirrorResult(writes=writes, reads=reads, failures=tuple(failures))

    def _report_mirror_failure(self, path: str, exc: Exception) -> None:
        # Keep diagnostics bounded while still returning every failure for metrics.
        if not hasattr(self, "_mirror_failures"):
            self._mirror_failures = OrderedDict()
        signature = (type(exc), getattr(exc, "errno", None), str(exc))
        previous = self._mirror_failures.pop(path, None)
        self._mirror_failures[path] = signature
        if len(self._mirror_failures) > 1024:
            self._mirror_failures.popitem(last=False)
        if previous != signature:
            log.error(
                "mirror: cannot publish %s in export %s: %s; the export stays incomplete "
                "and required imports wait until it can be published",
                path,
                self.entry.export or self.entry.path,
                exc,
            )

    def _read_file_nofollow(self, relpath: str) -> tuple[bytes, os.stat_result]:
        """Read one regular child without following any path component.

        Returns the body and the ``fstat`` of the descriptor it was read from.
        """
        parent_fd, name = self._open_parent(relpath, create=False)
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = -1
        try:
            fd = os.open(name, flags, dir_fd=parent_fd)
            status = os.fstat(fd)
            if not stat.S_ISREG(status.st_mode):
                raise OSError(f"refusing to mirror non-regular file: {relpath}")
            with os.fdopen(fd, "rb") as fh:
                fd = -1
                return fh.read(), status
        finally:
            if fd >= 0:
                os.close(fd)
            os.close(parent_fd)

    def on_delete_child(self, relpath: str) -> None:
        log.info("on_delete_child: dropping %s", relpath)
        self.store.delete(self._key_for_rel(relpath))

    def on_delete(self) -> None:
        for relpath in list(self._iter_redis_relpaths()):
            self.on_delete_child(relpath)

    def key_for_fs_path(self, fs_path: str) -> str:
        """Per-child store key for a deleted file under the watched directory."""
        return self._key_for_rel(os.path.relpath(fs_path, self.entry.path))

    def drift_keys(self) -> list[str]:
        """Per-child orphans: backend children with no local file (HLD 5.3.7)."""
        return self.drift_scan()[0]

    def drift_scan(self) -> tuple[list[str], int]:
        """Return per-child drift after one backend-prefix enumeration."""
        local = {relpath for relpath, _full in self._iter_local_files()}
        drift = [
            self._key_for_rel(relpath)
            for relpath in self._iter_redis_relpaths()
            if relpath not in local
        ]
        return drift, 1

    def bootstrap(self) -> None:
        # Directories have no single-file baseline; first-install is whatever
        # the image ships, mirrored on the first full scan.
        pass
