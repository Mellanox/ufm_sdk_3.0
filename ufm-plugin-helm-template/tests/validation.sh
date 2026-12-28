#!/usr/bin/env bash
# Rules for the state sharing values (ufm-plugin.stateMirror.validate): each wrong
# use must stop the render with a message that says what is wrong, and valid
# values must still render. Needs only helm; run it from anywhere:
#
#   ufm-plugin-helm-template/tests/validation.sh
set -u

CHART="$(cd "$(dirname "$0")/.." && pwd)"
VALUES="${CHART}/ci-values-state-sharing.yaml"
PASS=0
FAIL=0

# bad <description> <expected message> <helm args...>
bad() {
  local desc="$1" expected="$2"
  shift 2
  local out
  if out=$(helm template test "${CHART}" -f "${VALUES}" -n ufm-enterprise "$@" 2>&1); then
    echo "  FAIL: ${desc} (rendered)"
    FAIL=$((FAIL + 1))
  elif echo "${out}" | grep -qF -- "${expected}"; then
    echo "  PASS: ${desc}"
    PASS=$((PASS + 1))
  else
    echo "  FAIL: ${desc} (expected: ${expected})"
    echo "${out}" | head -3 | sed 's/^/        /'
    FAIL=$((FAIL + 1))
  fi
}

# good <description> <helm args...>
good() {
  local desc="$1"
  shift
  if helm template test "${CHART}" -f "${VALUES}" -n ufm-enterprise "$@" >/dev/null 2>&1; then
    echo "  PASS: ${desc}"
    PASS=$((PASS + 1))
  else
    echo "  FAIL: ${desc} (did not render)"
    FAIL=$((FAIL + 1))
  fi
}

# renders <description> <regex> <helm args...>: renders, and a line of the output matches
renders() {
  local desc="$1" expected="$2"
  shift 2
  local out
  if ! out=$(helm template test "${CHART}" -f "${VALUES}" -n ufm-enterprise "$@" 2>&1); then
    echo "  FAIL: ${desc} (did not render)"
    echo "${out}" | head -3 | sed 's/^/        /'
    FAIL=$((FAIL + 1))
  elif echo "${out}" | grep -qE -- "${expected}"; then
    echo "  PASS: ${desc}"
    PASS=$((PASS + 1))
  else
    echo "  FAIL: ${desc} (no line matches: ${expected})"
    FAIL=$((FAIL + 1))
  fi
}

SUBS='plugins.entries.plugin_subs.subscribers'
PUBS='plugins.entries.plugin_subs.publishers'
sub() { # sub <name> <mountPath>
  printf '{"name":"%s","export":"opensm","mountPath":"%s"}' "$1" "$2"
}
pub() { # pub <name> <path>
  printf '{"name":"%s","path":"%s"}' "$1" "$2"
}

echo "--- 1: the deployment ID and the owner name"
bad "no deployment ID" "stateMirror.deploymentId is required" --set stateMirror.deploymentId=
bad "bad deployment ID" "stateMirror.deploymentId is required" --set stateMirror.deploymentId=Fabric_A
bad "deployment ID of 49 characters" "stateMirror.deploymentId is required" \
  --set "stateMirror.deploymentId=$(printf 'a%.0s' $(seq 1 49))"
bad "plugin name too long for an owner" "is the owner name of its state" \
  --set-json "plugins.entries={\"$(printf 'a%.0s' $(seq 1 49))\":{\"image\":\"x\",\"tag\":\"1\",\"subscribers\":[$(sub a /opt/a)]}}"

echo "--- 2, 3, 4, 5, 6: subscribers"
bad "two subscribers with one name" "the name \"a\" is used twice" \
  --set-json "${SUBS}=[$(sub a /opt/a),$(sub a /opt/b)]"
