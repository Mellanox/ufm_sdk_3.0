# UFM Plugins Helm Chart

Generic Helm chart for deploying UFM plugins. You **install the chart once** and pass a **plugins definition file** (a Helm values file) that lists the plugins you want to deploy. Plugins are defined as a **map keyed by plugin name**, so you can upgrade or reconfigure a single plugin without restating the entire plugin list.

## Prerequisites

- **UFM Enterprise** must already be installed in the cluster (this chart does not install UFM).
- **Namespace**: Can be **discovered at install time** when `namespaceSearchList` is set and Helm has cluster access (chart looks up ConfigMap `{ufmFullname}-config` in those namespaces only). Otherwise set `namespace` in your file or rely on default **`ufm-enterprise`**.
- **`ufmFullname`**: Set in your plugins file to match your UFM release (e.g. `ufm-<release-name>`). Required.
- **UFM files mode**: Default is `ufmFiles.mode: configmap`, which does **not** mount the legacy UFM files PVC. Set `ufmFiles.mode: pvc` only for UFM deployments that still expose a shared UFM files PVC.
- **UFM ConfigMap**: A ConfigMap named `{ufmFullname}-config` with key `UFM_VERSION` must exist (typically from the UFM Enterprise chart). If missing, plugin pods will not start.
- **RDMA** (if needed): If your plugins use InfiniBand, set `rdma.resourceCount` and ensure the cluster has the RDMA device plugin. Some plugins may need the NVIDIA Network Operator.

## Quick Start

1. **Create a plugins definition file** (e.g. `my-plugins.yaml`):

   ```yaml
   ufmFullname: "ufm-ufm-enterprise"

   plugins:
     entries:
       my_plugin:
         image: my-registry/my-ufm-plugin
         tag: "1.0.0"
         port: 8401
         healthEndpoint: /health
         healthPort: 8401
       another_plugin:
         image: my-registry/another-plugin
         tag: "1.0.0"
   ```

2. **Install the chart**:

   ```bash
   helm install ufm-plugins ./ufm-plugin-helm-template -f my-plugins.yaml -n ufm-enterprise
   ```

3. **To upgrade a single plugin** without touching the others, create a file with only that plugin's entry and use `--reuse-values`:

   ```bash
   helm upgrade ufm-plugins ./ufm-plugin-helm-template --reuse-values -f my-plugin-upgrade.yaml -n ufm-enterprise
   ```

   Where `my-plugin-upgrade.yaml` contains only:

   ```yaml
   plugins:
     entries:
       my_plugin:
         image: my-registry/my-ufm-plugin
         tag: "2.0.0"
         port: 8401
         healthEndpoint: /health
         healthPort: 8401
   ```

   Helm merges the map by key — `my_plugin` is updated, `another_plugin` stays as-is. No restart, no config change for untouched plugins.

4. **To disable a plugin** without removing its configuration, set `enabled: false`:

   ```yaml
   plugins:
     entries:
       my_plugin:
         enabled: false
         image: my-registry/my-ufm-plugin
         tag: "2.0.0"
   ```

5. **Full reconcile** — when you want to set the exact desired state of all plugins (e.g. after a chart version upgrade), use `--reset-values` with all plugin files:

   ```bash
   helm upgrade ufm-plugins ./ufm-plugin-helm-template --reset-values -f base.yaml -f plugins/my-plugin.yaml -f plugins/another-plugin.yaml -n ufm-enterprise
   ```

## Plugins definition file

The file you pass with `-f` is a standard Helm values file. It must define:

- **`ufmFullname`** – UFM release full name (e.g. `ufm-ufm-enterprise`).
- **`plugins.entries`** – Map of plugins to deploy, keyed by plugin name. Each entry must have `image` and `tag`; all other fields are optional.

You can override any chart value in this file (namespace, ufmFiles, rdma, affinity, etc.). See the values reference below.

### Values reference (what you can set in your plugins file)

