# ufm-state-mirror

The **StateMirror** sidecar makes UFM's runtime state durable in Redis/Valkey
when UFM runs on Kubernetes with ephemeral (`emptyDir`) pod storage. It is the
implementation of the Redis-backed storage mode described in the
`HLD_redis_sidecar_storage_mode` HLD (kept in the UFM repo).

This is a **standalone, consumer-agnostic** component: it ships only the
mirroring engine. The list of files to mirror (the *classifier*) is supplied at
runtime by each consumer (UFM, UFM HA) via a ConfigMap mounted at
`CLASSIFIER_PATH` — see `examples/classifier-example.yaml` for the schema. The
authoritative, file-set-reconciled classifier lives in the consumer repo.

The same image runs in two roles inside the UFM pod:

| Role | Command | When | Purpose |
|------|---------|------|---------|
| restore | `python -m state_mirror.restore` | init container | Materialize Redis → `emptyDir` **before** UFM starts; fails closed on incomplete state. |
| mirror | `python -m state_mirror.mirror` | native sidecar | Continuously mirror `emptyDir` → Redis as files change. |

## How it works

- **Classifier** (supplied by the consumer at `CLASSIFIER_PATH`; see
  `examples/classifier-example.yaml`): the single source of truth for which
  files are durable and how (handler, storage key, first-install baseline).
  Validated and fails closed at load.
- **Handlers**: `blob`, `atomic_blob`, `directory` (key-per-child fan-out), and
  `sqlite`. SQLite DBs are made durable with consistent online-backup snapshots
  (snapshot-only — the whole DB is shipped when it changes, no WAL-shipping),
  polled by a WAL-aware change fingerprint so live writes are detected whether
  the DB is in rollback-journal or WAL mode. Publishing leaves the live DB's
  journal mode unchanged. When restoring a plugin's WAL snapshot, restore
  switches the temporary copy to rollback journal mode (`DELETE`) so the
  read-only sidecar can open it before the plugin starts. Restore runs
  `PRAGMA integrity_check` before installing the database.
  If a writer closes between polls and removes the WAL files, a read-only
  sidecar may be unable to open the database. It then takes a temporary
  copy under a shared file lock and checks its integrity before backing it
  up. A journal appearing or a database change during capture aborts the
  attempt. The next poll retries and the previous backup stays available.
- **Wire format**: each file is two Redis keys — `<key>` (raw bytes) and
  `<key>:meta` (JSON: content hash, size, versions) — written in one
  transaction and verified on restore (hash/size/format), failing closed.
