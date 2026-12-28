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


def _notification_rule(suffix, expression, duration):
    rule = _alert("StateMirrorImportNotify" + suffix)
    assert rule["expr"].strip() == expression
    assert rule["for"] == duration
    assert rule["labels"] == {"severity": "warning", "component": "state-mirror"}
    assert "{{ $labels.import }}" in rule["annotations"]["summary"]
    return rule


def _fires(rule, elapsed, *, pending=1, held=0, failures=0, since=100, age=3600):
    """Evaluate the pinned threshold clauses after elapsed seconds of continuous truth."""
    fields = {
        "pending": pending,
        "held": held,
        "consecutive_failures": failures,
        "pending_since_timestamp_seconds": since,
        "(time() - pending_since_timestamp_seconds)": age,
    }
    for clause in rule["expr"].strip().replace("state_mirror_import_notify_", "").split(" and "):
        field, comparison, threshold = clause.rsplit(" ", 2)
        value = fields[field]
        bound = int(threshold)
        if not {"==": value == bound, ">=": value >= bound, ">": value > bound}[comparison]:
            return False
    return elapsed >= 60 * int(rule["for"].rstrip("m"))


def test_a30b_notification_failing():
    rule = _notification_rule(
        "Failing", "state_mirror_import_notify_consecutive_failures >= 5", "5m"
    )
    assert not _fires(rule, 600, failures=4)
    assert not _fires(rule, 299, failures=5)
    assert _fires(rule, 300, failures=5)
    assert not _fires(rule, 301, failures=0)


def test_a30e_notification_held():
    rule = _notification_rule("Held", "state_mirror_import_notify_held == 1", "10m")
    assert not _fires(rule, 540, held=1)
    assert _fires(rule, 600, held=1)
    assert not _fires(rule, 601, held=0)
    failing = _alert("StateMirrorImportNotifyFailing")
    assert not _fires(failing, 600, held=1)
    # A hold does not erase failures that predate it.
    assert _fires(failing, 600, held=1, failures=5)


def test_a30g_notification_stuck():
    rule = _notification_rule(
        "Stuck",
        "state_mirror_import_notify_pending == 1 "
        "and state_mirror_import_notify_held == 0 "
        "and state_mirror_import_notify_pending_since_timestamp_seconds > 0 "
        "and state_mirror_import_notify_consecutive_failures == 0 "
        "and (time() - state_mirror_import_notify_pending_since_timestamp_seconds) > 840",
        "1m",
    )
    # The first evaluation strictly above 840s starts the one-minute wait.
    assert not _fires(rule, 60, age=840)
    assert not _fires(rule, 59, age=900)
    assert _fires(rule, 60, age=901)
    assert _fires(rule, 119, age=960)
    assert not _fires(rule, 120, age=961, pending=0)
    assert not _fires(rule, 3600, since=0)
    assert not _fires(rule, 3600, held=1)
    assert not _fires(rule, 3600, failures=3)
    assert not _fires(rule, 3600, age=780)
    assert _fires(_alert("StateMirrorImportNotifyHeld"), 3600, held=1)
    failing = _alert("StateMirrorImportNotifyFailing")
    assert not _fires(failing, 3600, failures=3)
    assert _fires(failing, 3600, failures=5)
