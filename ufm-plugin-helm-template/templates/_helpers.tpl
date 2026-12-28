{{- define "ufm-plugin.discoveredNamespace" -}}
{{- $root := . -}}
{{- $ufmConfigName := printf "%s-config" $root.Values.ufmFullname -}}
{{- $found := "" -}}
{{- $searchList := $root.Values.namespaceSearchList | default list -}}
{{- range $searchList -}}
{{- $ns := . -}}
{{- if not $found -}}
{{- with lookup "v1" "ConfigMap" $ns $ufmConfigName -}}
{{- if and (index . "data") (hasKey (index . "data") "UFM_VERSION") -}}
{{- $found = $ns -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- $found | default $root.Values.namespace | default "ufm-enterprise" -}}
{{- end }}

{{- define "ufm-plugin.namespace" -}}
{{- include "ufm-plugin.discoveredNamespace" . -}}
{{- end }}

{{- define "ufm-plugin.pvcClaimName" -}}
{{- $ufmFiles := .Values.ufmFiles | default dict -}}
{{- $ufmFiles.existingClaim | default .Values.existingClaim | default (printf "%s-files" .Values.ufmFullname) }}
{{- end }}

{{- define "ufm-plugin.ufmFilesMode" -}}
{{- $ufmFiles := .Values.ufmFiles | default dict -}}
{{- $ufmFiles.mode | default "configmap" }}
{{- end }}

{{- define "ufm-plugin.configMapName" -}}
{{- .Values.configMapName | default (printf "%s-plugins" .Values.ufmFullname) }}
{{- end }}

{{- define "ufm-plugin.anyMountHealthScripts" -}}
{{- range $name, $plugin := .Values.plugins.entries -}}
{{- $enabled := true -}}{{- if hasKey $plugin "enabled" -}}{{ $enabled = $plugin.enabled }}{{- end -}}
{{- if and $enabled $plugin.mountHealthScripts -}}y{{- end -}}
{{- end -}}
{{- end }}

{{/*
State sharing. A plugin uses it when it has publishers, subscribers or its own
classifier ConfigMap. Argument: the plugin's values.
*/}}
{{- define "ufm-plugin.usesStateSharing" -}}
{{- $sm := .stateMirror | default dict -}}
{{- if or .publishers .subscribers $sm.classifierConfigMap $sm.retiredExports -}}y{{- end -}}
{{- end }}

{{- define "ufm-plugin.anyStateSharing" -}}
{{- range $name, $plugin := .Values.plugins.entries -}}
{{- $enabled := true -}}{{- if hasKey $plugin "enabled" -}}{{ $enabled = $plugin.enabled }}{{- end -}}
{{- if and $enabled (include "ufm-plugin.usesStateSharing" $plugin) -}}y{{- end -}}
{{- end -}}
{{- end }}

{{/* Name of the plugin's classifier ConfigMap. Arguments: root, k8sName, plugin. */}}
{{- define "ufm-plugin.stateMirror.classifierName" -}}
{{- $sm := .plugin.stateMirror | default dict -}}
{{- $sm.classifierConfigMap | default (printf "%s-plugin-%s-state-mirror" .root.Values.ufmFullname .k8sName) -}}
{{- end }}

{{/* <namespace>/<release>/<workload>, the name the engine keeps ownership claims under. */}}
{{- define "ufm-plugin.stateMirror.claimant" -}}
{{- printf "%s/%s/%s-plugin-%s" (include "ufm-plugin.namespace" .root) .root.Release.Name .root.Values.ufmFullname .k8sName -}}
{{- end }}

{{/*
Path of a published file or directory in UFM's files tree. /config is
conf/plugins/<name> and /data is data/plugins/<name>, with the real plugin name.
Arguments: path, name.
*/}}
{{- define "ufm-plugin.stateMirror.sharedRoot" -}}
{{- $path := .path | clean -}}
{{- if or (eq $path "/config") (hasPrefix "/config/" $path) -}}
{{- printf "/opt/ufm/files/conf/plugins/%s%s" .name (trimPrefix "/config" $path) -}}
{{- else if or (eq $path "/data") (hasPrefix "/data/" $path) -}}
{{- printf "/opt/ufm/files/data/plugins/%s%s" .name (trimPrefix "/data" $path) -}}
{{- else -}}
{{- fail (printf "plugin %s: publisher path %q must be /config, /data or inside one of them" .name .path) -}}
{{- end -}}
{{- end }}