bad "equal mountPath" "overlaps the mountPath" --set-json "${SUBS}=[$(sub a /opt/a),$(sub b /opt/a)]"
bad "mountPath inside another" "overlaps the mountPath" --set-json "${SUBS}=[$(sub a /opt/a),$(sub b /opt/a/b)]"
bad "mountPath above another" "overlaps the mountPath" --set-json "${SUBS}=[$(sub a /opt/a/b),$(sub b /opt/a)]"
bad "relative mountPath" "must be an absolute path" --set-json "${SUBS}=[$(sub a opt/a)]"
bad "mountPath with a trailing slash" "must be an absolute path" --set-json "${SUBS}=[$(sub a /opt/a/)]"
bad "mountPath is /config" "overlaps /config" --set-json "${SUBS}=[$(sub a /config)]"
bad "mountPath inside /data" "overlaps /data" --set-json "${SUBS}=[$(sub a /data/x)]"
bad "mountPath inside /log" "overlaps /log" --set-json "${SUBS}=[$(sub a /log/x)]"
bad "mountPath is /" "must be an absolute path" --set-json "${SUBS}=[$(sub a /)]"
bad "no mountPath, required" "needs a mountPath" \
  --set-json "${SUBS}=[{\"name\":\"a\",\"export\":\"e\",\"required\":true}]"
bad "no mountPath, not required" "needs a mountPath" \
  --set-json "${SUBS}=[{\"name\":\"a\",\"export\":\"e\",\"required\":false}]"

echo "--- 7, 8, 9, 10: publishers"
bad "publisher named state-mirror" "is reserved" --set-json "${PUBS}=[$(pub state-mirror /config)]"
bad "two publishers with one name" "the name \"x\" is used twice" \
  --set-json "${PUBS}=[$(pub x /config),$(pub x /data)]"
bad "equal publisher paths" "overlaps the path" --set-json "${PUBS}=[$(pub x /config),$(pub y /config)]"
bad "publisher path inside another" "overlaps the path" --set-json "${PUBS}=[$(pub x /data),$(pub y /data/r)]"
bad "publisher path above another" "overlaps the path" --set-json "${PUBS}=[$(pub x /data/r),$(pub y /data)]"
bad "handler that is not known" "handler" \
  --set-json "${PUBS}=[{\"name\":\"x\",\"path\":\"/config\",\"handler\":\"tar\"}]"
bad "publisher path outside /config and /data" "must be /config, /data or inside one of them" \
  --set-json "${PUBS}=[$(pub x /etc)]"
bad "publisher path in /log" "must be /config, /data or inside one of them" \
  --set-json "${PUBS}=[$(pub x /log)]"

echo "--- 12, 14: modes, ports, names"
bad "state sharing with the PVC mode" "state sharing needs ufmFiles.mode=configmap" --set ufmFiles.mode=pvc
bad "publishers with an own classifier" "publishers cannot be used with stateMirror.classifierConfigMap" \
  --set plugins.entries.plugin_both.stateMirror.classifierConfigMap=mine
bad "metrics port is a plugin port" "also a port of the plugin" --set stateMirror.metricsPort=8080
bad "metrics port is an extra plugin port" "also a port of the plugin" \
  --set stateMirror.metricsPort=9090 --set-json 'plugins.entries.plugin_subs.ports=[9090]'
bad "two plugin names, one Kubernetes name" "give the same Kubernetes name" \
  --set-json 'plugins.entries.plugin-subs={"image":"x","tag":"1","port":8090}'

echo "--- a mountPath is compared as a clean path"
bad "mountPath through .." "must be a clean path" --set-json "${SUBS}=[$(sub a /opt/../config)]"
bad "mountPath with ." "must be a clean path" --set-json "${SUBS}=[$(sub a /opt/./a)]"
bad "mountPath with //" "must be a clean path" --set-json "${SUBS}=[$(sub a /opt//a)]"

echo "--- the rules also run with an own classifier ConfigMap"
bad "duplicate subscriber with an own classifier" "is used twice" \
  --set plugins.entries.plugin_subs.stateMirror.classifierConfigMap=mine \
  --set-json "${SUBS}=[$(sub a /opt/a),$(sub a /opt/b)]"
bad "overlapping mounts with an own classifier" "overlaps the mountPath" \
  --set plugins.entries.plugin_subs.stateMirror.classifierConfigMap=mine \
  --set-json "${SUBS}=[$(sub a /opt/a),$(sub b /opt/a/b)]"

echo "--- subscriber notifications"
if helm lint "$CHART" -f "$CHART/ci-values-notify.yaml"; then
  echo "  PASS: lint notification values"
  PASS=$((PASS + 1))
else
  echo "  FAIL: lint notification values"
  FAIL=$((FAIL + 1))
fi
notify_sub() {
  printf '[{"name":"opensm","export":"opensm","mountPath":"/opt/opensm","notify":%s}]' "$1"
}
bad "enabled hook without URL" "notify.url is required when notify.enabled is true" \
  --set-json "$SUBS=$(notify_sub '{"enabled":true}')"