| Value | Description | Required |
|-------|-------------|----------|
| `ufmFullname` | Full name of the UFM Enterprise release. Must match the release name used when you installed UFM. | Yes |
| `namespace` | Kubernetes namespace for chart resources. When `namespaceSearchList` is set and Helm has cluster access, the chart discovers it by looking up ConfigMap `{ufmFullname}-config` in each listed namespace. Otherwise falls back to this value, then **`ufm-enterprise`**. | No |
| `namespaceSearchList` | Optional list of namespaces to search for `{ufmFullname}-config` at install time (e.g. `["ufm-enterprise"]`). Only requires **get ConfigMap** in those namespaces. Omit or set to `[]` to skip discovery. | No |
| `ufmFiles.mode` | UFM files integration mode. `configmap` (default) creates local writable `/config`, `/log`, and `/data` volumes and does not mount UFM files PVC. `pvc` preserves legacy shared UFM files PVC behavior. | No |
| `ufmFiles.existingClaim` | PVC claim name for UFM files when `ufmFiles.mode: pvc`. Defaults to `{ufmFullname}-files`. | No |
| `existingClaim` | Deprecated alias for `ufmFiles.existingClaim`, used only when `ufmFiles.mode: pvc`. | No |
| `configMapName` | ConfigMap name for `plugins.yaml`. Defaults to `{ufmFullname}-plugins`. | No |
| `rdma.resourceName` | RDMA resource name (e.g. `rdma/hca_shared`). Only used when `rdma.resourceCount` is not `"0"`. | No |
| `rdma.resourceCount` | Number of RDMA resources per plugin pod; default `"0"`. Set to `"1"` when the plugin uses InfiniBand. | No |
| `watchdog.enabled` | Enable watchdog monitoring for plugin pods. Default `true`. | No |
| `watchdog.restartThreshold` | Chart-level default for max restarts before marking a node unhealthy. Default `3`. Per-plugin override available. | No |
| `watchdog.timeWindowSeconds` | Chart-level default time window for counting restarts. Default `120`. Per-plugin override available. | No |
| `plugins.defaultResources` | Default `requests`/`limits` when a plugin does not set `resources`. | No |
| `plugins.entries` | Map of plugin definitions keyed by plugin name (see below). | Yes (can be empty `{}`) |
| `podSecurityContext` | Optional pod-level securityContext (e.g. `runAsNonRoot: true`). | No |
| `affinity` | Optional pod affinity. | No |
| `tolerations` | Pod tolerations. | No |
| `nodeSelector` | Pod node selector. | No |
| `imagePullSecrets` | Image pull secrets. | No |

### Plugin entry fields (`plugins.entries.<name>`)

Each plugin is a map entry keyed by its canonical name (use underscores, e.g. `log_streamer`). The key becomes the plugin name in all generated resources. Required fields are `image` and `tag`; entries missing either are skipped.

| Field | Description | Required |
|-------|-------------|----------|
| `enabled` | Set to `false` to skip this plugin (removes Deployment and `plugins.yaml` entry). Default `true`. | No |
| `image` | Container image repository (no tag). | Yes |
| `tag` | Image tag. | Yes |
| `imagePullPolicy` | e.g. `IfNotPresent` or `Always`. | No (default: IfNotPresent) |
| `port` | Main TCP port the plugin listens on. Written to `plugins.yaml` so UFM can reach the plugin. When set (and no `healthEndpoint`), the default liveness probe uses native tcpSocket on this port. | No |
| `ports` | Additional container ports (list of integers). | No |
| `healthEndpoint` | HTTP path for the default liveness probe (e.g. `/health`). When set, the chart uses native httpGet on this path. | No |
| `healthPort` | Port for the default liveness httpGet probe; defaults to `port`. | No |
| `host` | Host written into `plugins.yaml`. Default: in-cluster DNS `{ufmFullname}-plugin-{name}.{namespace}.svc.cluster.local`. | No |
| `nodeSelector` | Additional selector for this plugin's pod. Merged over the chart-level `nodeSelector`; useful for placing UTM on the same node as UFM. | No |
| `rdma` | Per-plugin RDMA override: `{ resourceName, resourceCount }`. | No |
| `dra` | Optional exclusive DRA allocation: set exactly one of `resourceClaimTemplateName` or `resourceClaimName`. The plugin's main container references the claim. Requires `resource.k8s.io/v1`; Helm fails early if this API is unavailable. For offline rendering, pass `--api-versions resource.k8s.io/v1`. | No |
| `resources` | `requests`/`limits` for this plugin; overrides `plugins.defaultResources`. | No |
| `startupProbe` | Full startup probe spec. | No |
| `livenessProbe` | Full liveness probe spec. Overrides the chart default (httpGet or tcpSocket). | No |
| `disableLivenessProbe` | Set to `true` to omit the liveness probe entirely. | No |
| `readinessProbe` | Full readiness probe spec. No default. | No |
| `mountHealthScripts` | Set to `true` to mount the chart's health-check script at `/health-scripts`. | No (default: false) |
| `extraCapabilities` | Additional Linux capabilities (e.g. `["SYS_PTRACE"]`). | No |
| `env` | Extra environment variables for the main container. | No |
| `volumes` | Extra volumes for the pod. | No |
| `volumeMounts` | Extra volumeMounts for the main container. | No |
| `runInitContainer` | When `false`, the init container is omitted. Default `true`. | No |
| `strategy` | Deployment strategy: `Recreate` (default) or `RollingUpdate`. `Recreate` terminates the old pod before starting the new one — safer for single-replica plugins that share a PVC or lock resources. Publishers and custom classifiers require `Recreate`. | No (default: Recreate) |
| `watchdog` | Per-plugin watchdog override: `{ enabled, restartThreshold, timeWindowSeconds }`. | No |

## State sharing

