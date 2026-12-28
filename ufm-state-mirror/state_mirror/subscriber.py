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

"""Subscriber side of state sharing: copy one export of another owner into a view.

One import is one pass over the owner's export manifest::

    1. read the manifest and verify it;
    2. fetch every file whose content differs from the local copy, verify it
       against the manifest and write it into a staging directory;
    3. rename the staged files into the view;
    4. remove the files of the view that the manifest does not list.

Steps 3 and 4 run only when step 2 succeeded for every file. A file that is
missing in the backend, or whose body does not match the manifest, therefore
changes nothing in the view: the import fails as a whole and the caller tries
again.

What the view guarantees:

* every selected file is verified before anything in the view changes;
* each file is replaced by one rename, so a reader sees the old content or the
  new content of a file, never a part of it;
* a file the manifest no longer lists is removed after the new and changed
  files are in place. The exception is a path that changes between file and
  directory: what was there is removed just before its replacement is renamed
  into place;
* the files are renamed one after the other, so for a moment the view holds
  files of two manifest revisions;
* a local file system failure during steps 3 and 4 can leave the view partly
  updated. Nothing is rolled back; the next pass that succeeds makes the view
  equal to the manifest.

A manifest that is marked incomplete lists what the owner could publish; a file
it leaves out may still exist at the owner (unreadable, too large for the
backend, or not written yet). Its files are added and updated as usual and
step 4 is skipped: nothing is removed on the word of an incomplete manifest.
The result says that the pass was incomplete.

A manifest with revision 0 is the one a publisher writes when it starts, before
it has published anything. It lists no files because the owner has not scanned
them yet, not because the export is empty, so it is treated like a missing
manifest: the pass fails with ``not_published`` and the view is left as it is.
The publisher writes revision 1 after its first scan without a failure, also
for an export that has no files.

The staging directory is ``<view root>/.state-mirror/staging/<import>``. It is
on the same file system as the view, so the rename is atomic, and it is outside
the import destination, so an application that mounts the destination never
sees a partly written file. The destination must therefore be a directory
below its view root, not the view root itself.

Nothing below the view root is reached through a symbolic link: every
directory is opened by descriptor without following links.

This module holds the single pass. The loop that repeats it, with its
checkpoint, is :mod:`state_mirror.subscriber_loop`.
"""

from __future__ import annotations

import errno
import fnmatch
import hashlib
import logging
import os
import stat
from contextlib import AbstractContextManager, ExitStack, suppress
from dataclasses import dataclass, field
from typing import Callable, Iterator, Optional

from state_mirror import keys, wire
from state_mirror.classifier import VIEW_PRIVATE_DIR, Classifier, Import, view_layout_problem
from state_mirror.publisher import Manifest, ManifestFile, read_manifest
from state_mirror.store import Store

log = logging.getLogger(__name__)

# Directory, directly below a view root, that holds what the sidecar keeps for
# itself. It is not readable by other users.
PRIVATE_DIR = VIEW_PRIVATE_DIR
STAGING_DIR = "staging"
PRIVATE_DIR_MODE = 0o700
VIEW_DIR_MODE = 0o755

# Why an import failed. One value per failure, for the log and the metrics.
REASON_CONFIG = "config"  # the import cannot run as configured
REASON_NOT_PUBLISHED = "not_published"  # the owner has not published this export yet
REASON_MANIFEST = "manifest"  # the manifest is corrupt or is not the expected one
REASON_PATH = "path"  # the manifest names a path outside the destination
REASON_BODY_MISSING = "body_missing"  # a listed file has no body in the backend
REASON_BODY_MISMATCH = "body_mismatch"  # a body is not the file the manifest lists
# A valid body of this owner that is newer than the manifest that was read: the
# owner writes bodies first and the manifest after them. One pass cannot tell a
# publication that is under way from one that stopped there; the caller does,
# by whether the next passes fail in the same way.
REASON_PUBLISH_IN_FLIGHT = "publish_in_flight"
REASON_BACKEND = "backend"  # the backend could not be read
# An incomplete manifest lists a path where the view has something of the other
# kind (a file for a directory or the reverse), which would have to be removed.
REASON_INCOMPLETE = "incomplete"
REASON_INTERNAL = "internal"  # unexpected error during a pass
REASON_LOCAL = "local"  # a local file operation failed