- **Change detection**: event-driven via [`watchdog`](https://pythonhosted.org/watchdog/);
  a periodic full scan reconciles anything events miss.
- **Redis discovery**: Sentinel-aware (`redis_client.master_for`) so writes
  follow failovers automatically.
- **Storage backends** (pluggable `Store`, install-wide — HLD 5.2.3): exactly
  one backend is selected at install time via the `STATE_MIRROR_BACKEND` env var
  and used for every entry — there is no per-file routing. `configmap` is the
  default; `redis` is the alternative. The same body+meta wire contract and
  fail-closed verification apply to both. The `configmap` backend stores each
  key as one Kubernetes ConfigMap (`binaryData` body + a `meta` field) and
  enforces the ~1 MiB etcd object cap fail-closed, so it requires the consumer
  to grant the pod's ServiceAccount ConfigMap RBAC in its namespace (HLD 8.7).
  Choose `redis` (BYO Redis/Valkey) when state exceeds the ConfigMap cap or is
  high-churn; a Redis install never loads the kubernetes client.
- **Export manifest** (`schemaVersion: 2` classifier): each export has one
  manifest object that lists every file with its hash, size and mode. It is
  what the owner has committed, and restore follows it: a stored body that it
  does not list is not restored, a listed file whose body is missing fails the
  restore, and a single-file member that the owner deleted is not seeded from
  its baseline again. A body that differs from its manifest entry is restored
  and logged as a warning, because the owner writes a body before the manifest
  that lists it.
  **If restore fails because a listed body is missing** ("lists ... but its
  body is not in the backend"), the pod stays in its init container, and the
  sidecar that would publish the file again never starts. A sidecar that is
  still running repairs this by itself on its next full scan. When there is
  none, delete the manifest object of that export, and nothing else: on Redis
  the key `ufm:<deployment-id>:owner:<owner>:state-mirror:manifest:<export>`
  and the same key with `:meta`; on ConfigMaps the ConfigMap whose
  `state-mirror.nvidia.com/key` annotation is that key. Restore then treats
  the export as having no manifest: it restores every stored body, seeds a
  missing single file from its baseline, and the sidecar writes a new manifest
  on its first scan. The cost: the manifest's record of deletes is gone, so a
  file that was deleted and whose body was not removed yet comes back, and a
  single file deleted earlier is seeded from its baseline again. Do not delete
  the publisher record or the bodies.
  The manifest is one backend object, so on the `configmap` backend it is under
  the same ~1 MiB cap: an export holds **about 4,000 files** there (each file
  costs 200 to 280 bytes of it, by the length of its path). Above that the manifest write is
  refused, the log names the export and its file count, and nothing of that
  export is published until it has fewer files. Split a large tree into several
  exports, or use the `redis` backend, which has no such cap.
  The publisher record fences an old owner pod: once a newer pod holds it, the
  old one writes no manifest and deletes no body. The check and the delete are
  two backend calls, so a pod that is replaced during a delete can still remove
  one body that its replacement has just published again. That window is one
  backend round trip. Closing it needs a conditional delete in each store.
  An export whose ownership claim is rejected keeps its file list in the
  manifest, with `withheld: true`. A reader of the export treats a withheld
  manifest as one without files. Restore still follows the list, so the owner
  gets its state back in a new pod, and its stored bodies are kept.
  An export or a member that is removed from the classifier leaves the
  manifest, and its stored bodies are kept. That holds for a reload and for a
  removal that comes with a pod restart, the last export of an owner included:
  a sidecar whose classifier has only imports empties the manifests an earlier
  pod of its owner left, and then holds no publisher record.

## Resilience model

- A Redis outage **degrades mirroring but never crashes the sidecar** — crashing
  would lose the `emptyDir`. Redis health is surfaced via metrics/alerts, not by
  failing the liveness probe.
- `restore` exits non-zero on any failure so UFM never boots on partial state.
- When `restore` overwrites an existing file it **preserves the original
  owner/group/mode**: the consumer seeds each file with its correct identity
  before restore, so the (typically root-run) restore re-applies the captured
  `uid/gid/mode` after its atomic replace. `chown` is best-effort and only runs
  when effectively root; a brand-new file is left to the consumer to own.

## HTTP endpoints (port 9180)

| Path | Meaning |
|------|---------|
| `/ready` | 200 once restore/initial-scan done, the watcher is armed and every `required` import is in sync (used by the chart's startup wait container). See "Readiness and imports". |
| `/healthz` | Liveness of the mirror loop. Deliberately does **not** fail on Redis-unreachable, and not on an import that fails or lags. |
| `/metrics` | Prometheus text exposition (below). |

## Metrics

- `state_mirror_ready` — 1 when ready.
- `state_mirror_backend_reachable` — 1 if the latest backend activity completed
  without a backend failure. Local filesystem errors fail reconciliation but do
  not mark Redis or the Kubernetes API unreachable.
- `state_mirror_watchdog_active` — 1 if the watchdog observer is running.
- `state_mirror_watchdog_restarts_total` — times the observer stopped while the
  sidecar was running and was started again. The observer stops as a whole when
  a watched directory is removed (also when it is recreated right away). The
  sidecar starts it again at once (then every 1 s, doubling to 60 s, while that
  fails) and runs a full scan. A file deleted while no observer ran is not
  seen: it stays in the backend, as for any deletion that was not observed.
- `state_mirror_poll_only_enabled` — 1 only when the internal, unsupported
  poll-only readiness escape hatch was explicitly enabled.
- `state_mirror_last_write_timestamp_seconds` — last successful store write.
- `state_mirror_dirty_queue_depth`, `state_mirror_pending_deletes` — backlog.
- `state_mirror_mirror_ops_total`, `state_mirror_full_scans_total`,
  `state_mirror_events_total` — counters.
- `state_mirror_dropped_events_total` — observed deletes dropped from the bounded
  queue under the D2 drop policy (oldest dropped first during a long outage).
  A dropped delete is **not** propagated: the file stays in the backend and is
  re-materialized on the next restore (the backend wins). A persistently rising
  value means delete durability is lagging (HLD 8.2).
- `state_mirror_unexpected_delete_total` — files gone from `emptyDir` but still
  present in the backend, detected at full scan **without** an observed delete
  (unobserved drift, HLD 5.3.7/5.3.9). The backend object is kept (it wins on
  ambiguity; the next restore re-materializes the file); this counter only makes
  the drift visible. Counted once per drift onset, not per scan.
- `state_mirror_snapshot_duration_seconds{db="..."}` — wall-clock of the last
  SQLite online-backup snapshot per DB (basename label), for snapshot-duration
  headroom under load (HLD 5.3.4 / Phase 5 / R2).
- `state_mirror_backend_errors_total{reason="..."}` — backend op errors by
  classified reason. The label set spans both backends: Redis reasons (`oom`,
  `noreplicas`, `noauth`, `noperm`, `misconf`, `readonly`, `loading`,
  `response`, `local_io`) and ConfigMap reasons (`forbidden`, `notfound`,
  `conflict`, `toolarge`, `invalid`, `server`), plus shared `conn`, `timeout`,
  `other`. This distinguishes "alive but can't mirror" causes — e.g. missing
  RBAC (`forbidden`) on ConfigMap, or an OOM that a Sentinel failover would
  **not** fix (HLD 8.6.2).

State sharing (classifier `schemaVersion: 2`) and classifier reload add:

- `state_mirror_publisher_epoch`, `state_mirror_publisher_fenced`,
  `state_mirror_export_revision{export="..."}` — the publisher of an owner.
- `state_mirror_claim_conflict{export="..."}` — 1 while another owner holds a
  shared path of this export, so the export is not published.
- `state_mirror_claim_rejections_total` — ownership claims that were rejected.
- `state_mirror_import_unowned{import="..."}` — 1 while no owner has claimed
  the export of this import.
- `state_mirror_classifier_reloads_total`,
  `state_mirror_classifier_reload_failures_total` — classifier changes applied
  and refused while running.
- `state_mirror_classifier_reload_failed` — 1 while the classifier file on
  disk was refused and is not the classifier in use.
- `state_mirror_legacy_migration_pending` — number of exports that restore
  still reads from the keys of the `entries` classifier (see "Migration from an
  `entries` classifier"). 0 once the migration is complete.
- `state_mirror_legacy_uncovered_keys` — stored objects of the old layout that no
  export takes over (see "Inventory of the old keys"). UFM owner only.

Imports add one series per import (label `import`). No label carries a file
path, a message or a revision:

- `state_mirror_import_required` — 1 if the classifier marks the import as
  required.
- `state_mirror_import_synced` — 1 once, since the sidecar started, the whole
  view was compared with a complete manifest and equals it. This is what
  readiness waits for; it does not go back to 0.
- `state_mirror_import_complete` — 1 if the manifest that was applied last is
  complete. 0 means the owner could not publish one of its files.
- `state_mirror_import_failing` — 1 if the last check failed.
- `state_mirror_import_applied_epoch`, `state_mirror_import_applied_revision`
  — the manifest that was applied last. Compare the revision with the owner's
  `state_mirror_export_revision`.
- `state_mirror_import_lag_seconds` — seconds since the last check that
  succeeded, or since the import started if none did. About one poll interval
  when all is well. A check succeeds when it finds the manifest that was
  applied last, or when it ran the pass. A full check that failed is repeated
  at every poll until it succeeds, so a poll cannot succeed while the view is
  known to differ from its manifest, and the lag keeps growing.
- Three times, as Unix seconds (0 if never):
  `state_mirror_import_last_check_timestamp_seconds` (last check that
  succeeded), `state_mirror_import_last_applied_timestamp_seconds` (last time a
  newer manifest was applied; old for an export that does not change, which is
  normal) and `state_mirror_import_last_verified_timestamp_seconds` (last time
  every file of the view was compared with the manifest).
- `state_mirror_import_failures_total{reason="..."}` — failed checks by
  reason: the reasons of "Imports" plus `stale_manifest` and `internal`.
- `state_mirror_import_full_check_failures_total` — full checks that failed.
- `state_mirror_import_passes_total`,
  `state_mirror_import_unchanged_checks_total` — checks that compared the view
  with the manifest, and polls that found the manifest unchanged and read
  nothing else.
- `state_mirror_import_files_total{result="written"|"unchanged"|"removed"}` —
  what the passes did. `unchanged` counts the files that already had the
  content the manifest lists and were not written again.

Notification metrics use the `import` label. Only the enabled gauge is
present for an import with its hook disabled.

| Metric | Meaning |
| --- | --- |
| `state_mirror_import_notify_enabled` | 1 when the hook is enabled |
| `state_mirror_import_notify_pending` | 1 while applying changes, holding a call or waiting for delivery |
| `state_mirror_import_notify_held` | 1 while waiting for a successful pass on a complete manifest |
| `state_mirror_import_notify_pending_since_timestamp_seconds` | Unix time of the oldest pending change, retained across container restarts. Zero when clear or applying from clear |
| `state_mirror_import_notify_attempts_total` | Delivery attempts, including connection failures |
| `state_mirror_import_notify_failures_total` | Failed attempts by `reason` (`connect`, `timeout`, `status`, `redirect`, `protocol` or `internal`) |
| `state_mirror_import_notify_consecutive_failures` | Current run of failed attempts |
| `state_mirror_import_notify_record_failures_total` | Failed writes of the notification record or startup marker |

And for the sidecar as a whole:

- `state_mirror_imports_ready` — 1 once every required import was in sync
  (the import part of `/ready`).
- `state_mirror_import_loop_last_run_timestamp_seconds` — when the import
  loop last went through its imports. It stops moving if the loop is stuck;
  the lag of every import grows then as well.
- `state_mirror_import_events_enabled`, `state_mirror_import_events_connected`
  — whether the sidecar listens for manifest changes, and whether that
  connection is up. Not connected is not a failure of the imports: the poll
  finds the changes.
- `state_mirror_import_events_connects_total`,
  `state_mirror_import_events_received_total`,
  `state_mirror_import_events_failures_total` — connections made (each is
  followed by a full check), announcements that matched an import, and
  connections that failed.

The Helm chart ships an optional `ServiceMonitor` + `PrometheusRule`
(`stateMirror.metrics.*`) that alert on these.

### PrometheusRule Contract

StateMirror owns the alert contract in
[`deploy/state-mirror-prometheusrule.yaml`](deploy/state-mirror-prometheusrule.yaml).
Consumer charts should package or template that rule with their own
namespace/labels. The contract includes `StateMirrorConfigMapTooLarge`, which
alerts on:

```promql
increase(state_mirror_backend_errors_total{reason="toolarge"}[5m]) > 0
```

This alert covers ConfigMap backend object-size failures where StateMirror is
still running, but newer snapshots are not durable.

The following alerts cover imports and notification delivery.

| Alert | Expression | For | Severity |
| --- | --- | --- | --- |
| `StateMirrorRequiredImportNotSynced` | `state_mirror_import_required == 1 and state_mirror_import_synced == 0` | 5m | critical |
| `StateMirrorImportLagging` | `state_mirror_import_lag_seconds > 120` | 2m | warning |
| `StateMirrorImportNotifyFailing` | `state_mirror_import_notify_consecutive_failures >= 5` | 5m | warning |
| `StateMirrorImportNotifyHeld` | `state_mirror_import_notify_held == 1` | 10m | warning |
| `StateMirrorImportNotifyStuck` | Pending with a positive timestamp older than 840 seconds, no hold and zero consecutive failures | 1m | warning |

The stuck alert normally fires just after 15 minutes, depending on the
evaluation interval. Time spent on hold counts toward the age. After a
long hold ends, delivery has one more minute before this alert can fire.
A hold pauses retries and preserves earlier consecutive failures. The
held and failing warnings can overlap if the endpoint already failed
five times before the hold.

`StateMirrorImportLagging` fires about 4 minutes after the last check that
succeeded: 120 seconds until the lag passes the threshold, and 2 minutes more
of `for`. It does not make the pod unready. The rules only see the sidecars
whose `/metrics` Prometheus scrapes: a chart that runs a subscribing sidecar
(a plugin) needs a `ServiceMonitor` or `PodMonitor` for it.

## Classifier reload

The sidecar reads its classifier file every `STATE_MIRROR_RELOAD_CHECK_SECONDS`
and applies a changed file without a restart. The classifier has to be mounted
as a directory: a ConfigMap mounted with `subPath` is never updated.

- A path that was added is watched and mirrored from the next scan.
- A path that was removed is no longer mirrored and leaves its export
  manifest. **The object already stored in the backend is kept.**
- A file that is not a valid classifier is refused. The sidecar keeps the
  classifier in use, logs the error once, sets
  `state_mirror_classifier_reload_failed` to 1 and stays ready. The pod will not
  start with that file after its next restart, so the
  `StateMirrorClassifierReloadFailed` alert is critical.
- A change of `schemaVersion`, `deploymentId` or `owner`, and a change whose
  ownership claim is rejected, is refused in the same way.

## Classifier format (`schemaVersion: 2`)

A version 2 classifier names an owner, the files it publishes (`exports`) and
the exports of other owners it reads (`imports`). An unknown field is an error
unless its name starts with `x-`.

```yaml
schemaVersion: 2
deploymentId: cw-fabric-a-ufm-1     # the same in every pod of one deployment
owner: plugin:port-warden           # or: ufm
exports:
  - name: config                    # short form: one file or one directory
    source: /config
    handler: directory
    recursive: true
imports:
  - name: opensm-config
    from: ufm/opensm                # <owner>/<export>
    destination: /opt/ufm/files/conf/opensm
    include: [opensm.conf]
    required: true
    fileMode: "0644"
```

Several files under one export name use `root` and `members` in place of
`source`:

```yaml
exports:
  - name: opensm
    root: /opt/ufm/files/conf/opensm
    members:
      - {path: opensm.conf, handler: blob}
      - {path: guid2lid, handler: atomic_blob}
```

Complete files are in `examples/classifier-v2-*.yaml`.

Top level:

| Field | Required | Meaning |
|-------|----------|---------|
| `schemaVersion` | yes | `2`. |
| `deploymentId` | yes | Names the deployment; part of every backend key. Lowercase letters, digits and `-`, 1 to 48 characters. Two pods share files only when it is equal. |
| `owner` | yes | `ufm` or `plugin:<name>`, as in logs, metadata and the ownership index. |
| `exports` | one of the two | Files this owner publishes. |
| `imports` | one of the two | Exports of other owners copied into local views. |

An export:

| Field | Required | Meaning |
|-------|----------|---------|
| `name` | yes | Name of the export. `state-mirror` is reserved. |
| `source` | short form | Absolute path of the one file or directory. Takes the member fields below, except `path`, on the export itself. |
| `root` | long form | Absolute directory that the member paths are relative to. |
| `members` | long form | Non-empty list of members. |
| `sharedRoot` | no | The path under `/opt/ufm/files` that the root stands for, used for the ownership claim. Default: the root itself when it is under `/opt/ufm/files`; for a plugin, `/config` and `/data` stand for `/opt/ufm/files/conf/plugins/<name>` and `/opt/ufm/files/data/plugins/<name>`. |

A member:

| Field | Default | Meaning |
|-------|---------|---------|
| `path` | required | Path relative to the root; `.` is the root itself. |
| `handler` | required | `blob`, `atomic_blob`, `directory` or `sqlite`. |
| `recursive` | `false` | For a directory: also the files of its subdirectories. |
| `key` | the path | Text of the backend key below the export prefix. Set it to rename `path` and keep the stored state. |
| `rateLimitMs` | `100` | Shortest time between two publications of the file. |
| `pollIntervalMs` | `200` | For `sqlite`: how often the database is checked for a change. |
| `snapshotMethod` | _(none)_ | For `sqlite`: how the snapshot is taken, for example `online_backup`. |
| `baseline` | `skip` | What a first install starts with: `skip`, `empty` or `image`. |
| `baselinePath` | _(none)_ | The file to copy when `baseline` is `image`. |
| `legacyKey` | _(none)_ | The key the path had in an `entries` classifier (see the migration section). |

An import:

| Field | Default | Meaning |
|-------|---------|---------|
| `name` | required | Name of the import in this classifier. |
| `from` | required | `<owner>/<export>`, for example `ufm/opensm` or `plugin:ndt/config`. Not this classifier's own owner. |
| `destination` | required | Absolute directory of the local view. It must be inside a directory of `STATE_MIRROR_VIEW_ROOTS`, which the chart sets to the volumes mounted for imports. |
| `include` | every file | Which files of the export to copy, as paths relative to the export root. |
| `required` | `false` | Whether the pod is ready only when this import has an owner. |
| `fileMode` | the published mode | Permission bits of the copied files, as a quoted octal string such as `"0644"`. |
| `notify` | disabled | Optional [import notification](#import-notifications) for a local receiver. |

The member fields are the fields of an `entries` classifier under these names:

| `entries` classifier | Version 2 member |
|----------------------|------------------|
| `path` (absolute) | `path` (relative to `root`), or `source` |
| `handler`, `recursive`, `baseline` | the same |
| `redis_key`, `redis_key_prefix` | `key` (optional; the deployment, owner and export are added by the engine) |
| `rate_limit_ms` | `rateLimitMs` |
| `poll_interval_ms` | `pollIntervalMs` |
| `snapshot_method` | `snapshotMethod` |
| `baseline_path` | `baselinePath` |

## File ownership (classifier `schemaVersion: 2`)

Before a sidecar publishes an export it writes a claim for it into the index of
the deployment, `ufm:<deploymentId>:state-mirror:index`. A claim is made on the
shared path of each file (its path in the UFM files tree, from `sharedRoot`).
Two claims conflict when their shared paths are equal or one is inside the
other's directory.

- Between two plugins the first claim wins. UFM's claim has priority over a
  plugin's.
- A rejected export is not published. At startup the sidecar is then not ready
  and retries; the other exports are published. What the export had stored is
  kept, files outside the conflict included: its manifest is marked `withheld`
  and is published again when the claim is accepted.
- The claim belongs to `STATE_MIRROR_CLAIMANT`, so a pod restart, an upgrade,
  or disable and enable keeps it. A second install with the same owner name is
  rejected.
- A sidecar that runs without `STATE_MIRROR_CLAIMANT` claims as
  `unset/<owner>`. When the variable is set later, the new pod takes those
  records over and logs it, so setting the variable needs no manual step. The
  other changes of the value do not carry the claim over: removing the variable
  again, or changing it from one name to another, leaves the old claim in the
  index and the new pod is rejected and not ready. Release the old claim to
  let it in.
- A claim is released only on purpose, and releasing it does not delete data:

```bash
python -m state_mirror.index --deployment-id <id> show
python -m state_mirror.index --deployment-id <id> release --owner plugin:<name>
```

### Files of an export

- A member is read and written inside its export root only. Its path is
  resolved each time the file is opened; when a symlink at the path or at one
  of its parents leads out of the root, the mirror pass of that member fails
  and restore fails closed. A symlink that stays inside the root is followed.
  A directory member never follows a symlink below its own directory.
- A file whose name ends with `:meta` is not mirrored, and an error is logged:
  its key would be the metadata key of the file without that suffix. A file
  named `meta` is mirrored as any other.
- An import's `fileMode` is a quoted octal string of 3 or 4 digits, such as
  `"0644"`. A number is refused, because YAML reads an unquoted `644` as the
  decimal 644, which is the mode `1204`.
- An import cannot name the export `state-mirror`: the name is reserved, so no
  owner can publish it.

## Imports (classifier `schemaVersion: 2`)

A sidecar with a version 2 classifier keeps the `destination` of each import
equal to the export of the other owner. It does so by repeating one pass,
`state_mirror.subscriber.import_once`, as described under "The import loop"
below. One pass:

1. Verify the export manifest and its list of member handlers. A SQLite member
   blocks the entire import with reason `config`, including filtered views and
   cached revisions. An older manifest without handler information also blocks
   import. Upgrade publishers first and wait for a successful full scan before
   upgrading subscribers. Restrict backend credentials separately to control
   direct reads.
2. Fetch every file whose content differs from the local copy and verify it.
   Accepted bodies are written to a staging directory.
3. Rename the staged files into the destination, with the mode the owner
   recorded (or the import's `fileMode`).
4. Remove the files of the destination that the manifest does not list, and
   the directories that have nothing in them after that. The destination
   itself stays, also when the export has no files.

Steps 3 and 4 run only when step 2 succeeded for every file. If one file is
missing or does not match, nothing in the destination changes and the pass
fails with one of these reasons:

| Reason | Meaning |
| --- | --- |
| `config` | The import cannot run as configured (missing deployment ID, wrong destination, missing or disallowed export handlers). |
| `not_published` | The owner has no manifest for the export, or only the one of its first start (revision 0, see below). |
| `manifest` | The manifest is corrupt, of a newer schema, of another owner or export, or points at a key of another owner. |
| `path` | The manifest lists a path that is absolute, contains `.` or `..`, or is both a file and a directory. Checked for every path, also one `include` leaves out, before anything is written. |
| `body_missing` | A listed file has no body in the backend. |
| `body_mismatch` | A body is not the file the manifest lists: wrong `schema_version`, deployment, owner, export or path, bytes that disagree with the body's own metadata, or other content that is not newer than the manifest. |
| `publish_in_flight` | A valid body of this owner has other content and was written for a later revision (or by a later epoch) than the manifest that was read. The owner writes bodies first and the manifest after them, so this normally ends with its next manifest write; it is logged at INFO. One pass cannot tell it from a publisher that stopped between the two writes: the caller sees that when the passes keep failing this way. |
| `incomplete` | The manifest is incomplete (see below) and lists a file where the view has a directory, or a file below a path where the view has a file. Applying it would remove what is there. |
| `backend` | The backend could not be read. |
| `local` | A local file operation failed. |

**When a body is accepted.** Its metadata has `schema_version` 2 and names the
same deployment, owner, export and path; the hash and size computed from the
bytes equal both the body's metadata and the manifest entry. The revision in
the metadata is not compared: a file that is written again with the same
content carries a later one. Objects of an `entries` classifier are never
read: they have no owner metadata and are not under the owner's keys.

**Revision 0.** The manifest a publisher writes at its first start has revision
0 and no files, because the owner has not scanned them yet. A subscriber does
not apply it: an existing view stays as it is and the pass fails with
`not_published`. After its first scan without a failure the publisher writes
revision 1 for every export, also for one without files.

**Incomplete manifests.** Every manifest carries `complete`: whether the
owner's last full scan of the export published every file. It is `false` when
a file could not be read locally, when the backend refused one (too large for
a ConfigMap, for example), when a write failed, and between a classifier
reload that changed a member and the scan that follows it. The manifest then
lists only what was published, and a file it leaves out may still exist at
the owner. A manifest without the field counts as incomplete.

A subscriber adds and updates the files of an incomplete manifest and removes
nothing: not a file the list leaves out, not a file `include` no longer
selects, not a stray file, not an empty directory. It also does not put a
file where the view has a directory, or the reverse, because that removes
what was there: such a pass fails with `incomplete` and changes nothing. The
result of the pass says it was incomplete, so
that an import is not taken as done on such a manifest. The next complete
manifest removes what has to go. As long as the owner has a file it cannot
publish, its manifest stays incomplete and deletions at the owner do not reach
the views; the owner's own failure metrics show the cause. Only a complete
manifest with an empty file list means the export is empty and empties the
view.

**What the view guarantees.**

- Every selected file is verified before anything in the view changes.
- Each file is replaced by one rename: a reader sees the old or the new content
  of a file, never a part of it. A file whose content is already equal is not
  rewritten.
- A file the manifest no longer lists is removed after the new and changed
  files are in place. The exception is a path that changes between file and
  directory: what was there is removed just before its replacement is renamed
  into place.
- Files are renamed one after the other, so for a moment the view holds files
  of two manifest revisions.
- A local file system failure during steps 3 and 4 can leave the view partly
  updated. Nothing is rolled back; the next pass that succeeds makes the view
  equal to the manifest.
- Directories are not synced to disk. A view is a copy that the next pass
  rebuilds from the backend, so a crash loses nothing that cannot be fetched
  again.
- Nothing below the view root is reached through a symbolic link.

**`include`.** With no patterns every file of the export is copied. A pattern
selects a path when it equals it, when it matches it as a shell pattern, or
when it names a directory above it. Matching is case sensitive, and `*` also
matches `/`:

| Pattern | Selects | Does not select |
| --- | --- | --- |
| `a.conf` | `a.conf` | `sub/a.conf` |
| `*.conf` | `a.conf`, `sub/a.conf` | `a.conf.bak` |
| `tree/*` | `tree/x`, `tree/sub/a.conf` | `tree2/x` |
| `tree` or `tree/` | `tree/x`, `tree/sub/a.conf` | `tree2/x` |

A file of the destination that `include` does not select is removed, like a
file the manifest does not list.

**Layout.** The staging directory is
`<view root>/.state-mirror/staging/<import name>`. It is on the same file
system as the destination, so each rename is atomic, and outside it, so the
application never sees a partly written file. The charts have to follow this
layout, and the classifier is rejected when it is loaded or reloaded if it
does not:

- a view root is a volume the sidecar mounts, for example `/views`;
- the `destination` of an import is a directory below it, for example
  `/views/opensm`. A destination that is a view root itself, or that is inside
  `<view root>/.state-mirror`, is refused;
- the application mounts only that directory (a `subPath` of the volume),
  read-only, wherever it expects the files.

**File modes.** A file gets the mode the owner recorded, unless the import sets
`fileMode`. The application must be able to read the files the sidecar wrote:
when it runs as another user and the owner's files are not readable by
everyone (for example `0600`), set `fileMode`, or run both containers with the
same user or group.

### Import notifications

Set `notify.enabled: true` on an import to ask the application in the same pod
to reload its view. See the [example classifier](examples/classifier-v2-notify.yaml).
With no enabled hooks the sidecar creates no notification worker, startup
marker or notification directory.

| Field under `notify` | Default | Accepted values |
| --- | --- | --- |
| `enabled` | `false` | Boolean |
| `url` | Required when enabled | `http://127.0.0.1:8080/reload` or `http://localhost:8080/reload`, with any port from 1 to 65535 and an optional path and query |
| `method` | `POST` | Only `POST` |
| `events` | `[create, update, delete]` | A subset of those events, nonempty when enabled |
| `notifyOnInitialSync` | `false` | Set to `true` to include the initial copy |
| `debounceMilliseconds` | `500` | Integer from 1 to 60000 |
| `timeoutSeconds` | `5` | Integer from 1 to 60 for the entire attempt |
| `failurePolicy` | `report` | Only `report`. Delivery failures leave the view, checkpoint and health probes independent of the receiver |

**Receiver contract.** Read the view again when the POST arrives. The request
has an empty body and carries no file names, revision or credentials. The URL
must use printable ASCII without whitespace, user information, `@`, backslashes
or fragments. Percent-encode non-ASCII characters in the path or query. The
sidecar connects directly to IPv4 loopback. For `localhost` it also tries
`::1` if IPv4 refuses the connection. Both attempts share one deadline.

Return an HTTP/1.0 or HTTP/1.1 2xx status line within 4096 bytes to acknowledge.
The sidecar checks only the first status line and never follows redirects.
A 2xx acknowledges the request. Only the receiver knows whether the application
reloaded successfully. **Receivers must accept repeated calls.** For example,
a response can time out after a successful reload.

**Validate related files before switching.** Each file is replaced separately.
A complete manifest can contain a new certificate and the old private key
when the owner publishes the two files in successive revisions. Keep the
working pair if the files do not match. With the default events, a change
to the second file triggers another call. Debounce can combine changes but
cannot make a set of files atomic.

**When delivery happens.** One pass can trigger a single call for several
matching changes. Repairing locally changed content counts as an update.
Checks that only correct modes or find identical files leave the hook alone.
A failed pass that changed files, or an incomplete manifest with changes,
holds pending work until a successful pass on a complete manifest, even if
the latter changes nothing. A checkpoint write failure after a successful
pass does not delay delivery. A request already in flight can overlap a
later update. Its acknowledgement cannot clear a newer matching change.

The sidecar waits one debounce interval after the last trigger, capped at
ten intervals from the first pending trigger. Retries use exponential
backoff starting at one second with 20% jitter and a 60-second cap. Both
backoff and debounce must expire before dispatch. One worker serves eligible
imports in round-robin order. Each can wait for one attempt from each other
eligible import plus scheduling time. There is no fixed delivery deadline.
Disabling the hook or removing the import drops pending work. A URL change
keeps pending work and sends the next attempt to the new endpoint.

**First sync and restart.** Before reporting ready for the first time, the
sidecar marks each view root with `.state-mirror/started`. By default a pass
ending before the marker sends nothing. A pass ending afterwards can notify
even if it began earlier. A receiver that starts late can rely on retries
for initial notifications when enabled.

The sidecar records pending work in `.state-mirror/notify/<import>.json`
on the view volume before changing content. On a container restart with a
marker it holds any recovered work until a full check succeeds on a complete
manifest. An interrupted pass may trigger a repeat because its event types
are unknown. Without a marker it discards old records, including opt-in
initial calls. Replacing the pod creates a fresh volume.

If writing the marker fails, readiness proceeds with an in-memory latch.
After a restart, changes before the next ready transition can then count
as initial. If a record write fails, delivery continues from memory. A
crash during that pass without an older record can lose the earlier changes
for notification purposes. Only matching changes made on a later pass will
then trigger delivery.

### The import loop

The imports run in their own thread (`state_mirror.subscriber_loop`), apart
from the publishing loop, so a slow read for an import does not delay
publishing.

- **Poll**, every `STATE_MIRROR_IMPORT_POLL_SECONDS` (default 2): read the
  owner's manifest. If it is the manifest that was applied last, nothing else
  is read. If it is newer, the pass runs. If it is older, it is refused.
  The poll keeps running while the event connection is up: an event wakes the
  loop early, but does not replace the poll, because a missed event would
  otherwise go unnoticed until the full check. Each poll reads one manifest per
  import, so the read rate on the backend is about
  `imports / STATE_MIRROR_IMPORT_POLL_SECONDS` per second, before the reads that
  events and retries add. With the default, 40 imports make about 20 ConfigMap
  GETs per second, even when nothing changes. Raise the interval to lower the
  cost. The interval also bounds how long a missed event goes unnoticed: the
  loop waits one interval after each check, so the delay is up to one interval
  plus the time the check itself takes.
- **Full check**, every `STATE_MIRROR_IMPORT_RECONCILE_SECONDS` (default 60):
  run the pass whatever the manifest says. The pass compares every file of the
  view with the manifest by content, so a file that was changed or removed by
  hand is repaired. The first check after a start is a full check. A full
  check that failed is repeated at the next poll: a poll that finds the
  manifest unchanged does not stand in for it.
- **A file that is already right is not touched.** The pass compares each
  local file with the manifest entry by content. A file with the listed
  content is not written again: its inode and modification time stay, and a
  file watcher on the view sees nothing. A wrong mode alone is set without
  writing the file. No directory and no checkpoint is written either. The
  loop counts, per import, files left `unchanged`, files `written` and files
  `removed`, and the polls that did not need a pass at all.
- Backend failures before placement leave the view intact. A local failure
  during placement can leave a partial update. The next pass reconciles it.
  A failure is logged when it starts or changes and again at recovery.
- **Publication in flight**: the check is repeated at once, up to 3 times with
  0.2 seconds between. If it still fails after 5 polls in a row, a warning says
  that the publisher may have stopped between writing a file and its manifest.
- A classifier reload switches the loop to the new imports. An import that did
  not change keeps its state; a new or changed one starts with a full check.
  The files of an import that was removed stay in its view.

**Events.** A change reaches a view sooner than the next poll when the backend
announces it. An event carries no state. It only brings the next check of the
import forward, and that check reads the manifest as every other check does,
so a lost, repeated or unrelated event cannot make a view wrong.

- On ConfigMaps the sidecar watches the manifest objects of its deployment
  (labels `state-mirror.nvidia.com/deployment` and
  `state-mirror.nvidia.com/kind=manifest`). This needs the `watch` verb on
  ConfigMaps. The API server ends a watch after 5 minutes and the sidecar
  starts the next one, which also ends a connection that died silently.
- On Redis/Valkey the owner announces a manifest on the channel
  `ufm:<deploymentId>:owner:<owner>:state-mirror:events`, by the same script
  that writes the manifest, so an announcement is never ahead of what is
  stored. The message is `{"export", "epoch", "revision"}`; only `export` is
  used. A write succeeds also when its announcement is refused. The sidecar
  subscribes to the channel of every owner it imports from, on a connection
  of its own (through Sentinel when it is configured), and pings it every 10
  seconds; no answer in 10 seconds ends the connection. redis-py makes a lost
  subscription again by itself and says nothing; the sidecar treats that as a
  lost connection too. With ACLs the sidecar needs permission for the
  channels (`&ufm:<deploymentId>:owner:*`).
- Events can be missed while there is no connection. So the sidecar connects
  first and runs a full check of every import after it, in that order, and
  does the same every time the connection is made again (also after "resource
  version too old", HTTP 410).
- The poll keeps running. When events are switched off
  (`STATE_MIRROR_IMPORT_EVENTS=off`), not permitted (HTTP 403 for a watch, an
  ACL error for a channel) or failing, a
  change is found within the poll interval. This is logged once, not on every
  attempt. A connection that failed is tried again after 1 second, doubling
  up to 30; one that is not permitted is tried again every 5 minutes.

### Readiness and imports

At startup the sidecar reports not ready (`/ready` returns 503) until every
import with `required: true` is **in sync**: since this process started, a
pass compared every file of the view with a complete manifest and left the
view equal to it. An import without `required` never holds readiness.

| Situation | `/healthz` | `/ready` |
| --- | --- | --- |
| A required import has not been in sync yet (not published, backend unreachable, a body missing) | 200 | 503 |
| A required import has only an incomplete manifest. Its files are in the view | 200 | 503 |
| After a sidecar restart the checkpoint is there, but the view could not be compared and repaired yet | 200 | 503 |
| A required import has no claimed owner at startup, even with a saved manifest | 200 | 503 |
| Every required import is in sync and has a claimed owner | 200 | 200 |
| An owner releases its claim after startup and successful sync | 200 | 200 |
| An optional import is missing or failing | 200 | 200 |
| After the first sync: the backend fails, an import lags, or its manifest becomes incomplete | 200 | 200 |
| The publisher of this sidecar is fenced, also after it was ready | 200 | 503 |
| A classifier reload was refused | 200 | as before |
| A classifier reload added or changed a required import, after the first sync | 200 | 200 |

The gate latches, like the rest of startup readiness: once every required
import was in sync, an import that fails later does not take the pod out of
service. The view keeps its last good copy, the loop keeps trying, and the
failure and the lag are in the import metrics and their alerts. The same
holds for a required import that a reload adds to a running sidecar: it does
not withdraw readiness, and it is reported as not in sync until it is. (A
reload that would add a required import nobody owns is refused, see "File
ownership".)

If an owner releases its claim after startup and sync, the importer keeps
its last good view and stays ready. The next claim check logs a warning and
sets `state_mirror_import_unowned` to 1. Before restarting the importer,
restore the claim or remove the required import from its configuration.

A checkpoint does not count as in sync. It says which manifest was applied
before the restart, not what is in the view now, so the first check after a
start always compares every file. If that check fails, every following check
is a full one until one succeeds.

`/ready` is the sidecar's own. Whether the application waits for it before
it reads a view is decided by the chart that runs both containers.

**Deletion and restore.** A file leaves a view only when a verified, complete
manifest does not list it. Nothing else removes a file: not a backend that
cannot be read or refuses the read, not a missing manifest or body, not an
older manifest, not an event. A delete at the owner reaches the view with the
owner's next manifest, by an event or at the next poll, and a file that comes
back at the owner comes back in the view the same way, with its directory.

When a path at the owner changes from a file to a directory or back, the
owner's manifest lists the new kind only, and a complete manifest makes the
view follow.

**Checkpoint.** The (epoch, revision) of the manifest that was applied last is
kept per import in `<view root>/.state-mirror/checkpoint/<import name>.json`,
on the volume of the view it describes. A restarted sidecar container finds
the view and its checkpoint; a new pod starts with neither. A checkpoint that
cannot be read, or that belongs to another owner, export or destination,
counts as none: the next pass compares every file, which is always safe.

A manifest with a lower (epoch, revision) than the checkpoint is not applied
at once, not by a full check either: it may come from an old copy of the owner
that has not stopped yet. The import reports `stale_manifest` and the view
keeps its last good copy. When the manifest is still older after
`STATE_MIRROR_IMPORT_STALE_RESET_SECONDS` (default 300), the owner's state in
the backend was lost and the owner started again from a low number (the
backend was flushed, or the owner was installed again). The import then starts
over from that manifest, as on its first check, and the checkpoint moves back
to it.

## Migration from an `entries` classifier

An install that ran with an `entries` classifier has its state under the keys
that classifier named (for example `ufm:opensm:opensm.conf`). A version 2
classifier stores the same file under `ufm:<deploymentId>:owner:<owner>:<export>:<key>`.
To move an existing install, each member names its old key:

```yaml
exports:
  - name: opensm
    root: /opt/ufm/files/conf/opensm
    members:
      - {path: opensm.conf, handler: blob, legacyKey: "ufm:opensm:opensm.conf"}
  - name: plugins
    source: /opt/ufm/files/conf/plugins
    handler: directory
    recursive: true
    legacyKey: "ufm:cfg:plugins:"   # for a directory: the old key prefix
```

- **Restore** reads the old key of a member while its export is not migrated.
  A body that already exists under the new key wins over the old one, also
  when the export manifest does not list it yet; for a directory the old
  children are restored first and the new children on top.
- **The sidecar** then publishes every file under the new keys, as on any
  start. After the first full scan in which every write succeeded it records
  `legacy_migrated: true` in the export manifest. From then on restore reads
  only the new keys, so a file deleted later does not come back.
- **The old keys are never written or deleted.** A release that is rolled back
  to the `entries` classifier restores from them and gets the state as it was
  at the upgrade. Changes made after the upgrade are not in the old keys.
  Removing the old keys is a manual step, to be done when a rollback is no
  longer wanted.
- A run that stops at any point can be started again: until the mark is
  written the old keys still hold the complete state.
- One limit: if the pod stops before the mark is written, a file that was
  deleted in that short time comes back from its old key at the next start.
- An export with `legacyKey` that is added by a classifier reload is not
  marked migrated by the running pod, because its old keys were not restored
  into that pod. `state_mirror_legacy_migration_pending` stays above 0 until
  the next pod start, which restores from the old keys and completes the
  migration.
  The manifest records the old keys that restore read at the pod start
  (`restored_keys`). A sidecar that starts again in the same pod, where restore
  does not run, goes by that record and still does not publish the file.
- A directory that the `entries` classifier stored recursively needs
  `recursive: true` on its member. Without it the files in subdirectories are
  restored from the old key but never published, the migration of the export
  stays pending, and the sidecar logs a warning that names them.
- `state_mirror_legacy_migration_pending` counts an export until the manifest
  with its mark is stored.
- `legacyKey` can stay in the classifier after the migration and can be removed
  in a later release; the mark is kept in the manifest.
- A member without `legacyKey` is never read from an old key, and a new install
  has nothing under the old keys, so the same classifier serves both.

## Configuration (environment)

| Variable | Default | Meaning |
|----------|---------|---------|
| `CLASSIFIER_PATH` | `/etc/state_mirror/state_mirror.yaml` | Classifier file. |
| `UFM_VERSION` | `unknown` | Stamped into metadata. |
| `STATE_MIRROR_METRICS_PORT` | `9180` | HTTP port. |
| `STATE_MIRROR_MAX_QUEUE` | `100000` | Max observed-delete queue; drop-oldest on overflow (dropped deletes fall back to backend-wins, D2/HLD 8.2). |
| `STATE_MIRROR_ALLOW_POLL_ONLY` | `false` | Internal unsupported escape hatch: permit readiness without watchdog after a clean reconcile; emits warnings and metrics. |
| `STATE_MIRROR_RELOAD_CHECK_SECONDS` | `5` | How often the classifier file is read to find a change. |
| `STATE_MIRROR_CLAIMANT` | `unset/<owner>` | Who holds this sidecar's ownership claims: `<namespace>/<Helm release>/<workload>`. Must be the same after a pod restart and different for a second install. |
| `STATE_MIRROR_SHUTDOWN_SECONDS` | `28` | Positive timeout in seconds from SIGTERM through final publication and cleanup. The plugin chart sets it to the pod grace period minus two seconds. |
| `STATE_MIRROR_DELETE_GRACE_SECONDS` | `10` | Time between a file leaving its export manifest and the delete of its stored body. |
| `STATE_MIRROR_IMPORT_POLL_SECONDS` | `2` | How often the manifest of each import is read to find a change. |
| `STATE_MIRROR_IMPORT_RECONCILE_SECONDS` | `60` | How often every file of each view is compared with its manifest. |
| `STATE_MIRROR_IMPORT_STALE_RESET_SECONDS` | `300` | How long a manifest older than the one applied is refused before the import starts over from it (the owner's backend state was lost). |
| `STATE_MIRROR_IMPORT_EVENTS` | `auto` | `auto`: hear of a new manifest from the backend, sooner than the poll. `off`: poll only. |
| `POD_UID` | `$HOSTNAME` | Written to the publisher record, to tell which pod holds the epoch. |
| `STATE_MIRROR_VIEW_ROOTS` | _(none)_ | Directories an import may write its view below, separated by `:`. The chart sets it to the volumes it mounts for imports. Without it every import is refused. |
| `STATE_MIRROR_RESTORE_OWNERS` | _(none)_ | Restore only. Comma-separated `uid:gid` pairs that restore may assign to a new file or directory. Without it any valid owner is accepted. See "File mode and owner on restore". |
| `STATE_MIRROR_MIGRATION_REPORT_CONFIGMAP` | _(none)_ | UFM, version 2 classifier. Name of the ConfigMap that gets the inventory of the old keys (`report.json`). See "Inventory of the old keys". |
| `STATE_MIRROR_FAIL_ON_UNCOVERED_LEGACY_KEYS` | `false` | Preflight and restore. Refuse to go on when an old key is not taken over by any export. |
| `STATE_MIRROR_CLAIMANT` | _(set by the chart)_ | Names the install. The deployment ID record is kept per claimant; see "Deployment ID record". |
| `STATE_MIRROR_DEPLOYMENT_ID` | _(none)_ | Default of `--deployment-id` for `python -m state_mirror.index`. |
| `STATE_MIRROR_BACKEND` | `configmap` | Install-wide storage backend: `configmap` (default, etcd-backed) or `redis` (BYO). Invalid values fail closed at startup. |
| `STATE_MIRROR_LOG_LEVEL` | `INFO` | Log level. |
| `STATE_MIRROR_LOG_TO_FILE` | `false` | Also log to `/opt/ufm/files/log/state_mirror.log` when explicitly enabled. |
| `STATE_MIRROR_LOG_DIR` | `/opt/ufm/files/log` | File log directory. |
| `REDIS_SENTINEL_HOSTS` | _(empty)_ | `host:port,...`; enables Sentinel discovery. |
| `REDIS_MASTER_NAME` | `ufm` | Sentinel master name. |
| `REDIS_HOST` / `REDIS_PORT` | `localhost` / `6379` | Direct (non-Sentinel) endpoint. |
| `REDIS_USERNAME`, `REDIS_PASSWORD` | _(none)_ | Auth of the Redis connection. Without a user name the default user is used. A per-owner ACL user needs the user name. |
| `REDIS_SENTINEL_USERNAME`, `REDIS_SENTINEL_PASSWORD` | _(none)_ | Auth of the Sentinel connection only (a separate account from the data connection). |
| `REDIS_USE_TLS`, `REDIS_CA_CERT` | `false` / _(none)_ | TLS. |
| `REDIS_SOCKET_TIMEOUT`, `REDIS_CONNECT_TIMEOUT` | `5.0` / `5.0` seconds | Read and connect timeouts for both the master and each Sentinel connection. Use positive, finite values with headroom for a complete attempt inside the 30-second liveness window. |

Sentinel discovery queries nodes sequentially. Each connection and command attempt
reports progress to the calling mirror loop before bounded I/O, preserving the
zero-retry policy. A discovery pass can therefore span multiple per-node timeouts
without a false liveness failure. Background import/event threads do not refresh
the mirror loop's heartbeat. Master and Sentinel credentials remain separate;
existing TLS settings are retained. When adjusting timeouts, leave headroom for
connection setup, authentication and command reads together inside the 30-second
liveness window. Increasing liveness probe delays is not the repair for an
unbounded Sentinel connection.

## Inventory of the old keys

Turning state sharing on moves UFM from an `entries` classifier to a version 2
classifier. A member takes an old key over through `legacyKey`. Any old key that
no member names stays where it is, is never deleted, and is not read by the new
release. The inventory lists every old key (`ufm:` keys that are not in the new
layout) and its fate:

- `taken over`: an export reads it through `legacyKey`;
- `not covered`: nothing reads it. For example `ufm:plugins/ndt/data.db`, when
  the new classifier does not list the plugin directory.

It runs in `upgrade preflight`, in `restore` and when the sidecar starts, for the
UFM owner only. It only reads. It is written to the log, to the gauge
`state_mirror_legacy_uncovered_keys` (number of stored objects not covered) and,
when `STATE_MIRROR_MIGRATION_REPORT_CONFIGMAP` is set, to `report.json` in that
ConfigMap. A report that cannot be written is logged and does not stop the start.

With `--fail-on-uncovered` (or `STATE_MIRROR_FAIL_ON_UNCOVERED_LEGACY_KEYS=true`)
preflight and restore stop when something is not covered.

**When `--fail-on-uncovered` stops the start.** The log and, when
`STATE_MIRROR_MIGRATION_REPORT_CONFIGMAP` is set, `report.json` list what is `not
covered`: single keys, or for keys below a directory the directory prefix with the
number of stored objects under it (two files `plugins/ndt/data.db` and
`plugins/ndt/second.ini` show as `ufm:plugins/ndt/`, 2 objects). For each one, either keep it or give it up:

- Keep it: set `legacyKey` on the UFM export member that should read it (the key
  itself, or for a directory the key prefix) and run preflight again. The key then
  shows as `taken over`.
- Give it up: StateMirror has no command that deletes a single old key. If every
  key that is left is obsolete, leave the flag out (and unset
  `STATE_MIRROR_FAIL_ON_UNCOVERED_LEGACY_KEYS`). The start goes on and the old
  keys stay in the storage, unread.

Run preflight again after the change: only keys you meant to leave out should
still be `not covered`.

## Deployment ID record

After a successful start the sidecar stores one record per claimant:
`ufm:state-mirror:identity:<hash of the claimant>`, holding the deployment ID and
the owner. A later preflight or restore that finds another deployment ID refuses
to go on, because the state kept under the old ID would no longer be read.
If a write fails, the sidecar logs the failure and retries on subsequent full
scans without holding readiness. The check requires a saved record.

- First start with sharing on: no record, nothing is compared.
- Same ID: nothing changes.
- Without `STATE_MIRROR_CLAIMANT` the check is skipped, as is the record.
- Two installs on one backend have different claimants, so they never collide.

If the ID change is intended:

```
python -m state_mirror.index identity --reset --claimant <claimant>
```

This removes the record only; no state is deleted, and the new ID does not
migrate the data kept under the old one.

When the restore or preflight init container is what refuses to go on, no sidecar
is running to execute the reset in. Run it from a one-off Job instead: the same
image, namespace, storage settings and credentials as the blocked workload, and
the same `STATE_MIRROR_CLAIMANT` (copy it from the rendered workload; the plugin
chart builds it as `<namespace>/<release>/<ufmFullname>-plugin-<k8s name>`). The
Job runs the command above once. Then retry the start: the record is gone, so the
new deployment ID is accepted and stored.

## File mode and owner on restore

For a version 2 export the sidecar records the `mode`, `uid` and `gid` of every
file in its metadata, and, for a directory member, the mode and owner of the
directories above the file (`dirs`). A change of mode or owner without a change
of content is published.

Restore applies them to a file or directory that **does not exist yet**:

- A new file gets the recorded mode. When restore runs as root it also gets the
  recorded owner. A new directory is handled the same way. This keeps a private
  file (for example `0600`, not root) from coming back readable by everyone and
  owned by root.
- A file that exists keeps the mode and owner on disk, as before.
- Metadata without the new fields (written by an older release, or by a
  classifier without an owner) behaves as before: `0644` for a file, `0755` for a
  directory, owned by the restore user.

The recorded values are not trusted. On the ConfigMap backend any StateMirror
account in the namespace can rewrite another owner's metadata, and restore runs
as root. Before it applies anything, restore refuses a recorded:

- regular file mode with any bit above `0777`, including setuid, setgid and sticky bits;
- `uid` or `gid` that is not a whole number in `0` .. `4294967294`, or only one of the two;
- owner outside `STATE_MIRROR_RESTORE_OWNERS`, when that list is set. An existing
  volume root keeps its current owner and permissions, so its recorded owner
  needs no grant. A missing root still requires the grant.

Publication strips special bits from regular file metadata and logs a warning.
The source file keeps its permissions. If an older snapshot fails this check,
preserve the original volume and backend, republish from the trusted source
with the updated sidecar, and verify a successful scan before retrying restore.
If only the backup survives, recover it in isolation and verify its contents
before republishing. Never relax restore checks to accept special bits.
On a fresh plugin volume, missing parent directories above a saved member
inherit their parent's ownership and permissions.

A refused value is never applied. Restore of the entry fails and the log names
the file and the value, so the pod stays in its init phase. The check runs for
every file whose metadata has the fields, also when the file exists and the
value would not have been applied.

**What this does not stop.** An account that can rewrite the metadata can also
rewrite the body. The checks keep a root restore from being the way to plant a
setuid file or to hand a file to another user; they do not make owners
isolated (that needs per-owner Redis ACL users).

## Shutdown

On SIGTERM the running sidecar checks its publisher epoch, drains queued events
without rate limiting, scans the filesystem once more and commits the manifests.
Check the sidecar log for `final scan and publication complete`. A fenced writer
skips publication. If any manifest write is still pending after the final scan,
the sidecar logs the affected exports and exits unsuccessfully. This includes
manifests that should clear the file list of a removed export. An incomplete
startup, backend outage or timeout can also leave the last write unpublished.
Allow enough pod termination time for both the application and the sidecar.
Only writes visible before the final scan and successfully published are
expected to survive replacement.

## Development

```bash
# from this component directory (ufm-state-mirror/):
pip install -r requirements.txt ruff pytest
python -m pytest -q
ruff format .
ruff check .
```

See `BUILD.md` for the image build and release flow.


### Incomplete exports and required-import startup

The Helm chart's `state-mirror-wait` init container gates application startup until
every required import completes its first synchronization. Setting `required: true`
keeps `/ready` at HTTP 503 until synchronization; readiness alone does not prevent
application startup. Custom deployments must run `python -m state_mirror.wait_ready`
in an init container after the StateMirror sidecar, or provide an equivalent startup
gate before the application reads its imported view.
If an owner cannot read or publish a file, the export remains incomplete. Available
files can still be copied, but an incomplete manifest never authorizes deleting an
unlisted file from the view. Correct the owner's permissions or publishing error;
changing the import to `required: false` explicitly permits starting without the full
configuration and is not a general repair.

The owner's log identifies the failing path and export once per distinct error until
a successful read resets it; every failed pass still contributes to error metrics.
The subscriber logs an incomplete export on transition, exposes
`state_mirror_import_incomplete{import="<name>"}`, and includes required-import reasons
in the HTTP 503 body of `/ready`. The startup wait container prints those details
while waiting. The wait remains unbounded so a delayed owner can recover without
starting the application with missing configuration.

### Explicitly retiring an export

Omitting a previously published export from a smaller classifier is refused before
its claims are released or its publisher epoch is taken. This prevents an old or
misconfigured pod from emptying plugin views. To deliberately retire an export,
remove it from `exports` and name it in the schema-version-2 classifier:

```yaml
retiredExports:
  - old-export
```

An export registered by a live publisher requires explicit retirement even when
its current file list is empty. Reload activation and replacement startup coordinate
through the publisher record: refusing an omitted export leaves the live publisher's
epoch unchanged, so it can continue saving. Failed preparation of a new export does
not activate it and remains recoverable with the original classifier.

If a registration write loses its acknowledgement, the running reload reads it
back and completes when its exact intended record is stored. Otherwise it
conditionally restores the previous registration before rolling back claims.
Unreadable or uncertain undo work stays pending and is retried before further
reloads, claim changes, heartbeats or manifest commits. Rollback uses a fresh operation token,
so a delayed request cannot reapply the abandoned registration. A newer epoch is
never overwritten. If the process dies before this uncertainty can be resolved,
the stored registration remains authoritative: retain the attempted exports or
explicitly authorize their retirement after checking the retained state.

Legacy images do not register export activation in the publisher record. Before
starting this image against their retained state, stop the legacy publisher pods
and wait for them to end. The paired UFM chart uses `Recreate`; the plugin chart's
pre-upgrade hook stops every existing StateMirror workload, including old pods
from an interrupted rollout. Custom deployments must provide the same ordering.
A concurrent classifier reload in a legacy writer during a mixed-version rolling
update is unsupported; reading its retained publisher record after shutdown remains
supported.

An active export cannot also be listed in `retiredExports`. An explicit retirement
releases its claim and publishes an empty complete manifest, which removes its files
from subscriber views; stored bodies are retained. Coordinate dependent plugins
before doing this. Readiness of an application that already synchronized remains
latched, so readiness alone does not establish that its configuration is still present.
A classifier may contain only `retiredExports` to retire the owner's last export.
Manual claim release is different: it does not publish an empty manifest. A rejected
ownership claim likewise keeps its saved file list for restore and withholds it from
subscribers; it is not treated as an authorized retirement.

### Release lifecycle and recovery

The matching UFM and plugin charts require StateMirror image `2.0.0-2` or later.
Build and publish that image before using their new lifecycle hooks. An older
image does not contain `state_mirror.lifecycle` or the explicit-retirement policy.

On uninstall, a pre-delete Job scales the affected Deployments to zero, waits
for the Deployment controller and all selected pods (including native sidecars)
to finish, and only then lets Helm remove application credentials. A timeout or
API failure fails the hook visibly. A scale conflict (HTTP 409) re-reads the
Deployment and retries within the original stop deadline; it refuses a replacement
UID rather than scaling a different workload under the same name.
Keep hooks enabled and allow enough Helm
timeout for application shutdown and StateMirror's final save. This ordering
cannot guarantee a final save during a backend outage; inspect final-scan logs.

Plugin cleanup releases claims and subscriptions with a CAS scoped to exactly
one namespace/release prefix; it never deletes application bodies:

```bash
python -m state_mirror.index --deployment-id <id> release-claimants \
  --claimant-prefix '<namespace>/<release>/' --keep-owner plugin:<retained-name>
```

Repeat `--keep-owner` for every retained entry, including disabled plugins.
Without any `--keep-owner`, all plugin claims of that release are released.
Run only after the corresponding removed writers have stopped, with the same
backend and credentials used for the deployment index. The manual single-owner
form remains available; scope it to the exact claimant:

```bash
python -m state_mirror.index --deployment-id <id> release \
  --owner plugin:<name> --claimant '<namespace>/<release>/<workload>'
```

Uninstall intentionally retains stored application state. A later install can
restore earlier users, tokens, partitions and plugin files. The restore log
explicitly reports reuse of existing backend state. For the complete ConfigMap
and Redis clean-start procedure, including legacy objects, claimant identity
records and upgrade metadata, see [Starting clean in the UFM chart README](https://github.com/Mellanox/UFM/blob/master/k8s/helm/ufm-enterprise/README.md#starting-clean).
The same README describes recovery when a previous uninstall left a committed
handoff pointing to a replaced backend. Never suppress that check for a live
or interrupted upgrade by deleting its metadata.
