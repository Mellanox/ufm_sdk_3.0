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

"""StateMirror init container: materialize the storage backend -> emptyDir
before UFM starts (HLD 5.3.2 / 5.3.6 / 5.3.8).

Runs once, to completion, as a Kubernetes init container so UFM never starts on
partial state. Every classifier entry is either restored from the backend or,
on first install (no stored object), seeded from its baseline. Any restore
failure exits non-zero so the pod fails closed rather than booting UFM on
incomplete state.
"""

from __future__ import annotations

import dataclasses
import logging
import sys
from typing import Optional

from state_mirror.classifier import Classifier, Entry
from state_mirror.handlers import make_handler
from state_mirror.publisher import read_manifest, record_restored
from state_mirror.store import Store

log = logging.getLogger("state_mirror.restore")

_OWN_KEYS = "own keys"
_OLD_KEYS = "old keys"


def run(
    classifier: Classifier, store: Store, ufm_version: str, *, initial_install: bool = False
) -> int:
    """Restore every entry from the install-wide ``store`` (HLD 5.2.3, 5.3.6)."""
    log.info("restore: %d classifier entries", len(classifier))
    restored, bootstrapped, absent, from_legacy = 0, 0, 0, 0
    written_by = _written_by()
    try:
        manifests = _manifests(classifier, store)
    except Exception:
        log.exception("cannot read the export manifests; failing closed")
        return 1
    for entry in classifier.entries:
        handler = make_handler(entry, store, ufm_version, written_by, identity=classifier.identity)
        manifest = manifests.get(entry.export)
        legacy = None
        if entry.legacy_key is not None and not _migrated(manifest, entry.legacy_key):
            legacy = make_handler(_legacy_entry(entry), store, ufm_version, written_by)
            # The old key stands in for this member and must stay inside its export.
            legacy.boundary = entry
            legacy.reads_old_keys = True
        # While an entry is still restored from its old key, the manifest is not
        # a complete list yet: the publisher writes it empty at its start and
        # fills it at the end of its first scan. A body already stored under the
        # new key was taken from the running pod and must win over the old key,
        # listed or not. (A file deleted in that time comes back from the old
        # key in any case.) After the migration the manifest decides.
        handler.manifest = None if legacy is not None else manifest
        try:
            source = _restore_entry(handler, legacy)
            if source == _OLD_KEYS:
                from_legacy += 1
                log.info("restored %s from its old key %s", entry.path, entry.legacy_key)
            elif source == _OWN_KEYS:
                restored += 1
                log.info("restored %s", entry.path)
            elif handler.deleted_by_owner():
                absent += 1
                log.info("%s was deleted by its owner; not seeding its baseline", entry.path)
            else:
                handler.bootstrap()
                bootstrapped += 1
                log.info("bootstrapped %s (baseline=%s)", entry.path, entry.baseline.value)
        except Exception:
            log.exception("restore failed for entry %s; failing closed", entry.path)
            return 1
    try:
        # A clean install has no upgrade handoff. Establish its version before
        # the first publication so a neighbour's legacy record cannot block it.
        if (
            initial_install
            and classifier.deployment_id
            and classifier.identity.owner == "ufm"
            and not (restored or from_legacy or any(manifests.values()))
        ):
            from state_mirror.upgrade import initialize_manifest, load_manifest

            if load_manifest(store, classifier.deployment_id) is None:
                initialize_manifest(store, classifier.deployment_id, ufm_version)
        for export in classifier.exports:
            # What this restore read is what the sidecar may take for restored.
            old_keys = {member.legacy_key for member in export.members if member.legacy_key}
            if old_keys and record_restored(
                store, classifier.identity, export.name, old_keys, ufm_version, written_by
            ):
                log.info("recorded the old key(s) of export %s as restored", export.name)
    except Exception:
        log.exception("cannot record restored state; failing closed")
        return 1
    if restored or from_legacy:
        log.info(
            "existing backend state restored; uninstall retains saved state. "
            "For an intentional clean installation follow the clean-start procedure"
        )
    log.info(
        "restore complete: %d restored, %d restored from old keys, %d bootstrapped, "
        "%d left deleted",
        restored,
        from_legacy,
        bootstrapped,
        absent,
    )
    return 0


