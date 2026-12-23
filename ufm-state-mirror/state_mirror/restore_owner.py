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

"""The mode and owner a restored file or directory gets, and the checks on them.

A version 2 export records ``mode``, ``uid`` and ``gid`` of every file, and of
the directories above it, in the metadata. Restore applies them to a file or
directory that does not exist yet. One that exists keeps what is on disk.

Restore runs as root, and on the ConfigMap backend any StateMirror account in
the namespace can rewrite another owner's metadata. So a stored value is
checked before it is applied, and a value that fails is refused, never applied:

* the mode has no setuid, setgid or sticky bit and no bit above ``0o777``
  (the setgid bit of a directory is dropped, not refused: a volume with
  ``fsGroup`` sets it on every directory);
* ``uid`` and ``gid`` are whole numbers in the range of a Linux id;
* when ``STATE_MIRROR_RESTORE_OWNERS`` is set, the pair is in that list.

This does not make owners isolated: an account that can rewrite the metadata can
also rewrite the body.
"""

from __future__ import annotations

import logging
import os
import re
import stat
from dataclasses import dataclass
from typing import Optional

from state_mirror import wire

log = logging.getLogger(__name__)

RESTORE_OWNERS_ENV = "STATE_MIRROR_RESTORE_OWNERS"

# 2**32 - 1 means "no change" to chown, so it is not a valid owner.
MAX_ID = 2**32 - 2
MAX_MODE = 0o777
_ID = re.compile(r"[0-9]+")
_MAX_ID_DIGITS = len(str(MAX_ID))


class RestoreRefused(Exception):
    """A recorded mode or owner failed a check; restore of the entry fails."""


@dataclass(frozen=True)
class Recorded:
    """What to apply to a new file or directory. ``None`` fields are not recorded."""

    mode: Optional[int] = None
    uid: Optional[int] = None
    gid: Optional[int] = None


NOTHING = Recorded()


def allowed_owners() -> Optional[frozenset[tuple[int, int]]]:
    """The ``uid:gid`` pairs restore may assign, or ``None`` when no list is given."""
    raw = os.environ.get(RESTORE_OWNERS_ENV, "").strip()
    if not raw:
        return None
    pairs = set()
    for item in raw.split(","):
        item = item.strip()
        uid, sep, gid = item.partition(":")
        # ASCII digits only: str.isdigit() also accepts "\u00b2", which int() cannot parse.
        if not sep or not _ID.fullmatch(uid) or not _ID.fullmatch(gid):
            raise RestoreRefused(f"{RESTORE_OWNERS_ENV} has an invalid item {item!r}")
        # Compare the length first: int() refuses a string of over 4300 digits.
        if any(len(value.lstrip("0")) > _MAX_ID_DIGITS for value in (uid, gid)):
            raise RestoreRefused(f"{RESTORE_OWNERS_ENV} has an out-of-range item {item!r}")
        pair = (int(uid), int(gid))
        if pair[0] > MAX_ID or pair[1] > MAX_ID:
            raise RestoreRefused(f"{RESTORE_OWNERS_ENV} has an out-of-range item {item!r}")
        pairs.add(pair)
    return frozenset(pairs)


def check(
    where: str,
    mode: Optional[int],
    uid: Optional[int],
    gid: Optional[int],
    allowed: Optional[frozenset[tuple[int, int]]],
) -> Recorded:
    """Return what to apply for ``where``, or raise :class:`RestoreRefused`."""
    if mode is not None and not 0 <= mode <= MAX_MODE:
        raise RestoreRefused(
            f"{where}: recorded mode {mode:#o} has a setuid, setgid or sticky bit "
            "or is out of range"
        )
    if (uid is None) != (gid is None):
        raise RestoreRefused(f"{where}: recorded owner has only one of uid and gid ({uid}, {gid})")
    if uid is not None and gid is not None:
        for name, value in (("uid", uid), ("gid", gid)):
            if not 0 <= value <= MAX_ID:
                raise RestoreRefused(f"{where}: recorded {name} {value} is out of range")
        if allowed is not None and (uid, gid) not in allowed:
            raise RestoreRefused(
                f"{where}: recorded owner {uid}:{gid} is not in {RESTORE_OWNERS_ENV}"
            )
    return Recorded(mode, uid, gid)


def for_file(meta: wire.Meta, where: str, allowed) -> Recorded:
    """The checked mode and owner of a file; :data:`NOTHING` for old metadata."""
    if meta.mode is None and meta.uid is None and meta.gid is None:
        return NOTHING
    return check(where, meta.mode, meta.uid, meta.gid, allowed)


def for_dir(meta: wire.Meta, relpath: str, where: str, allowed) -> Recorded:
    """The checked mode and owner of a directory above a file, if the file lists it."""
    item = (meta.dirs or {}).get(relpath)
    if item is None:
        return NOTHING
    mode = item.get("mode")
    if isinstance(mode, int):
        # On a volume with fsGroup every directory has the setgid bit, and an
        # export published before it was masked records it. It is dropped,
        # never applied: kubelet sets it again where it belongs.
        mode &= ~stat.S_ISGID
    return check(
        f"{where} (directory {relpath})",
        mode,
        item.get("uid"),
        item.get("gid"),
        allowed,
    )


def apply(fd: int, recorded: Recorded, where: str, *, default_mode: int) -> None:
    """Set the mode, and the owner when running as root, on a new file or directory."""
    os.fchmod(fd, default_mode if recorded.mode is None else recorded.mode)
    if recorded.uid is None or recorded.gid is None:
        return
    if not (hasattr(os, "geteuid") and os.geteuid() == 0):
        log.debug("not root; %s keeps the owner of the restore process", where)
        return
    try:
        os.fchown(fd, recorded.uid, recorded.gid)
    except OSError as exc:
        log.warning(
            "fchown of restored %s to %d:%d failed: %s", where, recorded.uid, recorded.gid, exc
        )


def ensure_directory(directory: str) -> None:
    """Create missing watch or restore parents with the volume's access rights."""
    missing = []
    path = os.path.abspath(directory)
    while not os.path.lexists(path):
        path, name = os.path.split(path)
        missing.append(name)
    if not missing and os.path.isdir(path):
        return
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(path, flags)
    try:
        for name in reversed(missing):
            parent = os.fstat(fd)
            try:
                os.mkdir(name, 0o700, dir_fd=fd)
                created = True
            except FileExistsError:
                created = False
            child = os.open(name, flags, dir_fd=fd)
            os.close(fd)
            fd = child
            if created:
                if os.geteuid() == 0:
                    os.fchown(fd, parent.st_uid, parent.st_gid)
                os.fchmod(fd, stat.S_IMODE(parent.st_mode) & 0o3777)
    finally:
        os.close(fd)