{{/*
Rules for the state sharing values of one plugin. They are fail calls, and the
helper is called from the Deployment template, so they also run when the plugin
brings its own classifier ConfigMap (the schema checks only the shape of the
values). Arguments: root, name, k8sName, plugin.
*/}}
{{- define "ufm-plugin.stateMirror.validate" -}}
{{- $root := .root -}}
{{- $name := .name -}}
{{- $k8sName := .k8sName -}}
{{- $plugin := .plugin -}}
{{- $own := $plugin.stateMirror | default dict -}}
{{- $nameRule := "^[a-z0-9]([a-z0-9-]{0,46}[a-z0-9])?$" -}}
{{- /* 1: the deployment ID, and the owner name that comes from the plugin name */ -}}
{{- if not (regexMatch $nameRule (toString (($root.Values.stateMirror | default dict).deploymentId | default ""))) -}}
{{- fail (printf "plugin %s: stateMirror.deploymentId is required when a plugin uses state sharing: lowercase letters, digits and \"-\", at most 48 characters, got %q" $name (($root.Values.stateMirror | default dict).deploymentId | default "")) -}}
{{- end -}}
{{- $sm := $root.Values.stateMirror | default dict -}}
{{- if not (and $sm.backend $sm.metricsPort $sm.viewSizeLimit $sm.image $sm.image.repository $sm.startupProbe $sm.livenessProbe) -}}
{{- fail "stateMirror settings are incomplete. Supply the current chart defaults and installation overrides when enabling sharing on an older release." -}}
{{- end -}}
{{- if and (or $plugin.publishers $own.classifierConfigMap) (ne ($plugin.strategy | default "Recreate") "Recreate") -}}
{{- fail (printf "plugin %s: publishers and custom classifiers require strategy Recreate to prevent overlapping writers" $name) -}}
{{- end -}}
{{- if not (regexMatch $nameRule $k8sName) -}}
{{- fail (printf "plugin %s: the Kubernetes name %q is the owner name of its state, so it must be lowercase letters, digits and \"-\", at most 48 characters" $name $k8sName) -}}
{{- end -}}
{{- /* 14: two plugin names that give one Kubernetes name would share one owner */ -}}
{{- range $other, $otherPlugin := $root.Values.plugins.entries -}}
{{- /* Only an entry that gets a workload, as in the Deployment template. */ -}}
{{- $otherEnabled := true -}}{{- if hasKey $otherPlugin "enabled" -}}{{- $otherEnabled = $otherPlugin.enabled -}}{{- end -}}
{{- if and $otherEnabled $otherPlugin.image $otherPlugin.tag (ne $other $name) (eq ($other | replace "_" "-") $k8sName) -}}
{{- fail (printf "plugin %s: the plugin names %q and %q give the same Kubernetes name %q" $name $name $other $k8sName) -}}
{{- end -}}
{{- end -}}
{{- /* 14: the sidecar shares the pod network with the plugin */ -}}
{{- $ports := list -}}
{{- if $plugin.port -}}{{- $ports = append $ports (toString $plugin.port) -}}{{- end -}}
{{- if $plugin.healthPort -}}{{- $ports = append $ports (toString $plugin.healthPort) -}}{{- end -}}
{{- range $plugin.ports | default list -}}{{- $ports = append $ports (toString .) -}}{{- end -}}
{{- if has (toString $root.Values.stateMirror.metricsPort) $ports -}}
{{- fail (printf "plugin %s: stateMirror.metricsPort %v is also a port of the plugin; they share the pod network" $name $root.Values.stateMirror.metricsPort) -}}
{{- end -}}
{{- /* 14: the chart renders the exports; an own classifier would ignore them */ -}}
{{- if and $own.classifierConfigMap $plugin.publishers -}}
{{- fail (printf "plugin %s: publishers cannot be used with stateMirror.classifierConfigMap; put the exports in that ConfigMap" $name) -}}
{{- end -}}
{{- /* 7, 8, 9, 10: publishers */ -}}
{{- $pubNames := list -}}
{{- $pubPaths := list -}}
{{- range $i, $pub := $plugin.publishers -}}
{{- if eq $pub.name "state-mirror" -}}
{{- fail (printf "plugin %s: publishers[%d]: the name \"state-mirror\" is reserved for the control objects" $name $i) -}}
{{- end -}}
{{- if has $pub.name $pubNames -}}
{{- fail (printf "plugin %s: publishers[%d]: the name %q is used twice" $name $i $pub.name) -}}
{{- end -}}
{{- $pubNames = append $pubNames $pub.name -}}
{{- $path := clean $pub.path -}}
{{- if not (or (eq $path "/config") (hasPrefix "/config/" $path) (eq $path "/data") (hasPrefix "/data/" $path)) -}}
{{- fail (printf "plugin %s: publishers[%d] (%s): path %q must be /config, /data or inside one of them (the only volumes the plugin and the state-mirror containers share)" $name $i $pub.name $pub.path) -}}
{{- end -}}
{{- range $other := $pubPaths -}}
{{- if or (eq $path $other) (hasPrefix (printf "%s/" $other) $path) (hasPrefix (printf "%s/" $path) $other) -}}
{{- fail (printf "plugin %s: publishers[%d] (%s): path %q overlaps the path %q of another publisher" $name $i $pub.name $path $other) -}}
{{- end -}}
{{- end -}}
{{- $pubPaths = append $pubPaths $path -}}
{{- end -}}
{{- /* 2, 3, 4, 5, 6: subscribers */ -}}
{{- $subNames := list -}}
{{- $mounts := list -}}
{{- range $i, $sub := $plugin.subscribers -}}
{{- if not $sub.mountPath -}}
{{- fail (printf "plugin %s: subscribers[%d] (%s) needs a mountPath, also when it is not required: the directory the plugin reads the import from" $name $i $sub.name) -}}
{{- end -}}
{{- if has $sub.name $subNames -}}
{{- fail (printf "plugin %s: subscribers[%d]: the name %q is used twice" $name $i $sub.name) -}}
{{- end -}}
{{- $subNames = append $subNames $sub.name -}}
{{- with $sub.notify -}}
{{- if and .enabled (not .url) -}}
{{- fail (printf "plugin %s: subscribers[%d] (%s): notify.url is required when notify.enabled is true" $name $i $sub.name) -}}
{{- end -}}
{{- if hasKey . "url" -}}
{{- $port := trimPrefix ":" (regexFind ":[0-9]+" .url) | atoi -}}
{{- $loopback := regexMatch "(?i)^http://(127[.]0[.]0[.]1|localhost):[0-9]+([/?].*)?$" .url -}}
{{- if or (not $loopback) (lt $port 1) (gt $port 65535) (not (regexMatch "^[!-~]+$" .url)) (contains "@" .url) (contains "#" .url) (contains "\\" .url) -}}
{{- fail (printf "plugin %s: subscribers[%d] (%s): notify.url must be http://127.0.0.1:<port> or http://localhost:<port> with port 1-65535 and an optional ASCII path and query" $name $i $sub.name) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- $mount := toString $sub.mountPath -}}
{{- if not (regexMatch "^/[^\\s]*[^/\\s]$" $mount) -}}
{{- fail (printf "plugin %s: subscribers[%d] (%s): mountPath %q must be an absolute path without a trailing \"/\"" $name $i $sub.name $mount) -}}
{{- end -}}
{{- /* The overlap checks compare strings: "/opt/../config" is /config. */ -}}
{{- if ne (clean $mount) $mount -}}
{{- fail (printf "plugin %s: subscribers[%d] (%s): mountPath %q must be a clean path, without \".\", \"..\" or \"//\" (it is %q)" $name $i $sub.name $mount (clean $mount)) -}}
{{- end -}}
{{- range $volume := list "/config" "/data" "/log" -}}
{{- if or (eq $mount $volume) (hasPrefix (printf "%s/" $volume) $mount) (hasPrefix (printf "%s/" $mount) $volume) -}}
{{- fail (printf "plugin %s: subscribers[%d] (%s): mountPath %q overlaps %s, a volume of the plugin" $name $i $sub.name $mount $volume) -}}
{{- end -}}
{{- end -}}
{{- range $other := $mounts -}}
{{- if or (eq $mount $other) (hasPrefix (printf "%s/" $other) $mount) (hasPrefix (printf "%s/" $mount) $other) -}}
{{- fail (printf "plugin %s: subscribers[%d] (%s): mountPath %q overlaps the mountPath %q of another subscriber" $name $i $sub.name $mount $other) -}}
{{- end -}}
{{- end -}}
{{- $mounts = append $mounts $mount -}}
{{- end -}}
{{- end }}