_DIR_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
# A pipe or a device that someone put in the view must not block the pass.
_NONBLOCK = getattr(os, "O_NONBLOCK", 0)
_READ_CHUNK = 1024 * 1024


class ImportRetired(Exception):
    """The import was removed or changed while its pass waited for the backend.

    Raised before the pass changed anything: the view is as it was.
    """


@dataclass
class _Changes:
    """Content changes committed in this pass, including any before an error."""

    before_change: Optional[Callable[[], None]] = None
    created: list[str] = field(default_factory=list)
    updated: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)

    def begin(self) -> None:
        """Call once before the first attempted view unlink or rename, under the guard."""
        if self.before_change is not None:
            callback, self.before_change = self.before_change, None
            callback()


class ImportFailed(Exception):
    """One import could not be applied.

    A local failure during placement or deletion can leave the view partly
    updated. ``changes`` records the successful renames and unlinks, including
    removals made to clear a path or prune unlisted files. The next successful
    pass on a complete manifest reconciles the view.
    """

    def __init__(self, name: str, reason: str, message: str, changes: Optional[_Changes] = None):
        super().__init__(f"import {name}: {message}")
        self.name = name
        self.reason = reason
        self.changes = changes if changes is not None else _Changes()


@dataclass(frozen=True)
class ImportResult:
    """What one pass did. Paths are relative to the import destination."""

    name: str
    epoch: int
    revision: int
    created: tuple[str, ...] = ()
    updated: tuple[str, ...] = ()
    removed: tuple[str, ...] = ()
    unchanged: int = 0
    # False when the manifest was incomplete: nothing was removed, and a file
    # that is missing from the view may still exist at the owner.
    complete: bool = True

    @property
    def changed(self) -> bool:
        return bool(self.created or self.updated or self.removed)


def staging_path(view_root: str, name: str) -> str:
    """Local directory in which the import ``name`` stages its files."""
    return os.path.join(view_root, PRIVATE_DIR, STAGING_DIR, name)


def import_once(
    store: Store,
    classifier: Classifier,
    imported: Import,
    *,
    manifest: Optional[Manifest] = None,
    quiet: bool = False,
    guard: Optional[Callable[[], AbstractContextManager]] = None,
    before_change: Optional[Callable[[], None]] = None,
) -> ImportResult:
    """Run one pass of ``imported`` and return what changed in its view.

    ``guard`` is entered once every body is fetched and checked, just before the
    view is changed, and left when the pass ends. It may raise
    :class:`ImportRetired` to stop the pass before it changes anything.

    ``before_change`` runs once just before the first content mutation in the
    view. Staging, chmod and directory creation do not trigger it. On failure,
    ``ImportFailed.changes`` lists only the mutations that succeeded.

    ``manifest`` is the manifest to apply, as :func:`read_import_manifest`
    returned it; without it the pass reads the manifest itself. With ``quiet``
    a failure is logged at DEBUG only: a caller that repeats the pass reports a
    failure once, not on every repetition.

    Raises :class:`ImportFailed` when the pass could not be applied.
    """
    one_pass = _Pass(
        store, classifier, imported, quiet=quiet, guard=guard, before_change=before_change
    )
    try:
        return one_pass.run(manifest)
    except (ImportFailed, ImportRetired):
        raise
    except Exception as exc:
        # Cleanup can fail after a rename. Once begin() has fired the loop
        # must still receive the recorder to finish the provisional state.
        if before_change is None or one_pass._changes.before_change is not None:
            raise
        reason = REASON_LOCAL if isinstance(exc, OSError) else REASON_INTERNAL
        raise one_pass._fail(reason, f"cannot finish the pass: {exc}") from exc