A plugin can publish files to the other pods of the deployment and import files
that UFM or another plugin publishes, through StateMirror (see the
`ufm-state-mirror` README). It is off unless a plugin sets `publishers`,
`subscribers` or `stateMirror.classifierConfigMap`; a plugin without them
renders exactly as before. It needs `ufmFiles.mode: configmap` (the chart stops
otherwise) and the same `stateMirror.deploymentId` and `stateMirror.backend` as
the UFM release.

```yaml
stateMirror:
  deploymentId: fabric-a          # the deployment ID of the UFM release
  image: {tag: "1.0.0"}

plugins:
  entries:
    ndt:
      image: ndt
      tag: "1.2.3"
      publishers:
        - name: config              # export name
          path: /config             # /config, /data, or a path inside one of them
          recursive: true
        - name: reports
          path: /data/reports
          recursive: true
      subscribers:
        - name: opensm              # import name, unique in the plugin
          owner: ufm                # ufm (default) or plugin:<k8s name>
          export: opensm            # the export of that owner
          include: [opensm.conf]    # optional; default: the whole export
          mountPath: /opt/ufm/files/conf/opensm   # required; read-only directory
          required: true            # the pod is not ready until it is in sync
          fileMode: "0444"          # optional; a quoted string
```

A `required` import holds the start of the plugin container until the import is
in sync, with no time limit: the owner may not have published yet. The wait is
an init container, `state-mirror-wait`, that runs after the sidecar. The
sidecar's startup probe then checks only that it runs (`/healthz`), so its
liveness probe restarts a sidecar that gets stuck while the plugin waits.

**Subscriber notifications.** To reload files without restarting the plugin,
add an optional `notify` block to the subscriber. Use a StateMirror image that
supports notification hooks and a receiver in the same pod. For example, the
subscriber above can request a reload on subsequent changes by adding the
following block alongside `mountPath`.

```yaml
notify:
  enabled: true
  url: "http://127.0.0.1:8080/reload"
  method: POST
  events: [create, update, delete]
  notifyOnInitialSync: false
  debounceMilliseconds: 500
  timeoutSeconds: 5
  failurePolicy: report
```

Only `enabled: true` and `url` are needed to turn on the hook. The other
fields show their defaults. The chart passes the block to the corresponding
import in the generated classifier. If you supply `stateMirror.classifierConfigMap`,
put the block directly on the import in that ConfigMap.

| Field | Behavior |
| --- | --- |
| `enabled` | Defaults to `false`. Omitting `notify` leaves the classifier unchanged. |
| `url` | HTTP on `127.0.0.1` or `localhost` with an explicit port from 1 to 65535. An ASCII path and query are optional. |
| `method` | Only `POST`. The request body is empty. |
| `events` | Select one or more of `create`, `update` and `delete` when enabled. |
| `notifyOnInitialSync` | Set to `true` to include changes before the first ready transition. |
| `debounceMilliseconds` | Combine changes for 1 to 60000 milliseconds. |
| `timeoutSeconds` | Allow 1 to 60 seconds for the whole attempt. |
| `failurePolicy` | Only `report`. Failed calls are retried independently of readiness. |