{{/*
The classifier of one plugin (schemaVersion 2). The owner is plugin:<Kubernetes
name of the plugin>. An import's view is /views/<import name>; /views is the
directory given to the engine in STATE_MIRROR_VIEW_ROOTS. Arguments: root, name,
k8sName, plugin.
*/}}
{{- define "ufm-plugin.stateMirror.classifier" -}}
{{- $id := required "stateMirror.deploymentId is required when a plugin uses state sharing" (.root.Values.stateMirror | default dict).deploymentId -}}
{{- $doc := dict "schemaVersion" 2 "deploymentId" $id "owner" (printf "plugin:%s" .k8sName) -}}
{{- with (.plugin.stateMirror | default dict).retiredExports -}}
{{- $_ := set $doc "retiredExports" . -}}
{{- end -}}
{{- $name := .name -}}
{{- if .plugin.publishers -}}
{{- $exports := list -}}
{{- range .plugin.publishers -}}
{{- $handler := .handler | default "directory" -}}
{{- /* sharedRoot stands for the export root: the directory itself, or the
       directory of a single file (the engine appends the file name). */ -}}
{{- $rootPath := ternary (clean .path) (dir (clean .path)) (eq $handler "directory") -}}
{{- $export := dict "name" .name "source" (clean .path) "sharedRoot" (include "ufm-plugin.stateMirror.sharedRoot" (dict "path" $rootPath "name" $name)) "handler" $handler -}}
{{- if ne $handler "directory" -}}{{- $_ := set $export "key" "file" -}}{{- end -}}
{{- if .recursive -}}{{- $_ := set $export "recursive" true -}}{{- end -}}
{{- $exports = append $exports $export -}}
{{- end -}}
{{- $_ := set $doc "exports" $exports -}}
{{- end -}}
{{- if .plugin.subscribers -}}
{{- $imports := list -}}
{{- range .plugin.subscribers -}}
{{- $import := dict "name" .name "from" (printf "%s/%s" (.owner | default "ufm") .export) "destination" (printf "/views/%s" .name) "required" (.required | default false) -}}
{{- if .include -}}{{- $_ := set $import "include" .include -}}{{- end -}}
{{- if hasKey . "fileMode" -}}{{- $_ := set $import "fileMode" (toString .fileMode) -}}{{- end -}}
{{- if hasKey . "notify" -}}{{- $_ := set $import "notify" .notify -}}{{- end -}}
{{- $imports = append $imports $import -}}
{{- end -}}
{{- $_ := set $doc "imports" $imports -}}
{{- end -}}
{{- toYaml $doc -}}
{{- end }}