def read_import_manifest(
    store: Store, classifier: Classifier, imported: Import, *, quiet: bool = False
) -> Manifest:
    """Read and verify the manifest ``imported`` copies from; change nothing.

    Raises :class:`ImportFailed` as :func:`import_once` does, for an import that
    cannot run as configured, a manifest that is missing, not published yet or
    corrupt, and a backend that cannot be read.
    """
    one_pass = _Pass(store, classifier, imported, quiet=quiet)
    one_pass._layout()
    return one_pass._read_manifest()


def import_layout(classifier: Classifier, imported: Import) -> tuple[str, list[str]]:
    """The view root of ``imported`` and the parts of its destination below it.

    Raises :class:`ImportFailed` with ``REASON_CONFIG`` on a wrong layout.
    """
    return _Pass(None, classifier, imported, quiet=True)._layout()


def open_private_dir(view_root: str, name: str) -> int:
    """Open ``<view root>/.state-mirror/<name>``, making it; the caller closes it.

    The directory is for the sidecar only (mode 0700) and is never reached
    through a symbolic link.
    """
    root_fd = os.open(view_root, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        return _open_dir(root_fd, [PRIVATE_DIR, name], create=True, mode=PRIVATE_DIR_MODE)
    finally:
        os.close(root_fd)


def _split(path: str) -> list[str]:
    return path.split("/")


def _is_safe(path: str) -> bool:
    """Whether ``path`` is a plain relative path that stays below its root."""
    if not isinstance(path, str) or not path or "\x00" in path or path.startswith("/"):
        return False
    return all(part not in ("", ".", "..") for part in _split(path))


def _selected(path: str, patterns: tuple[str, ...]) -> bool:
    """Whether ``include`` selects ``path``. No patterns selects every file.

    A pattern selects the path it equals, the paths it matches as a shell
    pattern (``*`` also matches ``/``), and everything below it when it names a
    directory.
    """
    if not patterns:
        return True
    for pattern in patterns:
        if fnmatch.fnmatchcase(path, pattern) or path.startswith(pattern.rstrip("/") + "/"):
            return True
    return False


class _Pass:
    def __init__(
        self,
        store: Optional[Store],
        classifier: Classifier,
        imported: Import,
        quiet: bool = False,
        guard: Optional[Callable[[], AbstractContextManager]] = None,
        before_change: Optional[Callable[[], None]] = None,
    ):
        self.store = store
        self.quiet = quiet
        self._guard = guard
        self._changes = _Changes(before_change)
        self._changing = ExitStack()  # holds the guard from the first change on
        self.imported = imported
        self.name = imported.name
        self.deployment_id = classifier.deployment_id
        self.view_roots = classifier.view_roots
        self.source = wire.Identity(classifier.deployment_id or "", imported.owner.label)
        self._staged: dict[str, str] = {}  # path -> file name in the staging directory

    def _fail(self, reason: str, message: str, level: int = logging.ERROR) -> ImportFailed:
        if self.quiet:
            level = logging.DEBUG
        log.log(level, "import %s failed [%s]: %s", self.name, reason, message)
        return ImportFailed(self.name, reason, message, self._changes)

    # --- the pass --------------------------------------------------------

    def run(self, manifest: Optional[Manifest] = None) -> ImportResult:
        view_root, parts = self._layout()
        if manifest is None:
            manifest = self._read_manifest()
        else:
            self._check_handlers(manifest)
        files = self._select(manifest)
        try:
            root_fd = os.open(view_root, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        except OSError as exc:
            raise self._fail(REASON_LOCAL, f"cannot open view root {view_root}: {exc}") from exc
        dest_fd = staging_fd = -1
        try:
            try:
                # A link or a file where the destination must be is not replaced
                # here: nothing has been checked yet, and a pass that fails must
                # leave the view as it is. The operator removes it.
                dest_fd = _open_dir(root_fd, parts, create=True, replace=False)
                staging_fd = self._open_staging(root_fd)
            except OSError as exc:
                hint = ""
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    hint = (
                        f"; the destination {'/'.join(parts)} (or a directory above it) is a "
                        "link or a file, not a directory, and is not replaced: remove it"
                    )
                raise self._fail(REASON_LOCAL, f"cannot prepare the view: {exc}{hint}") from exc
            try:
                return self._apply(manifest, files, dest_fd, staging_fd)
            finally:
                with suppress(OSError):
                    _empty_dir(staging_fd)
        finally:
            self._changing.close()
            for fd in (staging_fd, dest_fd, root_fd):
                if fd >= 0:
                    os.close(fd)

    def _refuse_replacement(self, files: dict[str, ManifestFile], dest_fd: int) -> None:
        """Fail when placing ``files`` would remove something that is in the view.

        Putting a file where the view has a directory removes the directory and
        all below it; putting a file below a path where the view has a file
        removes that file. An incomplete manifest removes nothing, so it does
        not do this either: the pass fails and the view waits for a complete
        manifest.
        """
        for path in sorted(files):
            try:
                found = _in_the_way(dest_fd, path)
            except OSError as exc:
                raise self._fail(REASON_LOCAL, f"cannot read local {path}: {exc}") from exc
            if found is not None:
                kind, where = found
                raise self._fail(
                    REASON_INCOMPLETE,
                    f"the manifest is incomplete and lists {path}, but the view has a {kind} "
                    f"at {where}; an incomplete manifest removes nothing, so the view waits "
                    f"for a complete one",
                    level=logging.WARNING,
                )

    def _apply(
        self, manifest: Manifest, files: dict[str, ManifestFile], dest_fd: int, staging_fd: int
    ) -> ImportResult:
        to_create: list[str] = []
        to_update: list[str] = []
        unchanged = 0
        remode: list[str] = []
        if not manifest.complete:
            self._refuse_replacement(files, dest_fd)
        # Fetch and verify everything first. Nothing in the view changes here.
        for path, entry in sorted(files.items()):
            try:
                local = _local_state(dest_fd, path)
            except OSError as exc:
                raise self._fail(REASON_LOCAL, f"cannot read local {path}: {exc}") from exc
            if local is not None and local[0] == (entry.hash, entry.size):
                unchanged += 1
                if local[1] != self._mode(entry):
                    remode.append(path)
                continue
            body = self._fetch(manifest, path, entry)
            try:
                self._stage(staging_fd, path, body, self._mode(entry))
            except OSError as exc:
                raise self._fail(REASON_LOCAL, f"cannot stage {path}: {exc}") from exc
            (to_create if local is None else to_update).append(path)

        # Every file is verified. Put the new and changed files in place, then
        # remove what the manifest no longer lists.
        if self._guard is not None:
            self._changing.enter_context(self._guard())
        try:
            for paths, creating in ((to_create, True), (to_update, False)):
                for path in paths:
                    _place(staging_fd, self._staged[path], dest_fd, path, self._changes, creating)
            for path in remode:
                _chmod(dest_fd, path, self._mode(files[path]))
            # An incomplete manifest leaves out files the owner could not
            # publish; they may well exist. Nothing is removed on its word.
            if manifest.complete:
                _remove_unlisted(dest_fd, set(files), self._changes)
        except OSError as exc:
            raise self._fail(REASON_LOCAL, f"cannot update the view: {exc}") from exc

        result = ImportResult(
            name=self.name,
            epoch=manifest.epoch,
            revision=manifest.revision,
            created=tuple(self._changes.created),
            updated=tuple(self._changes.updated),
            removed=tuple(self._changes.removed),
            unchanged=unchanged,
            complete=manifest.complete,
        )
        if result.changed or remode:
            log.info(
                "import %s: applied %s/%s revision %d (epoch %d): "
                "%d created, %d updated, %d removed, %d unchanged%s",
                self.name,
                self.source.owner,
                self.imported.export,
                manifest.revision,
                manifest.epoch,
                len(result.created),
                len(result.updated),
                len(result.removed),
                unchanged,
                "" if manifest.complete else "; the manifest is incomplete, nothing was removed",
            )
        return result

    # --- configuration ---------------------------------------------------

    def _layout(self) -> tuple[str, list[str]]:
        """The view root of this import and the destination's parts below it."""
        if not self.deployment_id:
            raise self._fail(REASON_CONFIG, "the classifier has no deploymentId")
        destination = os.path.normpath(self.imported.destination)
        roots = [os.path.normpath(root) for root in self.view_roots]
        # The classifier is validated with the same rule when it is loaded. It
        # is checked again here because nothing may be written on a wrong layout.
        problem = view_layout_problem(destination, roots)
        if problem:
            raise self._fail(REASON_CONFIG, problem)
        for root in roots:
            if destination.startswith(root.rstrip(os.sep) + os.sep):
                return root, os.path.relpath(destination, root).split(os.sep)
        raise self._fail(REASON_CONFIG, f"destination {destination} is not inside a view root")

    def _open_staging(self, root_fd: int) -> int:
        fd = _open_dir(
            root_fd, [PRIVATE_DIR, STAGING_DIR, self.name], create=True, mode=PRIVATE_DIR_MODE
        )
        try:
            _empty_dir(fd)  # what an interrupted pass left behind
        except OSError:
            os.close(fd)
            raise
        return fd

    def _mode(self, entry: ManifestFile) -> int:
        """Permission bits of an imported file: never setuid, setgid or sticky.

        The sidecar can run as root, and on the ConfigMap backend any StateMirror
        account in the namespace can rewrite another owner's manifest.
        """
        mode = self.imported.file_mode
        return (entry.mode if mode is None else mode) & 0o777

    # --- backend ---------------------------------------------------------

    def _read_manifest(self) -> Manifest:
        export = self.imported.export
        try:
            manifest = read_manifest(self.store, self.source, export)
        except wire.WireError as exc:
            reason = REASON_BACKEND if exc.reason else REASON_MANIFEST
            raise self._fail(reason, f"cannot read the manifest: {exc}") from exc
        except Exception as exc:
            raise self._fail(REASON_BACKEND, f"cannot read the manifest: {exc}") from exc
        if manifest is None:
            raise self._fail(
                REASON_NOT_PUBLISHED, f"{self.source.owner} has not published export {export!r}"
            )
        if manifest.revision < 1:
            # Written when the publisher started; the owner has not scanned its
            # files yet. Its empty file list must not empty the view.
            raise self._fail(
                REASON_NOT_PUBLISHED,
                f"{self.source.owner} has started but has not completed the first "
                f"publication of export {export!r} (manifest revision {manifest.revision})",
            )
        if manifest.withheld:
            # The list is kept for the owner's restore only; a reader sees nothing.
            raise self._fail(
                REASON_NOT_PUBLISHED,
                f"{self.source.owner} withholds export {export!r}: "
                "its ownership claim is rejected",
            )
        # Also covers the loop's unchanged-revision and checkpoint shortcuts.
        self._check_handlers(manifest)
        return manifest

    def _check_handlers(self, manifest: Manifest) -> None:
        if manifest.handlers is None or (not manifest.handlers and manifest.files):
            raise self._fail(
                REASON_CONFIG, "missing export handlers; republish with an updated owner"
            )
        if "sqlite" in manifest.handlers:
            raise self._fail(REASON_CONFIG, "an export containing SQLite cannot be imported")
        if set(manifest.handlers) - {"blob", "atomic_blob", "directory"}:
            raise self._fail(REASON_CONFIG, "unknown export handler")

    def _select(self, manifest: Manifest) -> dict[str, ManifestFile]:
        """The files of the manifest this import copies, after checking every path."""
        for path, entry in manifest.files.items():
            if not _is_safe(path):
                raise self._fail(REASON_PATH, f"the manifest lists an unsafe path {path!r}")
            if entry.key is not None:
                scope = keys.scope_of(entry.key)
                if (
                    scope is None
                    or scope.kind is not None
                    or (
                        scope.deployment_id,
                        scope.owner,
                    )
                    != (self.source.deployment_id, self.source.owner)
                ):
                    raise self._fail(
                        REASON_MANIFEST,
                        f"the manifest stores {path!r} under the key {entry.key!r}, "
                        f"which does not belong to {self.source.owner}",
                    )
        files = {
            path: entry
            for path, entry in manifest.files.items()
            if _selected(path, self.imported.include)
        }
        for path in files:
            parts = _split(path)
            for depth in range(1, len(parts)):
                parent = "/".join(parts[:depth])
                if parent in files:
                    raise self._fail(
                        REASON_PATH,
                        f"the manifest lists {parent!r} both as a file and as a directory",
                    )
        return files

    def _fetch(self, manifest: Manifest, path: str, entry: ManifestFile) -> bytes:
        key = manifest.key_of(path)
        try:
            stored = self.store.get(key)
        except wire.WireError as exc:
            reason = REASON_BACKEND if exc.reason else REASON_BODY_MISMATCH
            raise self._fail(reason, f"cannot read {path}: {exc}") from exc
        except Exception as exc:
            raise self._fail(REASON_BACKEND, f"cannot read {path}: {exc}") from exc
        if stored is None:
            raise self._fail(
                REASON_BODY_MISSING, f"{path} is listed in the manifest but {key} is not stored"
            )
        body, meta = stored
        if meta.handler == "sqlite":
            raise self._fail(REASON_CONFIG, "a SQLite body cannot be imported")
        problem = self._not_this_file(meta, key, path, body)
        if problem:
            raise self._fail(REASON_BODY_MISMATCH, f"{path} ({key}): {problem}")
        if (wire.content_hash(body), len(body)) == (entry.hash, entry.size):
            # The revision in the metadata is not compared: a file that was
            # written again with the same content carries a later one.
            return body
        found = (
            f"{path} ({key}): the body has hash {meta.content_hash} and size {len(body)}, "
            f"the manifest lists hash {entry.hash} and size {entry.size}"
        )
        if self._newer(meta, manifest):
            raise self._fail(
                REASON_PUBLISH_IN_FLIGHT,
                f"{found}; the body was written for revision {meta.revision} (epoch "
                f"{meta.epoch}), after the manifest that was read (revision "
                f"{manifest.revision}, epoch {manifest.epoch})",
                level=logging.INFO,
            )
        raise self._fail(REASON_BODY_MISMATCH, found)

    def _not_this_file(self, meta: wire.Meta, key: str, path: str, body: bytes) -> Optional[str]:
        """Why a stored body is not ``path`` of this export at all; ``None`` if it is.

        Whether its content is the content the manifest lists is a separate
        question, answered by the caller.
        """
        if meta.schema_version != wire.SHARING_SCHEMA_VERSION:
            return f"metadata has schema_version {meta.schema_version}, expected 2"
        try:
            wire.verify_identity(meta, key, self.source)
        except wire.WireError as exc:
            return str(exc)
        if meta.export != self.imported.export:
            return f"body belongs to export {meta.export!r}, expected {self.imported.export!r}"
        if meta.path != path:
            return f"body is the file {meta.path!r}"
        if (wire.content_hash(body), len(body)) != (meta.content_hash, meta.size_bytes):
            return (
                f"the body has hash {wire.content_hash(body)} and size {len(body)}, its own "
                f"metadata says hash {meta.content_hash} and size {meta.size_bytes}"
            )
        return None

    @staticmethod
    def _newer(meta: wire.Meta, manifest: Manifest) -> bool:
        """Whether a body was written for a later manifest than the one that was read.

        A later revision of the same epoch, or any revision of a later epoch (a
        publisher that started since). A body of an earlier epoch is never
        newer: it comes from a publisher that has been replaced.
        """
        if not isinstance(meta.epoch, int) or not isinstance(meta.revision, int):
            return False
        return (meta.epoch, meta.revision) > (manifest.epoch, manifest.revision)

    # --- staging ---------------------------------------------------------

    def _stage(self, staging_fd: int, path: str, body: bytes, mode: int) -> None:
        name = f"{len(self._staged):08d}"
        fd = os.open(
            name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW, 0o600, dir_fd=staging_fd
        )
        try:
            with os.fdopen(fd, "wb") as handle:
                fd = -1
                handle.write(body)
                handle.flush()
                os.fchmod(handle.fileno(), mode)
                os.fsync(handle.fileno())
        finally:
            if fd >= 0:
                os.close(fd)
        self._staged[path] = name


# --- local files, always by directory descriptor and never through a link ----


def _unlink(dir_fd: int, name: str, path: str, changes: Optional[_Changes]) -> None:
    """Private staging and metadata cleanup never count as view changes."""
    if changes is not None:
        changes.begin()
    os.unlink(name, dir_fd=dir_fd)
    if changes is not None:
        changes.removed.append(path)


def _open_dir(
    parent_fd: int,
    parts: list[str],
    *,
    create: bool,
    mode: int = VIEW_DIR_MODE,
    replace: bool = True,
    changes: Optional[_Changes] = None,
) -> int:
    """Open the directory ``parts`` below ``parent_fd``; the caller closes it.

    With ``create``, a missing directory is made, and anything else in the way
    (a file or a link where the manifest now has a directory) is removed, unless
    ``replace`` is false: then it is an error and nothing in the way is touched.
    Record any file removed from the view by its path below ``parent_fd``.
    """
    fd = os.dup(parent_fd)
    try:
        for depth, part in enumerate(parts):
            try:
                next_fd = os.open(part, _DIR_FLAGS, dir_fd=fd)
            except OSError as exc:
                if not create or exc.errno not in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
                    raise
                if exc.errno != errno.ENOENT:
                    if not replace:
                        raise
                    _unlink(fd, part, "/".join(parts[: depth + 1]), changes)
                with suppress(FileExistsError):
                    os.mkdir(part, mode, dir_fd=fd)
                next_fd = os.open(part, _DIR_FLAGS, dir_fd=fd)
                os.fchmod(next_fd, mode)  # whatever the umask is
            os.close(fd)
            fd = next_fd
        return fd
    except Exception:
        os.close(fd)
        raise


# The local state of a file that exists and cannot be read: matches no manifest entry.
_UNREADABLE = (("", -1), 0)


def _local_state(dest_fd: int, path: str) -> Optional[tuple[tuple[str, int], int]]:
    """``((hash, size), mode)`` of a regular file of the view; ``None`` if it has none."""
    parts = _split(path)
    try:
        parent_fd = _open_dir(dest_fd, parts[:-1], create=False)
    except OSError as exc:
        if exc.errno in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
            return None
        raise
    try:
        try:
            fd = os.open(parts[-1], os.O_RDONLY | _NOFOLLOW | _NONBLOCK, dir_fd=parent_fd)
        except OSError as exc:
            if exc.errno in (errno.ENOENT, errno.ELOOP, errno.EMLINK):
                return None
            if exc.errno == errno.EACCES:
                # The sidecar cannot read what it wrote (an import fileMode
                # without the owner's read bit). Its content cannot be checked,
                # so the file is replaced, as often as the pass runs.
                return _UNREADABLE
            raise
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            os.close(fd)
            return None
        with os.fdopen(fd, "rb") as handle:
            digest = hashlib.sha256()
            size = 0
            for chunk in iter(lambda: handle.read(_READ_CHUNK), b""):
                digest.update(chunk)
                size += len(chunk)
            return ("sha256:" + digest.hexdigest(), size), stat.S_IMODE(info.st_mode)
    finally:
        os.close(parent_fd)


def _in_the_way(dest_fd: int, path: str) -> Optional[tuple[str, str]]:
    """What must be removed from the view before ``path`` can be a file there.

    ``("file", where)`` when a directory of the path is something else than a
    directory, ``("directory", where)`` when the path itself is a directory;
    ``None`` when nothing is in the way.
    """
    parts = _split(path)
    for depth in range(1, len(parts) + 1):
        where = "/".join(parts[:depth])
        try:
            # Every directory above ``where`` was found to be a real one.
            info = os.stat(where, dir_fd=dest_fd, follow_symlinks=False)
        except FileNotFoundError:
            return None
        is_dir = stat.S_ISDIR(info.st_mode)
        if depth < len(parts) and not is_dir:
            return "file", where
        if depth == len(parts) and is_dir:
            return "directory", where
    return None


def _place(
    staging_fd: int, staged: str, dest_fd: int, path: str, changes: _Changes, creating: bool
) -> None:
    """Record each removal on the way to the rename, even if the rename fails."""
    parts = _split(path)
    parent_fd = _open_dir(dest_fd, parts[:-1], create=True, changes=changes)
    try:
        name = parts[-1]
        with suppress(FileNotFoundError):
            info = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
            if stat.S_ISDIR(info.st_mode):
                # The owner replaced a directory by a file. Nothing below it is
                # listed any more: a manifest cannot list a path as both.
                _remove_tree(parent_fd, name, changes, path + "/")
        changes.begin()
        os.replace(staged, name, src_dir_fd=staging_fd, dst_dir_fd=parent_fd)
        (changes.created if creating else changes.updated).append(path)
    finally:
        os.close(parent_fd)


def _chmod(dest_fd: int, path: str, mode: int) -> None:
    parts = _split(path)
    parent_fd = _open_dir(dest_fd, parts[:-1], create=False)
    try:
        fd = os.open(parts[-1], os.O_RDONLY | _NOFOLLOW, dir_fd=parent_fd)
        try:
            os.fchmod(fd, mode)
        finally:
            os.close(fd)
    finally:
        os.close(parent_fd)


def _entries(dir_fd: int) -> Iterator[tuple[str, bool]]:
    """``(name, is_directory)`` of everything in a directory, links not followed."""
    for name in sorted(os.listdir(dir_fd)):
        try:
            info = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        except FileNotFoundError:
            continue
        yield name, stat.S_ISDIR(info.st_mode)


def _remove_tree(parent_fd: int, name: str, changes: Optional[_Changes], prefix: str) -> None:
    """Remove the directory and record any view files removed below it."""
    fd = os.open(name, _DIR_FLAGS, dir_fd=parent_fd)
    try:
        _empty_dir(fd, changes, prefix)
    finally:
        os.close(fd)
    os.rmdir(name, dir_fd=parent_fd)


def _empty_dir(dir_fd: int, changes: Optional[_Changes] = None, prefix: str = "") -> None:
    for name, is_dir in _entries(dir_fd):
        if is_dir:
            _remove_tree(dir_fd, name, changes, prefix + name + "/")
        else:
            _unlink(dir_fd, name, prefix + name, changes)


def _remove_unlisted(dest_fd: int, listed: set[str], changes: _Changes, prefix: str = "") -> None:
    """Remove every file of the view that is not in ``listed``.

    A directory that has nothing in it afterwards is removed as well: a
    manifest lists files only, so a directory without a listed file below it is
    not part of the export. The destination itself stays.
    """
    for name, is_dir in _entries(dest_fd):
        path = prefix + name
        if is_dir:
            fd = os.open(name, _DIR_FLAGS, dir_fd=dest_fd)
            try:
                _remove_unlisted(fd, listed, changes, path + "/")
            finally:
                os.close(fd)
            try:
                os.rmdir(name, dir_fd=dest_fd)
            except OSError as exc:
                if exc.errno not in (errno.ENOTEMPTY, errno.EEXIST):
                    raise
        elif path not in listed:
            _unlink(dest_fd, name, path, changes)