Return a 2xx response to acknowledge the call. Receivers must accept repeated
calls and validate related files before switching to them. A certificate and
its key can arrive in separate revisions. See the [receiver contract](../ufm-state-mirror/README.md#import-notifications)
and [CI values](ci-values-notify.yaml).

**Upgrade.** Older installations with sharing disabled can keep their values.
When enabling sharing, merge the new chart defaults with the release overrides,
including `stateMirror` and the Redis connection settings if applicable.
Use `helm get values` to save overrides and review a dry run with
`--reset-values -f overrides.yaml -f sharing.yaml`. An old release upgraded
with `--reuse-values` alone may lack the new defaults.

Publishers and custom classifiers require `strategy: Recreate`. This introduces
downtime while the old writer stops and the new pod restores its data.
Set `plugins.entries.<name>.stateMirror.terminationGracePeriodSeconds` to allow
time for plugin exit and final publication (default 30 seconds, minimum 3).
The sidecar reserves two seconds for exit. Kubernetes shares the pod deadline
across containers, so a slow plugin can leave less time for the final scan.

**Publisher.** `path` must be `/config`, `/data` or inside one: they are the
only volumes the plugin and the StateMirror containers share. Its place in UFM's
files tree (the claim) is `conf/plugins/<name>` or `data/plugins/<name>`
(the real plugin name) plus the rest of the path. `handler` is `directory` unless
you set `blob`, `atomic_blob` or `sqlite` for a single file.

On a first start with no saved files, a missing publisher directory inherits
its parent's permissions and ownership. For a `sqlite` publisher, restore
converts a standalone WAL snapshot to rollback journal mode (`DELETE`) before
installing it. This lets the read-only sidecar take its first snapshot without
creating `-wal` and `-shm` files. A plugin that needs WAL can enable it when
it opens the restored database.

**ConfigMap capacity.** Each published file must fit in one ConfigMap.
StateMirror limits the encoded object to 1 MiB. Base64 and metadata leave
slightly less than 768 KiB for file content. An oversized file blocks startup
with `/ready` at 503. At runtime, check the `toolarge` error counter and sidecar
logs. Restart can restore only the last successful backup. Narrow the published
paths or use Redis for larger files.

**Subscriber.** An import is a whole export, narrowed by `include`; it is
copied into the `state-mirror-views` volume and the plugin container mounts that
one directory (a `subPath`) read-only at `mountPath`. An export with a `sqlite`
member cannot be imported, even with an include filter. Upgrade publishers
first so they publish handler information. Missing handlers also cause a
`config` refusal. Limit direct backend reads separately with access controls.

**If the plugin waits in init**, check `kubectl logs <pod> -c state-mirror`
and `kubectl logs <pod> -c state-mirror-wait` in the release namespace.
Confirm sharing is enabled on UFM, both sides use the same deployment ID and
backend, and the expected owner publishes the exact export name. Look for
missing claims and size errors on the publisher. A late publisher unblocks
the wait after the first successful sync.

**The classifier** is rendered per plugin into the ConfigMap
`<ufmFullname>-plugin-<k8s name>-state-mirror`: `owner` is `plugin:` followed by
the Kubernetes name of the plugin (`gnmi_telemetry` becomes
`plugin:gnmi-telemetry`; a bare `gnmi-telemetry` is rejected) and each import's
`destination` is `/views/<import name>`. The chart sets
`STATE_MIRROR_VIEW_ROOTS=/views` in the container environment; `viewRoots` is not
a classifier field, and the engine rejects a classifier that has it. Set
`stateMirror.classifierConfigMap` to use your own ConfigMap (key
`state_mirror.yaml`) instead: give each import a `destination` of
`/views/<import name>` and leave `viewRoots` out.

**Pod order.** The plugin's init container, `state-mirror-restore` (puts the
stored files back; it also runs for a plugin with subscribers only), then
`state-mirror` (a native sidecar: publishes, fills the views). The plugin
container starts when the sidecar is ready. So after a plugin upgrade the stored
files win over what the new image's init wrote. `/log` is not kept.

**Reload and restart.** A changed classifier is read by the running sidecar and
does not replace the pod. The annotation `state-mirror/restart-key` is a hash of
the schema version, the deployment ID, the owner and the name and path of every
publisher, so the pod is replaced when the identity changes and when a publisher
is added, removed or moved. A moved publisher must replace the pod: its stored
state is kept under its name, and only restore, at the next start, puts that
state at the new path (the running sidecar refuses the move). Generated single-file publishers use
a stable member key `file` under each export. Keep the export name to restore a
directory at a new path or a file under a new name. A rollback between chart
revisions using this key restores the latest saved content. Custom classifiers
control their own keys. Reinstall disposable labs that used earlier filename
keys with fresh state before testing this change. Adding or removing
a subscriber changes the mounts and so replaces the pod too.

**Monitoring.** The sidecar serves Prometheus metrics at `/metrics` on
`stateMirror.metricsPort` (default `9180`). The chart does not create a scrape
configuration or install alerts. The pod carries the labels `plugin-name:
<k8s name>` and `app.kubernetes.io/instance: <release>`, which a `PodMonitor` can
select. The alert rules, among them `StateMirrorRequiredImportNotSynced` and
`StateMirrorImportLagging`, are in
[`ufm-state-mirror/deploy/state-mirror-prometheusrule.yaml`](../ufm-state-mirror/deploy/state-mirror-prometheusrule.yaml);
apply that file in the namespace your Prometheus watches, with the labels its
rule selector expects.

**File owner and mode.** A restored file gets the mode and owner recorded when it
was published (`STATE_MIRROR_RESTORE_OWNERS` limits the owners); an imported file
gets the recorded mode, or `fileMode`. Set `fileMode` when the plugin runs as
another user than the sidecar and the owner's files are not world-readable.

**Access to the cluster (ConfigMap backend).** Each plugin that uses state
sharing gets its own ServiceAccount, Role and RoleBinding, named like the
classifier ConfigMap. The Role covers `configmaps` only (no Secrets, no Pods);
`watch` is added only when the plugin has subscribers. The pod sets
`automountServiceAccountToken: false` and the token is projected into the
`state-mirror-restore` and `state-mirror` containers only: the plugin container
and the plugin's own init container have no token file. **A Role cannot be
narrowed to the plugin's own objects** (the engine creates ConfigMaps whose names
are not known at install time), so on this backend the plugins and UFM of one
namespace can write each other's state objects; the separation between owners is
by convention (Mode A, decided 2026-12-08). Use the Redis/Valkey backend when
owners must be kept apart.