{{/*
Hash that changes when a classifier change would be refused at reload (the
schema version, the deployment ID, the owner, whether there is a publisher at
all, and the path of each publisher). It replaces the pod for those changes.
A publisher's stored state is kept under its name, so a new path under the same
name moves the state, which only a restore can do: the sidecar refuses it.
Directory keys are relative to the directory. Single-file publishers use
the stable member key "file" within their export, including across renames.
Adding or removing a publisher also replaces the pod. Arguments: root,
k8sName, plugin.
*/}}
{{- define "ufm-plugin.stateMirror.restartKey" -}}
{{- $paths := list -}}
{{- range .plugin.publishers -}}
{{- $paths = append $paths (printf "%s=%s" .name (clean .path)) -}}
{{- end -}}
{{- printf "3|%s|%s|%t|%s" ((.root.Values.stateMirror | default dict).deploymentId | default "") .k8sName (not (empty .plugin.publishers)) (sortAlpha $paths | join ",") | sha256sum -}}
{{- end }}

{{/*
Storage backend env of the restore and mirror containers. Arguments: root,
plugin. The Redis account of the plugin (stateMirror.redis) wins over the
chart-wide redis.external values.
*/}}
{{- define "ufm-plugin.stateMirror.storageEnv" -}}
{{- $root := .root -}}
{{- $sm := $root.Values.stateMirror -}}
{{- $own := (.plugin.stateMirror | default dict).redis | default dict -}}
{{- $ext := ($root.Values.redis | default dict).external | default dict -}}
{{- $username := $own.username | default $ext.username -}}
{{- $secret := $own.existingSecret | default $ext.existingSecret -}}
{{- $secretKey := $ext.existingSecretPasswordKey | default "redis-password" -}}
{{- /* A plugin's own key also applies to the chart-wide Secret, which can hold
       one password per Redis user. */ -}}
{{- if $own.existingSecret }}{{- $secretKey = $own.existingSecretPasswordKey | default "redis-password" }}{{- else }}{{- $secretKey = $own.existingSecretPasswordKey | default $secretKey }}{{- end -}}
- name: STATE_MIRROR_BACKEND
  value: {{ $sm.backend | quote }}
{{- if eq $sm.backend "configmap" }}
- name: STATE_MIRROR_NAMESPACE
  valueFrom:
    fieldRef:
      fieldPath: metadata.namespace
{{- else if eq $sm.backend "redis" }}
{{- if $ext.sentinelHosts }}
- name: REDIS_SENTINEL_HOSTS
  value: {{ join "," $ext.sentinelHosts | quote }}
