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

"""Check rendered subscriber values against the StateMirror classifier."""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

CHART = Path(__file__).resolve().parents[1]
VALUES = CHART / "ci-values-notify.yaml"
HELM = os.environ.get("HELM") or shutil.which("helm")
pytestmark = pytest.mark.skipif(not HELM, reason="Helm is required for chart rendering")


def render(monkeypatch, *args):
    monkeypatch.syspath_prepend(str(CHART.parent / "ufm-state-mirror"))
    from state_mirror.classifier import Classifier

    rendered = subprocess.check_output(
        [
            HELM,
            "template",
            "test",
            str(CHART),
            "-f",
            str(VALUES),
            "-s",
            "templates/plugin-state-mirror-classifier.yaml",
            *args,
        ]
    )
    doc = yaml.safe_load(yaml.safe_load(rendered)["data"]["state_mirror.yaml"])
    return doc, Classifier.from_dict(doc, view_roots=["/views"])


def test_notify_round_trip(monkeypatch):
    doc, classifier = render(monkeypatch)
    plugin = yaml.safe_load(VALUES.read_text())["plugins"]["entries"]["plugin_notify"]
    assert doc["imports"][0]["notify"] == plugin["subscribers"][0]["notify"]
    assert "notify" not in doc["imports"][1]
    hooked, plain = classifier.imports
    assert hooked.name == "opensm"
    assert hooked.notify.enabled
    assert hooked.notify.url == "http://127.0.0.1:8080/reload?source=opensm"
    assert hooked.notify.events == ("create", "update")
    assert hooked.notify.notify_on_initial_sync
    assert hooked.notify.debounce_milliseconds == 250
    assert hooked.notify.timeout_seconds == 3
    assert not plain.notify.enabled


@pytest.mark.parametrize(
    "block",
    [
        {"enabled": True, "url": "http://localhost:1"},
        {"enabled": False, "events": []},
        {"enabled": True, "url": "HTTP://127.0.0.1:65535/a%20b", "notifyOnInitialSync": False},
    ],
)
def test_notify_preserves_explicit_values(monkeypatch, block):
    subscribers = [
        {"name": "config", "export": "config", "mountPath": "/opt/view", "notify": block}
    ]
    doc, classifier = render(
        monkeypatch,
        "--set-json",
        "plugins.entries.plugin_notify.subscribers=" + json.dumps(subscribers),
    )
    assert doc["imports"][0]["notify"] == block
    assert classifier.imports[0].notify.enabled is block["enabled"]