for url in 'http://example.org:8080/reload' 'https://localhost:8080/' \
  'http://localhost' 'http://localhost:0' 'http://127.0.0.1:65536' \
  'http://127.0.0.1:80.example.org' 'http://localhost:80@other' \
  'http://127.0.0.1:80/#fragment' 'http://localhost:80/a b'; do
  printf -v hook '{"enabled":true,"url":"%s"}' "$url"
  bad "reject $url" "notify.url must be http://127.0.0.1:<port> or http://localhost:<port>" \
    --set-json "$SUBS=$(notify_sub "$hook")"
done
bad "enabled hook with empty events" "subscribers.0.notify" \
  --set-json "$SUBS=$(notify_sub '{"enabled":true,"url":"http://localhost:8080","events":[]}')"
good "disabled hook without URL or events" \
  --set-json "$SUBS=$(notify_sub '{"enabled":false,"events":[]}')"
good "localhost with an explicit port" \
  --set-json "$SUBS=$(notify_sub '{"enabled":true,"url":"http://localhost:65535/reload"}')"
bad "unsupported method" "notify.method" \
  --set-json "$SUBS=$(notify_sub '{"method":"GET"}')"
bad "timeout exceeds the engine limit" "notify.timeoutSeconds" \
  --set-json "$SUBS=$(notify_sub '{"timeoutSeconds":61}')"
renders "notification URL in the generated import" 'url: http://127\.0\.0\.1:8080/reload\?source=opensm$' \
  -f "$CHART/ci-values-notify.yaml" -s templates/plugin-state-mirror-classifier.yaml

echo "--- valid values still render"
good "the CI values"
good "a disabled entry with the same Kubernetes name" \
  --set-json 'plugins.entries.plugin-subs={"image":"x","tag":"1","enabled":false}'
good "sibling mountPaths" --set-json "${SUBS}=[$(sub a /opt/a),$(sub b /opt/ab)]"
good "a mountPath next to a volume name" --set-json "${SUBS}=[$(sub a /configs),$(sub b /database)]"
good "sibling publisher paths" --set-json "${PUBS}=[$(pub x /data/a),$(pub y /data/ab)]"
good "an own classifier with subscribers" \
  --set plugins.entries.plugin_subs.stateMirror.classifierConfigMap=mine
good "a plugin that does not use state sharing is not checked" \
  --set-json 'plugins.entries.plugin_plain.ports=[9090]' --set stateMirror.metricsPort=9100

echo "--- what the classifier says"
renders "a file publisher's sharedRoot is its directory" \
  "sharedRoot: /opt/ufm/files/conf/plugins/plugin_subs$" \
  --set-json "${PUBS}=[{\"name\":\"s\",\"path\":\"/config/settings.ini\",\"handler\":\"blob\"}]"

key() { # key <helm args...>: the restart key of plugin_subs
  helm template test "${CHART}" -f "${VALUES}" -n ufm-enterprise \
    -s templates/plugin-deployment.yaml "$@" 2>/dev/null |
    awk '/^  name: .*-plugin-subs$/ {found=1} found && /restart-key/ {print $2; exit}'
}
same_key() { # same_key <description> <yes|no> <helm args...>
  local desc="$1" want="$2"
  shift 2
  local base other
  base=$(key --set-json "${PUBS}=[$(pub x /data/a)]")
  other=$(key "$@")
  if { [ "${want}" = yes ] && [ "${base}" = "${other}" ]; } ||
    { [ "${want}" = no ] && [ -n "${other}" ] && [ "${base}" != "${other}" ]; }; then
    echo "  PASS: ${desc}"
    PASS=$((PASS + 1))
  else
    echo "  FAIL: ${desc} (${base} / ${other})"
    FAIL=$((FAIL + 1))
  fi
}

