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

"""Inventory of the old keys when state sharing is turned on.

Turning sharing on moves UFM from an ``entries`` classifier to a version 2
classifier. A version 2 member takes over an old key through ``legacyKey``. A
key that no member names stays where it is, is never deleted, and is not read
by the new release. This module lists every old key and says which of the two
it is, so that an operator can see what was left behind.

The inventory is for the UFM owner only. A plugin's classifier has no old keys,
and the old keys in the same backend belong to UFM.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from typing import Callable, Optional

from state_mirror import keys, wire
from state_mirror.classifier import SCHEMA_VERSION_SHARING, Classifier
from state_mirror.store import Store

log = logging.getLogger(__name__)

FATE_TAKEN_OVER = "taken over"
FATE_NOT_COVERED = "not covered"

REPORT_CONFIGMAP_ENV = "STATE_MIRROR_MIGRATION_REPORT_CONFIGMAP"
FAIL_ON_UNCOVERED_ENV = "STATE_MIRROR_FAIL_ON_UNCOVERED_LEGACY_KEYS"
REPORT_KEY = "report.json"
REPORT_LABEL = "state-mirror.nvidia.com/migration-report"

# Keys that belong to StateMirror itself and are not old state.
_UPGRADE_MANIFEST_KEY = "state-mirror:upgrade-manifest"
_IDENTITY_PREFIX = "ufm:state-mirror:identity:"


class UncoveredLegacyKeys(RuntimeError):
    """Old keys that no export takes over, and the install asked to fail on them."""


@dataclass(frozen=True)
class Item:
    """One old key, or one old key prefix, and what happens to it."""

    key: str
    fate: str
    export: Optional[str]
    objects: int

    def to_dict(self) -> dict:
        return {
            "key": self.key,
            "fate": self.fate,
            "export": self.export,
            "objects": self.objects,
        }


@dataclass(frozen=True)
class Inventory:
    items: tuple[Item, ...]

    @property
    def uncovered(self) -> int:
        """Number of stored objects that no export takes over."""
        return sum(item.objects for item in self.items if item.fate == FATE_NOT_COVERED)

    @property
    def taken_over(self) -> int:
        return sum(item.objects for item in self.items if item.fate == FATE_TAKEN_OVER)

    def to_json(self, *, generated_at: str) -> str:
        return json.dumps(
            {
                "generated_at": generated_at,
                "old_classifier": "entries",
                "new_classifier": "version 2",
                "taken_over_objects": self.taken_over,
                "not_covered_objects": self.uncovered,
                "items": [item.to_dict() for item in self.items],
            },
            indent=2,
            sort_keys=True,
        )


def applies(classifier: Classifier) -> bool:
    """Whether an inventory makes sense: a version 2 classifier of the UFM owner."""
    return (
        classifier.schema_version == SCHEMA_VERSION_SHARING
        and classifier.identity is not None
        and classifier.identity.owner == "ufm"
    )


def _is_old_body_key(key: str, stored: frozenset = frozenset()) -> bool:
    # A key that ends like a metadata key is a body when it has metadata of its
    # own: a file named ``meta`` in a directory (``ufm:tree:meta``).
    if key.endswith(wire.META_SUFFIX) and key + wire.META_SUFFIX not in stored:
        return False
    if key == _UPGRADE_MANIFEST_KEY or key.startswith(_IDENTITY_PREFIX):
        return False
    if not key.startswith("ufm:"):
        return False  # not ours: a shared Redis can hold other applications' keys
    return keys.scope_of(key) is None


def _group(key: str) -> str:
    """The directory part of a key with a path, else the key."""
    head, sep, _tail = key.rpartition("/")
    return head + sep if sep else key


def compute(classifier: Classifier, store: Store) -> Inventory:
    """List the old keys and the fate of each. Read only."""
    # Only UFM's keys: a shared Redis can hold keys of other applications,
    # some of them not even text.
    stored = frozenset(store.list_keys("ufm:"))
    old = sorted(key for key in stored if _is_old_body_key(key, stored))
    counts: dict[tuple[str, str, Optional[str]], int] = {}
    for key in old:
        fate_key = _taken_over_by(classifier, key)
        if fate_key is not None:
            entry_key, export = fate_key
            counts[(entry_key, FATE_TAKEN_OVER, export)] = (
                counts.get((entry_key, FATE_TAKEN_OVER, export), 0) + 1
            )
        else:
            group = _group(key)
            counts[(group, FATE_NOT_COVERED, None)] = (
                counts.get((group, FATE_NOT_COVERED, None), 0) + 1
            )
    items = tuple(
        Item(key=key, fate=fate, export=export, objects=count)
        for (key, fate, export), count in sorted(counts.items())
    )
    return Inventory(items)


def _taken_over_by(classifier: Classifier, key: str) -> Optional[tuple[str, Optional[str]]]:
    """The old key or prefix of the member that takes ``key`` over, and its export."""
    for entry in classifier.entries:
        legacy = entry.legacy_key
        if legacy is None:
            continue
        if entry.is_directory:
            if key.startswith(legacy):
                return legacy, entry.export
        elif key == legacy:
            return legacy, entry.export
    return None


def fail_on_uncovered_from_env() -> bool:
    return os.environ.get(FAIL_ON_UNCOVERED_ENV, "").strip().lower() in ("1", "true", "yes", "on")


def report_configmaps_from_env(classifier: Classifier):
    """``(name, ConfigMap client)`` of the report the environment asks for.

    The client is ``None`` when no report is asked for, the inventory does not
    apply, or the client cannot be built (no Kubernetes credentials): the
    report is optional, so that is logged and the inventory is only logged.
    """
    import os

    name = os.environ.get(REPORT_CONFIGMAP_ENV)
    if not name or not applies(classifier):
        return name, None
    try:
        from kubernetes import client, config

        from state_mirror.k8s_client import K8sConfigMapApi, detect_namespace

        config.load_incluster_config()
        return name, K8sConfigMapApi(client.CoreV1Api(), detect_namespace())
    except Exception:
        log.exception(
            "cannot reach Kubernetes to write the inventory to the ConfigMap %s; "
            "the inventory is only logged",
            name,
        )
        return name, None


def run(
    classifier: Classifier,
    store: Store,
    *,
    report_configmap: Optional[str] = None,
    configmaps=None,
    fail_on_uncovered: bool = False,
    now: Optional[Callable[[], str]] = None,
) -> Optional[Inventory]:
    """Make the inventory, log it, write the report, and apply ``fail_on_uncovered``.

    Returns ``None`` when it does not apply. Failing to write the report is
    logged and does not stop the upgrade: the keys are kept in any case.
    """
    if not applies(classifier):
        return None
    inventory = compute(classifier, store)
    for item in inventory.items:
        log.info(
            "old keys %s: %s%s (%d object(s))",
            item.key,
            item.fate,
            f" by export {item.export}" if item.export else "",
            item.objects,
        )
    log.info(
        "inventory of old keys: %d object(s) taken over, %d not covered",
        inventory.taken_over,
        inventory.uncovered,
    )
    if report_configmap and configmaps is not None:
        _write_report(configmaps, report_configmap, inventory, now)
    if fail_on_uncovered and inventory.uncovered:
        raise UncoveredLegacyKeys(
            f"{inventory.uncovered} stored object(s) are not taken over by any export "
            f"(see the inventory above or the ConfigMap {report_configmap or '(not set)'}); "
            "name their directories in sharing.legacyPluginDirs, or set "
            "sharing.failOnUncoveredLegacyKeys to false to keep them where they are"
        )
    return inventory


def _write_report(configmaps, name: str, inventory: Inventory, now) -> None:
    from state_mirror.upgrade import _utcnow_iso

    stamp = (now or _utcnow_iso)()
    try:
        existing = configmaps.read_cm(name)
        if existing is not None and (
            set(existing.get("data") or {}) - {REPORT_KEY} or existing.get("binary_data")
        ):
            # It holds something other than a report: a mistaken name must not
            # replace configuration.
            log.error(
                "not writing the inventory to the ConfigMap %s: it exists and holds data "
                "other than %s, so it is not a migration report",
                name,
                REPORT_KEY,
            )
            return
        configmaps.write_cm(
            name,
            # A chart can bootstrap this report with Helm ownership/retention
            # metadata. Losing its live keep annotation lets Helm delete it
            # when the bootstrap disappears from the next upgrade manifest.
            labels={**((existing or {}).get("labels") or {}), REPORT_LABEL: "true"},
            annotations=dict((existing or {}).get("annotations") or {}),
            data={REPORT_KEY: inventory.to_json(generated_at=stamp)},
            binary_data={},
        )
        log.info("wrote the inventory to the ConfigMap %s", name)
    except Exception:
        log.exception("could not write the inventory to the ConfigMap %s", name)