**Redis/Valkey backend.** No ServiceAccount and no Role are rendered; the pod
still sets `automountServiceAccountToken: false`. The account comes from
`redis.external.username` and `redis.external.existingSecret` (and
`sentinelUsername` for Sentinel), or per plugin from
`plugins.entries.<name>.stateMirror.redis.{username,existingSecret,existingSecretPasswordKey}`,
which win over the chart-wide values. With one ACL user per owner, Redis refuses
a write outside the owner's prefix. An example for a plugin `ndt` that imports
the UFM export `opensm` (deployment ID `fabric-a`). **It is built from the
engine's code and has not been tried on a Redis/Valkey yet**; check it with
`ACL DRYRUN` before you rely on it:

```
ACL SETUSER ufm-plugin-ndt on >PASSWORD resetkeys resetchannels -@all \
  ~ufm:fabric-a:owner:plugin:ndt:* \
  %RW~ufm:fabric-a:state-mirror:index  %RW~ufm:fabric-a:state-mirror:index:meta \
  %R~ufm:fabric-a:owner:ufm:state-mirror:manifest:opensm \
  %R~ufm:fabric-a:owner:ufm:state-mirror:manifest:opensm:meta \
  %R~ufm:fabric-a:owner:ufm:opensm:* \
  %RW~ufm:state-mirror:identity:CLAIMANT_HASH* \
  &ufm:fabric-a:owner:plugin:ndt:state-mirror:events \
  &ufm:fabric-a:owner:ufm:state-mirror:events \
  +get +set +del +eval +scan +ping +multi +exec +discard \
  +subscribe +unsubscribe +publish +auth +hello +client|setinfo
```

- `CLAIMANT_HASH` is the first 16 hex digits of the SHA-256 of the claimant,
  `<namespace>/<release>/<ufmFullname>-plugin-<k8s name>` (the value of
  `STATE_MIRROR_CLAIMANT` in the pod). The record it names is how a changed
  deployment ID is noticed. The restore container reads it, so without the
  permission the pod stays in its init phase; the sidecar only logs a refused
  write.
- Every object is a body key and its `:meta` key. The body pattern
  `...:opensm:*` covers both; the index and the manifest are named twice, exactly,
  so that an export whose name starts with `opensm` is not opened by a wildcard.
- `-@all` and then a list of commands, never a category: `+@write` would allow
  `FLUSHDB`. The list is what the engine calls: `GET`, `SET`, `DEL` (inside
  `MULTI`/`EXEC`), `EVAL` (a conditional write; it also calls `GET`, `SET` and
  `PUBLISH`, checked against the same user), `SCAN` (never `KEYS`), `PING`, the
  channel commands, and the connection setup of the client.
- With Sentinel the Sentinel account is separate (`sentinelUsername`); it needs
  `+sentinel|masters +ping +auth +hello` for redis-py 5.0.8 discovery.
- `%R~` and `%RW~` key rules need Redis 7.0 or a Valkey that has them.
- A user that may `SCAN` sees the key names of every owner: an ACL hides values,
  not names.
- UFM's user needs the same for its own prefix (see the UFM chart README).

The ACL, and the refusals it should give (a plugin user writing under
`ufm:<id>:owner:ufm:`, UFM's user writing under a plugin's prefix, `FLUSHDB`,
`KEYS`, `CONFIG`), are part of the cluster run of the milestone.

**Validation.** With state sharing the chart stops the render, with a message
that says what to change, when:

- `stateMirror.deploymentId` is missing or not lowercase letters, digits and `-`
  (at most 48 characters), or the plugin's Kubernetes name (the owner name) is
  longer than 48 characters, or two plugin names give the same Kubernetes name;
- an enabled notification hook has no URL, or a supplied URL does not use
  HTTP on loopback with a valid port and request target;
- two subscribers have the same `name`;
- a subscriber has no `mountPath` (also when it is not `required`), the
  `mountPath` is not absolute or ends with `/`, it equals or lies inside the
  `mountPath` of another subscriber (or the other way round), or it overlaps
  `/config`, `/data` or `/log`;
- a publisher is named `state-mirror`, two publishers have the same `name`, a
  `path` is not `/config`, `/data` or inside one of them, or two publisher paths
  are equal or nested;
- a publisher `handler` is not `directory`, `blob`, `atomic_blob` or `sqlite`
  (the schema reports this one);
- `ufmFiles.mode` is `pvc`;
- `publishers` is set together with `stateMirror.classifierConfigMap` (the
  exports are in that ConfigMap), or `stateMirror.metricsPort` is a port of the
  plugin.

The rules also run when the plugin brings its own classifier ConfigMap. They are
exercised by `tests/validation.sh` (needs only helm), which the workflow runs.

Left to run time, because the chart cannot see it: everything inside a
classifier ConfigMap that the chart did not render (its deployment ID too),
whether an imported export exists and is not a `sqlite` export, and a claim
conflict between two owners. The sidecar reports these in its log and the pod
stays in its init phase.

## Incremental upgrades

The map-based `plugins.entries` model lets you upgrade a single plugin without restating every other plugin.

### How it works

Helm merges maps by key. When you run `helm upgrade --reuse-values -f single-plugin.yaml`, Helm:

1. Loads the stored values from the previous release (all plugins).
2. Deep-merges the new file on top — only the plugin key you specified is updated.
3. Re-renders templates — only the changed plugin's Deployment spec differs, so only that pod restarts.

### Recommended workflow

**Per-plugin files** — keep one values file per plugin (e.g. `plugins/log-streamer.yaml`, `plugins/telemetry.yaml`) plus a shared `base.yaml` with `ufmFullname` and global settings.

**Initial install** (all plugins):

```bash
helm install ufm-plugins ./ufm-plugin-helm-template -f base.yaml -f plugins/log-streamer.yaml -f plugins/telemetry.yaml -n ufm-enterprise
```

**Upgrade one plugin** (only that plugin restarts):

```bash
helm upgrade ufm-plugins ./ufm-plugin-helm-template --reuse-values -f plugins/log-streamer.yaml -n ufm-enterprise
```

**Disable one plugin**:

```bash
helm upgrade ufm-plugins ./ufm-plugin-helm-template --reuse-values --set plugins.entries.log_streamer.enabled=false -n ufm-enterprise
```

**Full reconcile** (set exact desired state, e.g. after chart version upgrade):

```bash
helm upgrade ufm-plugins ./ufm-plugin-helm-template --reset-values -f base.yaml -f plugins/log-streamer.yaml -f plugins/telemetry.yaml -n ufm-enterprise
```

### When to use `--reuse-values` vs `--reset-values`

| Scenario | Flag | Why |
|----------|------|-----|
| Upgrade one plugin's image/config | `--reuse-values` | Keeps all other plugins as-is |
| Add a new plugin to an existing release | `--reuse-values` | Merges the new entry into existing |
| Disable a single plugin | `--reuse-values` | Only changes that plugin's `enabled` flag |
| Upgrade the chart version itself | `--reset-values` | Ensures new chart defaults apply cleanly |
| Full reconcile of all plugins | `--reset-values` | Sets the authoritative desired state |

## Watchdog integration

The chart supports the UFM watchdog operator. When `watchdog.enabled` is `true` (default), each plugin pod gets:

- Label `ufm.nvidia.com/watchdog-scope: plugin` for discovery.
- Annotations for restart threshold and time window.
- Node-exclusion rule to avoid nodes marked unhealthy for that specific plugin.

Per-plugin overrides:

```yaml
plugins:
  entries:
    log_streamer:
      image: my-image
      tag: "1.0.0"
      watchdog:
        enabled: true
        restartThreshold: 5
        timeWindowSeconds: 180
```

To disable watchdog for all plugins: `watchdog.enabled: false`. For a single plugin: set `watchdog: { enabled: false }` on that entry.

## What the chart generates

- **ClusterIP Service per plugin** (when `port` and/or `ports` is set): name `{ufmFullname}-plugin-{k8s-name}`, selector matches the Deployment, ports align with container ports so in-cluster DNS matches `plugins.yaml` defaults.
- **Deployment per plugin**: One Deployment per enabled entry in `plugins.entries` (sorted alphabetically for stable output), using `Recreate` strategy by default (old pod is terminated before new pod starts)—safer for single-replica plugins that share resources. Only plugins without publishers or custom classifiers can opt into `RollingUpdate`. Each Deployment includes:
  - Init container that runs `/init.sh -ufm_version ${UFM_VERSION}`; `UFM_VERSION` is read from the ConfigMap `{ufmFullname}-config` (see Prerequisites). In default `configmap` mode, `/config`, `/log`, and `/data` are local writable pod volumes. In explicit `pvc` mode, the chart preserves the legacy shared PVC mounts.
  - Main container with the same mounts, optional `PLUGIN_PORT` and `HEALTH_ENDPOINT`/`HEALTH_PORT` (for the default liveness script), and RDMA resources when configured.
  - Optional placement control via chart-level `affinity` and `tolerations`, plus chart-level or per-plugin `nodeSelector`.
  - **Liveness**: default is **native Kubernetes**—**httpGet** when `healthEndpoint` is set, **tcpSocket** when `port` is set; otherwise no default. Override with `livenessProbe`.
  - **Readiness**: no default; set `readinessProbe` if you want a readiness probe.
- **ConfigMap `plugins.yaml`**: One ConfigMap (name from `configMapName` / default `{ufmFullname}-plugins`) containing `plugins.yaml` consumed by UFM (list of name, host, port, tag for enabled plugins). Default host per plugin is the in-cluster DNS name; a matching **Service** is created when ports are defined. Override `host` per plugin if needed (e.g. Ingress).
- **Health scripts ConfigMap** (optional): Emitted only when at least one plugin has `mountHealthScripts: true`. Contains `health-check.sh` at `/health-scripts` when mounted. Default liveness uses httpGet/tcpSocket and does not mount this; set `mountHealthScripts: true` only if you use a custom `livenessProbe` with `exec` and that script. Pods that mount it get a `checksum/health-scripts` annotation so they restart when the script changes during a chart upgrade.

## Plugin image expectations

