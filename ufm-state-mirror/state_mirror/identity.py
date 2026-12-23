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

"""A record that tells a sidecar its deployment ID changed.

Every key of a version 2 classifier contains the deployment ID, the index
included. A sidecar that is started with another ID therefore looks at an empty
prefix and cannot tell this from a first install. The identity record is stored
under a key that does *not* contain the ID::

    ufm:state-mirror:identity:<hash of the claimant>

It holds the claimant (``<namespace>/<Helm release>/<workload>``), the owner and
the deployment ID the sidecar last started with. The claimant is the same after
a pod restart and an upgrade and different for another install, so two
deployments that share one Redis do not meet in one record.

The sidecar writes the record after its first successful start with a version 2
classifier. The upgrade preflight and the restore container compare it with the
ID of the classifier they are about to use, and refuse a different one.
Without ``STATE_MIRROR_CLAIMANT`` the claimant cannot tell installs apart, so
nothing is written or compared.
"""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass
from typing import Optional

from state_mirror import wire
from state_mirror.store import Store

log = logging.getLogger(__name__)

KEY_PREFIX = "ufm:state-mirror:identity:"
HANDLER = "identity"
UNSET_PREFIX = "unset/"


class IdentityMismatch(RuntimeError):
    """The deployment ID differs from the one this sidecar last started with."""


@dataclass(frozen=True)
class Record:
    claimant: str
    owner: str
    deployment_id: str

    def to_body(self) -> bytes:
        return json.dumps(
            {"claimant": self.claimant, "owner": self.owner, "deployment_id": self.deployment_id},
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")

    @staticmethod
    def from_body(body: bytes, key: str) -> "Record":
        try:
            raw = json.loads(body)
            return Record(raw["claimant"], raw["owner"], raw["deployment_id"])
        except (ValueError, TypeError, KeyError) as exc:
            raise wire.WireError(f"identity record {key!r} is malformed: {exc}") from exc


def key_for(claimant: str) -> str:
    return KEY_PREFIX + hashlib.sha256(claimant.encode("utf-8")).hexdigest()[:16]


def usable(claimant: str) -> bool:
    """Whether the claimant tells this install apart from another one."""
    return bool(claimant) and not claimant.startswith(UNSET_PREFIX)


def read(store: Store, claimant: str) -> Optional[Record]:
    result = store.get(key_for(claimant))
    if result is None:
        return None
    return Record.from_body(result[0], key_for(claimant))


def check(store: Store, claimant: str, identity: wire.Identity) -> None:
    """Raise :class:`IdentityMismatch` if the record has another deployment ID.

    No record means a first start with sharing on: nothing to compare.
    """
    if not usable(claimant):
        log.info("no STATE_MIRROR_CLAIMANT: the deployment ID is not checked")
        return
    record = read(store, claimant)
    if record is None:
        return
    if record.deployment_id != identity.deployment_id or record.owner != identity.owner:
        raise IdentityMismatch(
            f"deployment ID {identity.deployment_id!r} (owner {identity.owner}) differs from "
            f"{record.deployment_id!r} (owner {record.owner}) that {claimant} last started with. "
            "The state under the old ID would no longer be read. If the change is intended, run "
            "'python -m state_mirror.index identity --reset' first"
        )


def write(
    store: Store, claimant: str, identity: wire.Identity, *, ufm_version: str, written_by: str
) -> bool:
    """Store the record; return whether it was written (it is not if unchanged).

    A record with another deployment ID or owner is kept, and the mismatch is
    logged: only restore may decide about it, and an operator resets it on
    purpose (``identity --reset``). Otherwise a sidecar that restarts with a
    changed classifier, without a restore before it, would erase the record
    the next restore must refuse the change by.
    """
    if not usable(claimant):
        return False
    try:
        current = read(store, claimant)
    except wire.WireError:
        current = None  # a malformed record is replaced
    if current is not None and (
        current.deployment_id != identity.deployment_id or current.owner != identity.owner
    ):
        log.error(
            "deployment ID %r (owner %s) differs from %r (owner %s) that %s last started "
            "with; the identity record is kept and the next restore refuses the start. If "
            "the change is intended, run 'python -m state_mirror.index identity --reset'",
            identity.deployment_id,
            identity.owner,
            current.deployment_id,
            current.owner,
            claimant,
        )
        return False
    record = Record(claimant, identity.owner, identity.deployment_id)
    body = record.to_body()
    key = key_for(claimant)
    meta = store.get_meta(key)
    if meta is not None and meta.content_hash == wire.content_hash(body):
        return False
    store.put(key, body, wire.build_meta(body, HANDLER, ufm_version, written_by))
    log.info("wrote the identity record %s for %s", key, claimant)
    return True


def reset(store: Store, claimant: str) -> bool:
    """Delete the record of ``claimant``; return whether there was one."""
    key = key_for(claimant)
    existed = store.get_meta(key) is not None
    if existed:
        store.delete(key)
    return existed