echo "--- upgrade, publication and shutdown"
bad "rolling publisher" "require strategy Recreate" --set plugins.entries.plugin_both.strategy=RollingUpdate
bad "rolling custom classifier" "require strategy Recreate" --set plugins.entries.plugin_subs.strategy=RollingUpdate --set plugins.entries.plugin_subs.stateMirror.classifierConfigMap=custom
good "subscriber rolling upgrade" --set plugins.entries.plugin_subs.strategy=RollingUpdate
good "unrelated rolling upgrade" --set plugins.entries.plugin_plain.strategy=RollingUpdate
good "legacy chart without sharing maps" --set stateMirror=null --set redis=null --set plugins.entries.plugin_both.enabled=false --set plugins.entries.plugin_subs.enabled=false
good "ConfigMaps without Redis settings" --set redis=null
bad "missing sharing map" "stateMirror.deploymentId is required" --set stateMirror=null
bad "missing image settings" "stateMirror settings are incomplete" --set stateMirror.image=null
bad "missing Redis host" "redis.external.host is required" --set stateMirror.backend=redis --set redis=null
renders "custom termination grace" "terminationGracePeriodSeconds: 75$" --set plugins.entries.plugin_both.stateMirror.terminationGracePeriodSeconds=75
renders "sidecar reserves exit time" 'value: "73"$' --set plugins.entries.plugin_both.stateMirror.terminationGracePeriodSeconds=75
bad "zero grace" "terminationGracePeriodSeconds" --set plugins.entries.plugin_both.stateMirror.terminationGracePeriodSeconds=0
for kind in blob atomic_blob sqlite; do
  renders "stable file key for ${kind}" "key: file$" -s templates/plugin-state-mirror-classifier.yaml \
    --set-json "${PUBS}=[{\"name\":\"s\",\"path\":\"/config/settings.ini\",\"handler\":\"${kind}\"}]"
done

echo "--- the restart key"
same_key "an unchanged publisher keeps the key" yes --set-json "${PUBS}=[$(pub x /data/a)]"
same_key "a moved publisher replaces the pod" no --set-json "${PUBS}=[$(pub x /data/b)]"

echo "--- a pod-level runAsNonRoot"
renders "the restore container may run as root" "runAsNonRoot: false" \
  --set-json 'podSecurityContext={"runAsNonRoot":true,"runAsUser":1000}'
renders "a sidecar with a plugin UID stays non-root" "runAsUser: 1000$" \
  --set-json 'podSecurityContext={"runAsNonRoot":true,"runAsUser":1000}' --set stateMirror.runAsUser=1000

echo "--- the Redis password of a plugin"
renders "a plugin's key applies to the chart-wide Secret" "key: ndt-password$" \
  --set stateMirror.backend=redis --set redis.external.host=r --set redis.external.existingSecret=redis-users \
  --set plugins.entries.plugin_subs.stateMirror.redis.username=ndt \
  --set plugins.entries.plugin_subs.stateMirror.redis.existingSecretPasswordKey=ndt-password

echo "--- the Role of a plugin"
renders "an own classifier may import: its Role can watch" \
  'verbs: \["get", "list", "watch",' -s templates/plugin-state-mirror-rbac.yaml \
  --set plugins.entries.plugin_subs.stateMirror.classifierConfigMap=mine \
  --set-json "${SUBS}=[]" --set-json 'plugins.entries.plugin_both.enabled=false'

echo "--- import startup"
renders "the plugin waits in an init container" "name: state-mirror-wait$"

# Only the sidecar's startupProbe.httpGet.path counts. Its liveness and
# readiness probes always contain /healthz and /ready, respectively.
startup_path() {
  local plugin="$1" expected="$2" actual
  actual=$(helm template test "${CHART}" -f "${VALUES}" -n ufm-enterprise \
    -s templates/plugin-deployment.yaml | awk -v plugin="$plugin" '
      /^  name: / { selected = ($2 ~ ("-plugin-" plugin "$")) }
      /^      [^ ]/ { init = ($1 == "initContainers:") }
      /^        - / { sidecar = (init && $2 == "name:" && $3 == "state-mirror") }
      /^          [^ ]/ { startup = (sidecar && $1 == "startupProbe:") }
      /^            [^ ]/ { http = (startup && $1 == "httpGet:") }
      selected && init && sidecar && startup && http && /^              path: / { print $2 }
    ')
  if [ "$actual" = "$expected" ]; then
    echo "  PASS: $plugin sidecar startup probe uses $expected"
    PASS=$((PASS + 1))
  else
    echo "  FAIL: $plugin sidecar startup probe expected $expected, got ${actual:-no path}"
    FAIL=$((FAIL + 1))
  fi
}
startup_path plugin-both /healthz  # required import
startup_path plugin-subs /ready    # optional import

echo ""
echo "Validation rules: ${PASS} passed, ${FAIL} failed"
[ "${FAIL}" -eq 0 ]