Your plugin image should:

- Provide **`/init.sh`** that accepts `-ufm_version <version>` and initializes config under `/config`, logs under `/log`, and plugin data under `/data`.
- Default liveness uses native Kubernetes httpGet (when `healthEndpoint` is set) or tcpSocket (when `port` is set). Override with `livenessProbe` or set `disableLivenessProbe: true`.

## UFM files modes

Default mode supports UFM deployments that do not create the legacy `{ufmFullname}-files` PVC:

```yaml
ufmFiles:
  mode: configmap
```

In this mode plugin pods do not mount `/opt/ufm/files`; `/config`, `/log`, and `/data` are local writable volumes shared between the plugin init container and main container.

Use legacy PVC mode only when UFM was deployed with a shared UFM files PVC:

```yaml
ufmFiles:
  mode: pvc
  existingClaim: ""  # optional; defaults to {ufmFullname}-files
```

In PVC mode the chart preserves the previous mounts:

- `/opt/ufm/files` from the UFM files PVC.
- `/config` from `conf/plugins/<plugin_name>`.
- `/log` from `log/plugins/<plugin_name>`.
- `/data` from `data/plugins/<plugin_name>`.

HTTP-based UFM-to-plugin communication changes are intentionally outside this chart release and must be handled in the UFM/plugin code that owns those APIs.

## RDMA / InfiniBand

Default `rdma.resourceCount` is `"0"`. Set to `"1"` when your plugin uses InfiniBand. Override per plugin with `rdma: { resourceName, resourceCount }`.

## Input validation (values.schema.json)

The chart includes a values schema so `helm install/upgrade/template/lint` validate your values. Required: `ufmFullname`, `plugins.entries`, and for each entry `image` and `tag`.

## Examples

- **`examples/log-streamer-config.yaml`** — Single plugin deployment.
- **`examples/two-plugins.yaml`** — Two plugins deployed together.
- **`examples/upgrade-one-plugin.yaml`** — Upgrade only one plugin using `--reuse-values`.

```bash
# Deploy two plugins
helm install ufm-plugins ./ufm-plugin-helm-template -f examples/two-plugins.yaml -n ufm-enterprise

# Later, upgrade only log_streamer
helm upgrade ufm-plugins ./ufm-plugin-helm-template --reuse-values -f examples/upgrade-one-plugin.yaml -n ufm-enterprise
```

## StateMirror uninstall, replacement and recovery

Use StateMirror **2.0.0-2 or later** with this chart: the lifecycle hooks need
the `state_mirror.lifecycle` and `index release-claimants` commands. When state
sharing is configured, uninstall first scales this release's plugin Deployments
to zero and waits for their pods to disappear. The application stops before the
native StateMirror sidecar's final save, while the release's ServiceAccounts and
Roles still exist. A stop timeout fails the pre-delete hook and leaves the
release's access in place; inspect the hook logs before retrying. Set
`stateMirror.lifecycleTimeoutSeconds` above the longest plugin termination grace
and increase Helm's `--timeout` as well. Each hook Job has a deadline of
`stateMirror.lifecycleTimeoutSeconds + 60` seconds; Helm's timeout must exceed
that deadline with scheduling margin. Helm's default `--timeout 5m` can be too
short when lifecycle waits are increased. For a 300-second plugin grace period,
for example, use `stateMirror.lifecycleTimeoutSeconds=360` (a 420-second Job
deadline) and `--timeout 10m` on both `helm upgrade` and `helm uninstall`.
The timeout passed to Helm applies separately to each hook wait; do not rely on
an old install/upgrade command's timeout when subsequently uninstalling.

On upgrade, the pre-upgrade hook first stops every existing StateMirror-enabled
plugin and waits for its Pods to end, including enabled entries whose sharing
settings remain unchanged. This creates a quiescent boundary before the publisher
activation protocol changes; the Deployment template image alone cannot identify
the version running in old or terminating Pods. Expect a plugin interruption
during upgrade. The hook then releases claims for entries absent from
`plugins.entries`; entries with `enabled: false` keep their claims. After the hook
succeeds, Helm applies the desired Deployment replicas. Keep
`stateMirror.deploymentId`, `stateMirror.image.tag` and backend connection settings
configured through the upgrade that removes the last entry, so cleanup still
runs. The hook does not implement migration between deployment IDs or backends.

An enabled entry that removes its last sharing setting is also stopped before
Helm removes its old StateMirror access. The stop command examines the existing
Deployment's sidecars, so unrelated plain plugins are left running. Lifecycle
Jobs inherit the chart-wide `nodeSelector`, `tolerations` and only
`affinity.nodeAffinity`. They do not inherit workload `podAffinity` or
`podAntiAffinity`, which can leave a hook Pending while the plugin is running.
Hook Pods also omit workload instance/name labels; find them using
`kubectl get pods -n <namespace> -l ufm.nvidia.com/helm-release=<release>`.
The plugin Deployments keep their full affinity configuration. Scope custom
workload anti-affinity to plugin labels rather than every Pod in a namespace;
namespace-wide rules can still exclude helper Pods. Node placement settings
must allow hook Pods to schedule.

