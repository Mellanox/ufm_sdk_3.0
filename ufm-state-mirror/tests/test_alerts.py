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

"""Tests for the StateMirror Prometheus alert contract."""

from pathlib import Path

import yaml

RULE_PATH = Path(__file__).resolve().parents[1] / "deploy" / "state-mirror-prometheusrule.yaml"


def _rule_text() -> str:
    return RULE_PATH.read_text(encoding="utf-8")


def _rule_doc() -> dict:
    return yaml.safe_load(_rule_text())


def _alert(name: str) -> dict:
    rules = _rule_doc()["spec"]["groups"][0]["rules"]
    return next(rule for rule in rules if rule["alert"] == name)


def test_prometheusrule_contract_is_valid_yaml():
    doc = _rule_doc()
    assert doc["apiVersion"] == "monitoring.coreos.com/v1"
    assert doc["kind"] == "PrometheusRule"


def test_configmap_toolarge_alert_is_shipped():
    alert = _alert("StateMirrorConfigMapTooLarge")
    assert (
        alert["expr"].strip()
        == 'increase(state_mirror_backend_errors_total{reason="toolarge"}[5m]) > 0'
    )
    assert alert["for"] == "5m"
    assert alert["labels"]["severity"] == "critical"
    assert alert["labels"]["component"] == "state-mirror"


def test_configmap_toolarge_alert_documents_remediation():
    description = _alert("StateMirrorConfigMapTooLarge")["annotations"]["description"]
    assert "ConfigMap" in description
    assert "not durable" in description
    assert "BYO" in description
    assert "Redis/Valkey" in description


def test_classifier_reload_failed_alert_is_shipped():
    alert = _alert("StateMirrorClassifierReloadFailed")
    assert alert["expr"].strip() == "state_mirror_classifier_reload_failed == 1"
    assert alert["labels"]["severity"] == "critical"
    assert "next restart" in alert["annotations"]["description"]


def test_required_import_not_synced_alert_is_shipped():
    alert = _alert("StateMirrorRequiredImportNotSynced")
    assert (
        alert["expr"].strip()
        == "state_mirror_import_required == 1 and state_mirror_import_synced == 0"
    )
    assert alert["for"] == "5m"
    assert alert["labels"]["severity"] == "critical"
    assert alert["labels"]["component"] == "state-mirror"
    assert "{{ $labels.import }}" in alert["annotations"]["summary"]
    assert "state_mirror_import_failures_total" in alert["annotations"]["description"]


def test_import_lagging_alert_is_shipped():
    alert = _alert("StateMirrorImportLagging")
    assert alert["expr"].strip() == "state_mirror_import_lag_seconds > 120"
    assert alert["for"] == "2m"
    assert alert["labels"]["severity"] == "warning"
    assert "stays ready" in alert["annotations"]["description"]
    assert "about 4m" in alert["annotations"]["description"]


def test_alerts_use_metrics_that_the_sidecar_exports():
    from state_mirror.health import HealthState, render_metrics

    exported = render_metrics(HealthState())
    for name in ("StateMirrorRequiredImportNotSynced", "StateMirrorImportLagging"):
        for word in _alert(name)["expr"].replace("(", " ").split():
            if word.startswith("state_mirror_"):
                assert f"# TYPE {word} " in exported
