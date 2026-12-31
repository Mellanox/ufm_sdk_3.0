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

"""Backend key layout for state sharing (HLD 9.2).

Every object of a version 2 classifier lives under its owner's prefix::

    ufm:<deployment-id>:owner:ufm:<export>:<key>
    ufm:<deployment-id>:owner:plugin:<name>:<export>:<key>

The first segment after the owner is the export name. The name
``state-mirror`` is reserved there for the owner's control objects: one export
manifest per export and the publisher record. The index of the whole
deployment sits outside any owner prefix. A classifier with ``entries`` uses
none of this: its keys are the ones it names.

This module is the one place that builds and recognizes these keys, so the
classifier, the publisher and the ConfigMap labels cannot drift apart.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional

CONTROL_SEGMENT = "state-mirror"

KIND_MANIFEST = "manifest"
KIND_PUBLISHER = "publisher"
KIND_INDEX = "index"
KIND_UPGRADE = "upgrade-manifest"
LEGACY_UPGRADE_KEY = "state-mirror:upgrade-manifest"

_NAME = r"[a-z0-9][a-z0-9-]*"
# Both are used with ``fullmatch``. The rest of an owned key is a file path and
# may hold any character, a newline included (DOTALL).
_OWNED_RE = re.compile(
    rf"ufm:(?P<deployment>{_NAME}):owner:(?P<owner>ufm|plugin:{_NAME}):(?P<rest>.*)", re.DOTALL
)
_INDEX_RE = re.compile(rf"ufm:(?P<deployment>{_NAME}):{CONTROL_SEGMENT}:index")


def owner_prefix(deployment_id: str, owner: str) -> str:
    """Prefix of everything ``owner`` (``ufm`` or ``plugin:<name>``) writes."""
    return f"ufm:{deployment_id}:owner:{owner}:"


def export_prefix(deployment_id: str, owner: str, export: str) -> str:
    """Prefix of the file bodies of one export."""
    return f"{owner_prefix(deployment_id, owner)}{export}:"


def manifest_prefix(deployment_id: str, owner: str) -> str:
    """Prefix of the export manifests of one owner."""
    return f"{owner_prefix(deployment_id, owner)}{CONTROL_SEGMENT}:manifest:"


def manifest_key(deployment_id: str, owner: str, export: str) -> str:
    return f"{manifest_prefix(deployment_id, owner)}{export}"


def publisher_key(deployment_id: str, owner: str) -> str:
    return f"{owner_prefix(deployment_id, owner)}{CONTROL_SEGMENT}:publisher"


def events_channel(deployment_id: str, owner: str) -> str:
    """Redis/Valkey channel on which the owner announces a new manifest."""
    return f"{owner_prefix(deployment_id, owner)}{CONTROL_SEGMENT}:events"


def upgrade_key(deployment_id: Optional[str]) -> str:
    if deployment_id is None:
        return LEGACY_UPGRADE_KEY
    # Older inventories skip every owner key, including unknown controls.
    return f"{owner_prefix(deployment_id, 'ufm')}{CONTROL_SEGMENT}:{KIND_UPGRADE}"


def index_key(deployment_id: str) -> str:
    return f"ufm:{deployment_id}:{CONTROL_SEGMENT}:index"


@dataclass(frozen=True)
class KeyScope:
    """What a key (or a listing prefix) says about where it belongs."""

    deployment_id: str
    owner: Optional[str] = None  # None for deployment-wide controls
    kind: Optional[str] = None  # None for a file body


def scope_of(key: str) -> Optional[KeyScope]:
    """Deployment, owner and kind of a state-sharing key or key prefix.

    Returns ``None`` for any other key, which is how the keys of an ``entries``
    classifier are left exactly as they were.
    """
    match = _INDEX_RE.fullmatch(key)
    if match:
        return KeyScope(match.group("deployment"), kind=KIND_INDEX)
    match = _OWNED_RE.fullmatch(key)
    if not match:
        return None
    rest = match.group("rest")
    kind = None
    if rest == f"{CONTROL_SEGMENT}:publisher":
        kind = KIND_PUBLISHER
    elif match.group("owner") == "ufm" and rest in (
        f"{CONTROL_SEGMENT}:{KIND_UPGRADE}",
        f"{CONTROL_SEGMENT}:{KIND_UPGRADE}:meta",
    ):
        kind = KIND_UPGRADE
    elif rest.startswith(f"{CONTROL_SEGMENT}:manifest:"):
        kind = KIND_MANIFEST
    return KeyScope(match.group("deployment"), match.group("owner"), kind)