- name: REDIS_MASTER_NAME
  value: {{ required "redis.external.masterName is required when redis.external.sentinelHosts is set" $ext.masterName | quote }}
{{- else }}
- name: REDIS_HOST
  value: {{ required "redis.external.host is required when stateMirror.backend=redis and no redis.external.sentinelHosts are given" $ext.host | quote }}
- name: REDIS_PORT
  value: {{ $ext.port | default 6379 | quote }}
{{- end }}
{{- if $username }}
- name: REDIS_USERNAME
  value: {{ $username | quote }}
{{- end }}
{{- if $secret }}
- name: REDIS_PASSWORD
  valueFrom:
    secretKeyRef:
      name: {{ $secret }}
      key: {{ $secretKey }}
{{- end }}
{{- if $ext.sentinelUsername }}
- name: REDIS_SENTINEL_USERNAME
  value: {{ $ext.sentinelUsername | quote }}
{{- end }}
{{- if $ext.existingSentinelSecret }}
- name: REDIS_SENTINEL_PASSWORD
  valueFrom:
    secretKeyRef:
      name: {{ $ext.existingSentinelSecret }}
      key: {{ $ext.existingSentinelSecretPasswordKey | default "redis-password" }}
{{- end }}
{{- if ((($root.Values.redis | default dict).tls | default dict).enabled) }}
- name: REDIS_USE_TLS
  value: "true"
- name: REDIS_CA_CERT
  value: "/opt/ufm/redis-tls/ca.crt"
{{- end }}
{{- else }}
{{- fail (printf "stateMirror.backend must be \"configmap\" or \"redis\", got %q" $sm.backend) }}
{{- end }}
{{- end }}

{{/* Env shared by the restore container and the mirror sidecar. Arguments: root, name, k8sName, plugin. */}}
{{- define "ufm-plugin.stateMirror.env" -}}
{{- $sm := .root.Values.stateMirror -}}
- name: CLASSIFIER_PATH
  value: /etc/state_mirror/state_mirror.yaml
- name: UFM_VERSION
  valueFrom:
    configMapKeyRef:
      name: {{ .root.Values.ufmFullname }}-config
      key: UFM_VERSION
- name: STATE_MIRROR_GIT_SHA
  value: {{ $sm.image.tag | quote }}
- name: STATE_MIRROR_DEPLOYMENT_ID
  value: {{ $sm.deploymentId | quote }}
- name: STATE_MIRROR_CLAIMANT
  value: {{ include "ufm-plugin.stateMirror.claimant" . | quote }}
- name: STATE_MIRROR_VIEW_ROOTS
  value: /views
- name: STATE_MIRROR_LOG_TO_FILE
  value: "false"
{{ include "ufm-plugin.stateMirror.storageEnv" (dict "root" .root "plugin" .plugin) }}
{{- end }}

{{/* Name of the plugin's ServiceAccount, Role and RoleBinding (ConfigMap backend). Arguments: root, k8sName. */}}
{{- define "ufm-plugin.stateMirror.serviceAccountName" -}}
{{- printf "%s-plugin-%s-state-mirror" .root.Values.ufmFullname .k8sName -}}
{{- end }}

{{/*
Mounts shared by the restore container and the sidecar, and by no other
container of the pod: the classifier, the Redis CA and, for the ConfigMap
backend, the Kubernetes API token. Argument: root.
*/}}
{{- define "ufm-plugin.stateMirror.commonMounts" -}}
- name: state-mirror-classifier
  mountPath: /etc/state_mirror
  readOnly: true
{{- if eq .Values.stateMirror.backend "configmap" }}
- name: state-mirror-sa-token
  mountPath: /var/run/secrets/kubernetes.io/serviceaccount
  readOnly: true
{{- end }}
{{- if and (eq .Values.stateMirror.backend "redis") ((.Values.redis | default dict).tls | default dict).enabled }}
- name: redis-tls
  mountPath: /opt/ufm/redis-tls
  readOnly: true
{{- end }}
{{- end }}