On uninstall, the post-delete hook releases claims belonging to this exact
`<namespace>/<Helm-release>/` claimant prefix. Stored file bodies and manifests
are retained, so reinstalling the same owner can restore its state. Hook
ServiceAccounts, Roles and RoleBindings are separate from the ordinary release
resources. Redis/Valkey hooks use the **chart-wide** `redis.external` account;
it must have read/write access to the deployment's shared ownership index.
Per-plugin credentials are not used for cleanup of removed entries. Redis auth,
Sentinel auth and TLS Secrets must be externally managed and must remain after
the plugin release is removed.

The plugin lifecycle Role is broader than UFM's named stop-hook Role. Discovery
must find removed entries and older Deployments whose metadata lacks labels, so
it can get/list Deployments and patch `deployments/scale` throughout the namespace.
In ConfigMap mode it can also get/list/create/update namespace ConfigMaps for
index access. Kubernetes RBAC cannot enforce the CLI's label selector or claimant
prefix: the hook ServiceAccount can technically scale UFM or another release's
Deployment during the hook window. These are application-level selection guards,
not a namespace isolation boundary; use trusted hook images and namespace access.

If the backend is unavailable, post-delete claim cleanup reports a warning in
its logs without failing uninstall. The post-delete Job and its logs are retained
for one day (until the Job TTL controller removes them); find it with
`kubectl get jobs -n <namespace>` and inspect `kubectl logs job/<job-name>`.
To retry cleanup manually, run the matching
StateMirror image with the same backend environment, namespace token for the
ConfigMap backend, and external Redis/TLS credentials as this release. After
confirming the old workload has stopped, release one owner's records with an
**exact claimant** (underscores in plugin keys become hyphens):

```bash
python -m state_mirror.index --deployment-id <deployment-id> release \
  --owner plugin:<plugin-name> \
  --claimant <namespace>/<helm-release>/<ufm-fullname>-plugin-<plugin-name>
```

Or, after uninstalling the entire plugin release, retry its cleanup:

```bash
python -m state_mirror.index --deployment-id <deployment-id> release-claimants \
  --claimant-prefix <namespace>/<helm-release>/
```

The trailing slash scopes the command to one Helm release. Do not release an
active workload's claims, or omit the claimant when another release might use
the same owner name. These commands keep stored data; they are not a purge or
clean-start procedure. For a clean deployment, stop both UFM and its plugins,
back up the backend, and follow the deployment-scoped clean-start procedure in
the UFM chart README. Uninstall alone intentionally preserves state.

Removing a publisher from the classifier does not automatically retire its
existing export. To intentionally retire it, remove the publisher and list its
export name in `plugins.entries.<plugin>.stateMirror.retiredExports`. Retirement
empties subscriber views; coordinate it with the consumers first. With a custom
classifier ConfigMap, put `retiredExports` in that classifier instead.

## Validation and CI

```bash
# Dry-run with your values
helm template my-ufm-plugin . -f my-values.yaml -n ufm-enterprise

# Lint the chart
helm lint . -f ci-values.yaml

# Render lifecycle hooks and verify shutdown/claim-cleanup wiring
python -m pytest -q tests/test_lifecycle.py

# Render subscriber notifications and load the result with the SDK classifier
python3 -m pytest -q tests/test_notify.py
```

CI runs `helm lint` and `helm template` with the chart CI values and example files.

## Packaging and distributing

Release packaging is manual and must use the committed `VERSION` file.
Follow [`BUILD.md`](BUILD.md) for the pre-merge verification build and the post-merge release build.

After the release artifact is created:

```bash
helm install ufm-plugins ufm-plugins-<version>.tgz -f my-plugins.yaml -n ufm-enterprise
helm upgrade ufm-plugins ufm-plugins-<version>.tgz --reuse-values -f upgrade-one.yaml -n ufm-enterprise
```

## Summary

1. **Create plugin definition files** (YAML) with `ufmFullname` and `plugins.entries` (each plugin keyed by name with `image`, `tag`; add `port`, `healthEndpoint`, `rdma`, probes as needed).
2. **Install** with `helm install ufm-plugins <chart> -f <your-files> -n <namespace>`.
3. **Upgrade one plugin** with `helm upgrade ufm-plugins <chart> --reuse-values -f <single-plugin-file> -n <namespace>`.
4. **Disable a plugin** with `enabled: false` and `--reuse-values`.
5. **Full reconcile** with `--reset-values` and all plugin files.

If a pre-upgrade cleanup hook fails after stopping StateMirror-enabled workloads,
Helm aborts the upgrade and those previous Deployments remain scaled to zero.
Restore backend availability and retry the intended upgrade. To abandon that
change, inspect the failed hook logs and deliberately restore the previous
Deployment replica counts after confirming its claims still belong to it.
