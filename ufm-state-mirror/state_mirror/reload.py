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

"""Detect a changed classifier file while the sidecar runs.

The classifier is a ConfigMap mounted as a directory. The kubelet replaces the
content of such a mount in one step (it swaps a symlink), so the file is always
complete when it is read. A mount with ``subPath`` is never updated, and this
module then never sees a change.

The file is compared by content, not by time: the kubelet rewrites the mount on
every sync even when nothing changed.
"""

from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass
from typing import Optional

import yaml

from state_mirror.classifier import Classifier, ClassifierError

log = logging.getLogger(__name__)

DEFAULT_CHECK_INTERVAL_S = 5.0


class ReloadRejected(Exception):
    """The new classifier is valid but cannot be applied to a running sidecar.

    The sidecar keeps the classifier it has. The change takes effect with a pod
    restart, or never (a conflict that the operator has to resolve).
    """


class WatchUnavailable(OSError):
    """The watches of the new classifier could not be set up right now.

    Not a property of the classifier file: the same file can be applied once
    the watch problem is gone, so the change is tried again on the next check.
    """


@dataclass(frozen=True)
class ClassifierChange:
    """A classifier file whose content differs from the one in use."""

    digest: str
    text: bytes

    def parse(self) -> Classifier:
        """Validate the new content. Raises :class:`ClassifierError`."""
        try:
            doc = yaml.safe_load(self.text)
        except yaml.YAMLError as exc:
            raise ClassifierError(f"classifier is not valid YAML: {exc}") from exc
        return Classifier.from_dict(doc)


def digest_of(text: bytes) -> str:
    return hashlib.sha256(text).hexdigest()


class ClassifierFile:
    """The classifier file and the digest of the content the sidecar runs with."""

    def __init__(self, path: str, applied_digest: Optional[str] = None):
        self.path = path
        self.applied_digest = applied_digest

    @staticmethod
    def load(path: str) -> tuple["ClassifierFile", Classifier]:
        """Read the file once, for startup: the classifier and its digest."""
        try:
            with open(path, "rb") as f:
                text = f.read()
        except OSError as exc:
            log.error("cannot read classifier %s: %s", path, exc)
            raise ClassifierError(f"cannot read classifier {path}: {exc}") from exc
        change = ClassifierChange(digest_of(text), text)
        classifier = change.parse()
        log.info(
            "loaded classifier %s (sha256 %s): %d entries, %d export(s), %d import(s)",
            path,
            change.digest[:12],
            len(classifier),
            len(classifier.exports),
            len(classifier.imports),
        )
        return ClassifierFile(path, change.digest), classifier

    def poll(self) -> Optional[ClassifierChange]:
        """Return the file content if it differs from the applied one.

        Raises ``OSError`` when the file cannot be read.
        """
        with open(self.path, "rb") as f:
            text = f.read()
        digest = digest_of(text)
        if digest == self.applied_digest:
            return None
        return ClassifierChange(digest, text)

    def applied(self, change: ClassifierChange) -> None:
        self.applied_digest = change.digest