{{/*
The two init containers of a plugin that uses state sharing, in this order:
state-mirror-restore (puts the stored files back, then ends) and state-mirror
(native sidecar: publishes the exports and fills the views). Arguments: root,
name, k8sName, plugin.
*/}}
{{- define "ufm-plugin.stateMirror.containers" -}}
{{- $sm := .root.Values.stateMirror -}}
{{- $image := printf "%s:%s" $sm.image.repository (required "stateMirror.image.tag is required when a plugin uses state sharing" $sm.image.tag) -}}
- name: state-mirror-restore
  image: {{ $image | quote }}
  imagePullPolicy: {{ $sm.image.pullPolicy }}
  command: ["python", "-m", "state_mirror.restore"]
  env:
    {{- include "ufm-plugin.stateMirror.env" . | nindent 4 }}
    {{- with $sm.restoreOwners }}
    - name: STATE_MIRROR_RESTORE_OWNERS
      value: {{ join "," . | quote }}
    {{- end }}
  volumeMounts:
    - name: plugin-config
      mountPath: /config
    - name: plugin-data
      mountPath: /data
    {{- include "ufm-plugin.stateMirror.commonMounts" .root | nindent 4 }}
  securityContext:
    privileged: false
    allowPrivilegeEscalation: false
    # root, so that a restored file gets the owner it was published with; it
    # overrides a pod-level runAsNonRoot, which would refuse to start it
    runAsUser: 0
    runAsNonRoot: false
  resources:
    {{- toYaml $sm.resources | nindent 4 }}
- name: state-mirror
  image: {{ $image | quote }}
  imagePullPolicy: {{ $sm.image.pullPolicy }}
  command: ["python", "-m", "state_mirror.mirror"]
  restartPolicy: Always
  env:
    {{- include "ufm-plugin.stateMirror.env" . | nindent 4 }}
    - name: STATE_MIRROR_METRICS_PORT
      value: {{ $sm.metricsPort | quote }}
    - name: STATE_MIRROR_SHUTDOWN_SECONDS
      value: {{ sub ((.plugin.stateMirror | default dict).terminationGracePeriodSeconds | default 30) 2 | quote }}
    - name: POD_UID
      valueFrom:
        fieldRef:
          fieldPath: metadata.uid
  ports:
    - name: state-mirror
      containerPort: {{ $sm.metricsPort }}
  {{- /* /ready waits for every required import, and the owner may not have
         published yet. With a required import the startup probe checks only
         that the sidecar runs, so its liveness probe guards it from then on,
         and the wait for /ready is the state-mirror-wait init container's,
         which has no time limit. */}}
  {{- $requiredImport := false -}}
  {{- range .plugin.subscribers -}}
  {{- if .required -}}{{- $requiredImport = true -}}{{- end -}}
  {{- end }}
  startupProbe:
    httpGet:
      path: {{ ternary "/healthz" "/ready" $requiredImport }}
      port: {{ $sm.metricsPort }}
    {{- toYaml $sm.startupProbe | nindent 4 }}
  livenessProbe:
    httpGet:
      path: /healthz
      port: {{ $sm.metricsPort }}
    {{- toYaml $sm.livenessProbe | nindent 4 }}
  readinessProbe:
    httpGet:
      path: /ready
      port: {{ $sm.metricsPort }}
    periodSeconds: 10
  volumeMounts:
    - name: plugin-config
      mountPath: /config
      readOnly: true
    - name: plugin-data
      mountPath: /data
      readOnly: true
    - name: state-mirror-views
      mountPath: /views
    {{- include "ufm-plugin.stateMirror.commonMounts" .root | nindent 4 }}
  securityContext:
    privileged: false
    allowPrivilegeEscalation: false
    runAsUser: {{ $sm.runAsUser | int }}
    {{- if eq ($sm.runAsUser | int) 0 }}
    runAsNonRoot: false
    {{- end }}
  resources:
    {{- toYaml $sm.resources | nindent 4 }}
{{- if $requiredImport }}
- name: state-mirror-wait
  image: {{ $image | quote }}
  imagePullPolicy: {{ $sm.image.pullPolicy }}
  command: ["python", "-m", "state_mirror.wait_ready"]
  env:
    - name: STATE_MIRROR_METRICS_PORT
      value: {{ $sm.metricsPort | quote }}
  securityContext:
    privileged: false
    allowPrivilegeEscalation: false
    runAsUser: 65534
    runAsNonRoot: true
  resources:
    {{- toYaml $sm.resources | nindent 4 }}
{{- end }}
{{- end }}