def _legacy_entry(entry: Entry) -> Entry:
    """The entry as the ``entries`` classifier had it: same path, the old key."""
    return dataclasses.replace(
        entry,
        redis_key=None if entry.is_directory else entry.legacy_key,
        redis_key_prefix=entry.legacy_key if entry.is_directory else None,
        export=None,
        export_path=None,
        legacy_key=None,
    )


def _restore_entry(handler, legacy) -> Optional[str]:
    """Restore one entry; say where it came from, or ``None`` if nothing is stored.

    ``legacy`` is given while the entry's export is not migrated. Until the
    export was published completely under its own keys, the old keys hold the
    state. A run that stopped halfway may already have written some bodies under
    the new keys: those were taken from the running pod, so they are at least as
    new as the old ones and win. A directory therefore gets its old children
    first and its new children on top; a single file gets the new body if there
    is one, else the old.
    """
    if legacy is None:
        return _OWN_KEYS if handler.restore() else None
    if legacy.entry.is_directory:
        # What is stored under the new keys wins, also where a path changed
        # between a file and a directory: an old "a" would otherwise be
        # written first and stand in the way of a new "a/b".
        legacy.superseded = handler.stored_children()
        used_old = legacy.restore()
        used_new = handler.restore()
        if used_old:
            return _OLD_KEYS
        return _OWN_KEYS if used_new else None
    if handler.restore():
        return _OWN_KEYS
    return _OLD_KEYS if legacy.restore() else None


def _migrated(manifest, legacy_key: str) -> bool:
    """Whether the state under ``legacy_key`` was published under the export's own keys."""
    return manifest is not None and manifest.migrated(legacy_key)


def _manifests(classifier: Classifier, store: Store) -> dict:
    """Per export, its manifest; ``None`` when the owner has not written one yet.

    The manifest is what the owner last committed. A body that it does not list
    is the body of a deleted file that was not removed yet, so restoring it
    would bring the file back; a body that it lists has to be in the backend.
    Without a manifest (first start, or an ``entries`` classifier) everything
    stored is restored, as before.
    """
    return {
        export.name: read_manifest(store, classifier.identity, export.name)
        for export in classifier.exports
    }


def _sharing_checks(classifier: Classifier, store: Store) -> bool:
    """The checks that run before anything is restored, also without the preflight.

    The deployment ID must be the one this install last started with, and the old
    keys that no export takes over are listed, reported and, when the install
    asks for it, refuse the start. A refusal leaves the pod in its init phase
    with the state untouched.
    """
    from state_mirror import identity, inventory
    from state_mirror.index import default_claimant

    try:
        if classifier.identity is not None:
            identity.check(store, default_claimant(classifier), classifier.identity)
        report, configmaps = inventory.report_configmaps_from_env(classifier)
        inventory.run(
            classifier,
            store,
            report_configmap=report,
            configmaps=configmaps,
            fail_on_uncovered=inventory.fail_on_uncovered_from_env(),
        )
    except (identity.IdentityMismatch, inventory.UncoveredLegacyKeys) as exc:
        log.error("restore refused: %s", exc)
        return False
    return True


def main() -> int:
    import os

    from state_mirror.backends import backend_from_env, build_store
    from state_mirror.logconfig import setup_logging

    global log
    log = setup_logging("state_mirror.restore")
    classifier_path = os.environ.get("CLASSIFIER_PATH", "/etc/state_mirror/state_mirror.yaml")
    ufm_version = os.environ.get("UFM_VERSION", "unknown")
    log.info("state-mirror restore starting (ufm_version=%s)", ufm_version)
    try:
        classifier = Classifier.load_file(classifier_path)
        store = build_store(backend_from_env())
        if not _sharing_checks(classifier, store):
            return 1
        rc = run(
            classifier,
            store,
            ufm_version,
            initial_install=os.environ.get("STATE_MIRROR_INITIAL_INSTALL") == "true",
        )
        if rc == 0:
            from state_mirror.watcher import prepare_watch_dirs

            prepare_watch_dirs(classifier.entries)
    except Exception:
        log.exception("restore failed; refusing to start UFM on incomplete state")
        return 1
    if rc == 0:
        log.info("state-mirror restore finished successfully")
    return rc


def _written_by() -> str:
    import os

    return "state-mirror:" + os.environ.get("STATE_MIRROR_GIT_SHA", "dev")


if __name__ == "__main__":
    sys.exit(main())
