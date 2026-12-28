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

"""Notification records and pod startup markers on the subscriber's view volumes."""

from __future__ import annotations

import json
import logging
import math
import os
import stat
import threading
from contextlib import contextmanager, suppress

from state_mirror.classifier import NOTIFY_EVENTS, Classifier, Import
from state_mirror.subscriber import PRIVATE_DIR, import_layout, open_private_dir

log = logging.getLogger(__name__)


@contextmanager
def _private(root: str):
    directory = os.path.join(root, PRIVATE_DIR)
    with suppress(FileExistsError):
        os.mkdir(directory, 0o700)
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        yield fd
    finally:
        os.close(fd)


def write_marker(root: str) -> None:
    with _private(root) as parent:
        fd = os.open(
            "started",
            os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
            0o600,
            dir_fd=parent,
        )
        os.close(fd)


class Startup:
    """Serialize publication of the startup latch with the end of a pass."""

    def __init__(self, roots):
        self.lock = threading.Lock()
        self.roots = set(roots)
        self.started = False
        self.marked = set()
        for root in self.roots:
            try:
                with _private(root) as parent:
                    info = os.stat("started", dir_fd=parent, follow_symlinks=False)
                    if stat.S_ISREG(info.st_mode):
                        self.marked.add(root)
            except FileNotFoundError:
                pass
            except OSError as exc:
                log.warning("Cannot read startup marker in %s: %s", root, exc)

    def mark(self) -> set[str]:
        """Called under lock. Return roots where only the in-memory latch is available."""
        if self.started:
            return set()
        for root in self.roots - self.marked:
            try:
                write_marker(root)
                self.marked.add(root)
            except OSError as exc:
                log.warning("Cannot write startup marker in %s: %s", root, exc)
        self.started = True
        return self.roots - self.marked


class Record:
    """Private to one import. The hook lock serializes every operation."""

    def __init__(self, classifier: Classifier, imported: Import):
        self.root, _ = import_layout(classifier, imported)
        self.filename = imported.name + ".json"
        self.identity = {
            "deployment_id": classifier.deployment_id,
            "owner": imported.owner.label,
            "export": imported.export,
            "destination": os.path.normpath(imported.destination),
        }

    @contextmanager
    def _directory(self):
        parent = open_private_dir(self.root, "notify")
        try:
            yield parent
        finally:
            os.close(parent)

    def load(self, now: float) -> dict | None:
        with self._directory() as parent:
            try:
                fd = os.open(
                    self.filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent
                )
            except FileNotFoundError:
                return None
            with os.fdopen(fd, "rb") as stream:
                raw = stream.read(65537)
                if len(raw) > 65536:
                    raise ValueError("oversized notification record")
                data = json.loads(raw)
        if (
            not isinstance(data, dict)
            or type(data.get("schema_version")) is not int
            or data["schema_version"] != 1
        ):
            raise ValueError("unknown notification record format")
        if any(data.get(key) != value for key, value in self.identity.items()):
            raise ValueError("notification record belongs to another import")
        kinds = data.get("kinds")
        if (
            data.get("state") not in ("applying", "held", "owed")
            or not isinstance(kinds, list)
            or any(kind not in NOTIFY_EVENTS for kind in kinds)
            or not isinstance(data.get("kinds_unknown"), bool)
            or any(type(data.get(k)) is not int or data[k] < 0 for k in ("epoch", "revision"))
        ):
            raise ValueError("invalid notification record")
        since = data.get("pending_since", now)
        if type(since) not in (int, float) or not 0 < since <= now or not math.isfinite(since):
            since = now
        data["pending_since"] = since
        return data

    def remove(self) -> None:
        with self._directory() as parent, suppress(FileNotFoundError):
            os.unlink(self.filename, dir_fd=parent)

    def save(self, state, kinds, unknown, revision, since) -> None:
        data = {
            "schema_version": 1,
            **self.identity,
            "state": state,
            "kinds": sorted(kinds),
            "kinds_unknown": unknown,
            "epoch": revision[0],
            "revision": revision[1],
            "pending_since": since,
        }
        tmp = "." + self.filename + ".tmp"
        with self._directory() as parent:
            with suppress(FileNotFoundError):
                os.unlink(tmp, dir_fd=parent)
            fd = os.open(
                tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=parent
            )
            try:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(json.dumps(data, sort_keys=True).encode())
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(tmp, self.filename, src_dir_fd=parent, dst_dir_fd=parent)
            except OSError:
                with suppress(OSError):
                    os.unlink(tmp, dir_fd=parent)
                raise
