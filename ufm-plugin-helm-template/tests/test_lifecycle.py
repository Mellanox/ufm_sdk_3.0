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

"""Render lifecycle operations together with their actual access and inputs."""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

CHART = Path(__file__).resolve().parents[1]
HELM = os.environ.get("HELM") or shutil.which("helm")
pytestmark = pytest.mark.skipif(not HELM, reason="Helm is required for chart rendering")


def render(*extra, release="test"):
    result = subprocess.run(
        [
            HELM,
            "template",
            release,
            str(CHART),
            "-n",
            "ufm-enterprise",
            "-f",
            str(CHART / "ci-values-state-sharing.yaml"),
            *extra,
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    return [doc for doc in yaml.safe_load_all(result.stdout) if doc]


def jobs(docs):
    return {
        doc["metadata"]["annotations"]["helm.sh/hook"]: doc for doc in docs if doc["kind"] == "Job"
    }


def test_stop_happens_before_regular_release_resources_are_removed():
    docs = render()
    hook = jobs(docs)["pre-delete"]
    spec = hook["spec"]["template"]["spec"]
    stop = spec["initContainers"][0]
    assert stop["command"] == ["python", "-m", "state_mirror.lifecycle"]
    assert stop["args"][0] == "stop"
    assert "--keep-workload" not in stop["args"]
    assert "app.kubernetes.io/instance=test,app.kubernetes.io/component=plugin" in stop["args"]
    assert hook["spec"]["backoffLimit"] == 0
    sa = next(
        doc
        for doc in docs
        if doc["kind"] == "ServiceAccount" and doc["metadata"]["name"] == spec["serviceAccountName"]
    )
    assert "pre-delete" in sa["metadata"]["annotations"]["helm.sh/hook"]
    assert int(sa["metadata"]["annotations"]["helm.sh/hook-weight"]) < 0
    # Normal workload access survives until the pre-delete hook has completed.
    regular = [
        doc for doc in docs if doc["kind"] == "Role" and "annotations" not in doc["metadata"]
    ]
    assert regular


def test_disabled_entries_stop_but_keep_claims_and_other_release_is_untouched():
    hook = jobs(render("--set", "plugins.entries.plugin_both.enabled=false"))["pre-upgrade"]
    spec = hook["spec"]["template"]["spec"]
    stop_args = spec["initContainers"][0]["args"]
    release_args = spec["containers"][0]["args"]
    assert "ufm-ufm-enterprise-plugin-plugin-both" not in stop_args
    assert "--keep-workload" not in stop_args
    assert "plugin:plugin-both" in release_args
    assert release_args[release_args.index("--claimant-prefix") + 1] == "ufm-enterprise/test/"


def test_removing_last_entry_still_stops_old_pods_and_releases_claims():
    hooks = jobs(render("--set-json", "plugins.entries={}"))
    before = hooks["pre-upgrade"]["spec"]["template"]["spec"]
    assert "--keep-workload" not in before["initContainers"][0]["args"]
    assert "--keep-owner" not in before["containers"][0]["args"]
    assert set(hooks) == {"pre-upgrade", "pre-delete", "post-delete"}


def test_post_delete_keeps_data_and_uses_independent_credentials():
    docs = render()
    hook = jobs(docs)["post-delete"]
    spec = hook["spec"]["template"]["spec"]
    assert hook["spec"]["ttlSecondsAfterFinished"] == 86400
    assert "hook-succeeded" not in hook["metadata"]["annotations"]["helm.sh/hook-delete-policy"]
    cleanup = spec["containers"][0]
    assert "initContainers" not in spec
    assert "release-claimants" in cleanup["args"]
    assert "--keep-owner" not in cleanup["args"]
    assert "purge" not in cleanup["args"]
    assert "WARNING: claim cleanup failed" in cleanup["args"][0]
    role = next(
        doc
        for doc in docs
        if doc["kind"] == "Role" and doc["metadata"]["name"] == spec["serviceAccountName"]
    )
    assert "post-delete" in role["metadata"]["annotations"]["helm.sh/hook"]
    assert all("delete" not in rule["verbs"] for rule in role["rules"])


def test_redis_cleanup_uses_external_global_credentials_and_tls():
    docs = render(
        "--set",
        "stateMirror.backend=redis",
        "--set",
        "redis.external.host=valkey",
        "--set",
        "redis.external.username=cleanup-user",
        "--set",
        "redis.external.existingSecret=index-auth",
        "--set",
        "redis.external.existingSentinelSecret=sentinel-auth",
        "--set",
        "redis.tls.enabled=true",
        "--set",
        "redis.tls.existingSecret=redis-ca",
        "--set",
        "plugins.entries.plugin_both.stateMirror.redis.existingSecret=plugin-auth",
    )
    spec = jobs(docs)["post-delete"]["spec"]["template"]["spec"]
    env = {entry["name"]: entry for entry in spec["containers"][0]["env"]}
    assert env["REDIS_USERNAME"]["value"] == "cleanup-user"
    assert env["REDIS_PASSWORD"]["valueFrom"]["secretKeyRef"]["name"] == "index-auth"
    assert env["REDIS_SENTINEL_PASSWORD"]["valueFrom"]["secretKeyRef"]["name"] == "sentinel-auth"
    assert spec["volumes"][0]["secret"]["secretName"] == "redis-ca"
    role = next(
        doc
        for doc in docs
        if doc["kind"] == "Role" and doc["metadata"]["name"] == spec["serviceAccountName"]
    )
    assert all("configmaps" not in rule["resources"] for rule in role["rules"])
    assert not any(doc["kind"] == "Secret" for doc in docs)


def test_long_release_names_keep_phase_names_distinct():
    docs = render(release="plugins-" + "x" * 45)
    names = [doc["metadata"]["name"] for doc in docs if doc["kind"] == "Job"]
    assert len(set(names)) == 3
    assert all(len(name) <= 63 for name in names)


def test_explicit_export_retirement_reaches_classifier():
    docs = render(
        "--set-json",
        "plugins.entries.plugin_both.stateMirror.retiredExports=" + json.dumps(["old-settings"]),
    )
    cm = next(
        doc
        for doc in docs
        if doc["kind"] == "ConfigMap"
        and doc["metadata"]["name"].endswith("plugin-both-state-mirror")
    )
    classifier = yaml.safe_load(cm["data"]["state_mirror.yaml"])
    assert classifier["retiredExports"] == ["old-settings"]


def test_retiring_last_export_still_starts_publisher_to_apply_retirement():
    plugin = {
        "image": "busybox",
        "tag": "1.36",
        "stateMirror": {"retiredExports": ["config"]},
    }
    docs = render("--set-json", "plugins.entries=" + json.dumps({"old_plugin": plugin}))
    deployment = next(doc for doc in docs if doc["kind"] == "Deployment")
    assert any(
        item["name"] == "state-mirror"
        for item in deployment["spec"]["template"]["spec"]["initContainers"]
    )
    cm = next(
        doc
        for doc in docs
        if doc["kind"] == "ConfigMap"
        and doc["metadata"]["name"].endswith("old-plugin-state-mirror")
    )
    classifier = yaml.safe_load(cm["data"]["state_mirror.yaml"])
    assert classifier["retiredExports"] == ["config"]


def test_all_lifecycle_jobs_honor_chart_scheduling_settings():
    node_selector = {"pool": "ufm"}
    tolerations = [
        {
            "key": "dedicated",
            "operator": "Equal",
            "value": "ufm",
            "effect": "NoSchedule",
        }
    ]
    affinity = {
        "nodeAffinity": {
            "preferredDuringSchedulingIgnoredDuringExecution": [
                {
                    "weight": 1,
                    "preference": {
                        "matchExpressions": [{"key": "pool", "operator": "In", "values": ["ufm"]}]
                    },
                }
            ]
        }
    }
    docs = render(
        "--set-json",
        "nodeSelector=" + json.dumps(node_selector),
        "--set-json",
        "tolerations=" + json.dumps(tolerations),
        "--set-json",
        "affinity=" + json.dumps(affinity),
    )
    for hook in jobs(docs).values():
        spec = hook["spec"]["template"]["spec"]
        assert spec["nodeSelector"] == node_selector
        assert spec["tolerations"] == tolerations
        assert spec["affinity"] == affinity


def test_removing_last_sharing_setting_does_not_keep_the_old_sharer_running():
    docs = render("--set-json", "plugins.entries.plugin_subs.subscribers=[]")
    args = jobs(docs)["pre-upgrade"]["spec"]["template"]["spec"]["initContainers"][0]["args"]
    assert "--state-mirror-only" in args  # avoids stopping ordinary plain plugins
    assert "ufm-ufm-enterprise-plugin-plugin-subs" not in args
    assert "--keep-workload" not in args


@pytest.mark.parametrize("selector_key", ["app.kubernetes.io/instance", "plugin-name"])
@pytest.mark.parametrize("with_node_affinity", [False, True])
def test_workload_pod_rules_do_not_block_lifecycle_jobs(selector_key, with_node_affinity):
    match_labels = {selector_key: "test" if selector_key.endswith("/instance") else "plugin-both"}
    term = {"labelSelector": {"matchLabels": match_labels}, "topologyKey": "kubernetes.io/hostname"}
    affinity = {
        "podAntiAffinity": {"requiredDuringSchedulingIgnoredDuringExecution": [term]},
        "podAffinity": {"requiredDuringSchedulingIgnoredDuringExecution": [term]},
    }
    node_affinity = {
        "requiredDuringSchedulingIgnoredDuringExecution": {
            "nodeSelectorTerms": [
                {"matchExpressions": [{"key": "pool", "operator": "In", "values": ["plugins"]}]},
            ]
        }
    }
    if with_node_affinity:
        affinity["nodeAffinity"] = node_affinity
    docs = render("--set-json", "affinity=" + json.dumps(affinity))
    deployment = next(
        doc
        for doc in docs
        if doc["kind"] == "Deployment" and doc["metadata"]["name"].endswith("-plugin-both")
    )
    workload = deployment["spec"]["template"]
    assert workload["spec"]["affinity"]["podAntiAffinity"] == affinity["podAntiAffinity"]
    assert workload["spec"]["affinity"]["podAffinity"] == affinity["podAffinity"]
    assert all(workload["metadata"]["labels"].get(k) == v for k, v in match_labels.items())
    for job in jobs(docs).values():
        pod = job["spec"]["template"]
        assert pod["spec"].get("affinity", {}) == (
            {"nodeAffinity": node_affinity} if with_node_affinity else {}
        )
        labels = pod["metadata"]["labels"]
        assert not all(labels.get(k) == v for k, v in match_labels.items())
        assert "app.kubernetes.io/instance" not in labels
        assert "plugin-name" not in labels
        assert labels["ufm.nvidia.com/helm-release"] == "test"


def test_upgrade_quiesces_all_sharers_before_activation_protocol_takeover():
    docs = render()
    stop = jobs(docs)["pre-upgrade"]["spec"]["template"]["spec"]["initContainers"][0]
    assert "--state-mirror-only" in stop["args"]
    # Template images cannot prove which version an old/terminating Pod runs.
    # Enabled sharers must stop too, including interrupted rolling upgrades.
    assert "--keep-workload" not in stop["args"]
    assert "--selector" in stop["args"]
