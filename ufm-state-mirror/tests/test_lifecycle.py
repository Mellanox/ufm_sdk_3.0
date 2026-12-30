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

"""Lifecycle hooks preserve writer access until native sidecars have ended."""

from copy import deepcopy
from types import SimpleNamespace as NS

import pytest
from kubernetes.client.exceptions import ApiException

from state_mirror.lifecycle import (
    LifecycleError,
    cleanup_handoff,
    ensure_report,
    stop_workloads,
)


def deployment(name, release="release", **labels):
    labels.update({"instance": release, "component": "plugin"})
    return NS(
        metadata=NS(name=name, labels={}, uid=f"{name}-uid", resource_version="42", generation=2),
        status=NS(observed_generation=2, replicas=0),
        spec=NS(
            replicas=0,
            template=NS(
                metadata=NS(labels=labels),
                spec=NS(init_containers=[NS(name="state-mirror")], containers=[]),
            ),
            selector=NS(match_labels={"app": name}, match_expressions=[]),
        ),
    )


class Apps:
    def __init__(self, *deployments):
        self.deployments = deployments
        self.scaled = []

    def list_namespaced_deployment(self, namespace, **kwargs):
        assert kwargs["_request_timeout"]
        return NS(items=self.deployments, metadata=NS(_continue=None))

    def read_namespaced_deployment(self, name, namespace, **kwargs):
        return next(d for d in self.deployments if d.metadata.name == name)

    def patch_namespaced_deployment_scale(self, name, namespace, body, **kwargs):
        current = next(d for d in self.deployments if d.metadata.name == name)
        assert body == {
            "metadata": {"resourceVersion": current.metadata.resource_version},
            "spec": {"replicas": 0},
        }
        assert kwargs["_request_timeout"]
        self.scaled.append(name)


class Core:
    def __init__(self, *pages):
        self.pages = iter(pages)
        self.reads = []
        self.cm = None
        self.created = []
        self.deleted = []

    def list_namespaced_pod(self, namespace, **kwargs):
        self.reads.append(kwargs)
        return NS(items=next(self.pages), metadata=NS(_continue=None))

    def read_namespaced_config_map(self, name, namespace, **kwargs):
        if self.cm is None:
            raise ApiException(status=404)
        return self.cm

    def create_namespaced_config_map(self, namespace, body, **kwargs):
        self.created.append(body)
        self.cm = body

    def delete_namespaced_config_map(self, name, namespace, **kwargs):
        self.deleted.append(kwargs["body"])
        self.cm = None


def test_stop_finds_old_unlabelled_deployment_and_waits_for_sidecar():
    apps = Apps(deployment("removed"), deployment("disabled"), deployment("foreign", "other"))
    core = Core([NS(status="Running")], [NS(status="Succeeded")], [])
    sleeps = []
    stop_workloads(
        apps,
        core,
        "ns",
        selector="instance=release,component=plugin",
        keep=("disabled",),
        sleep=sleeps.append,
    )
    assert apps.scaled == ["removed"]
    assert len(sleeps) == 2
    assert len(core.reads) == 3
    assert all(r["label_selector"] == "app=removed" for r in core.reads)


def test_stop_timeout_fails_before_access_can_be_removed():
    apps = Apps(deployment("a"))
    core = Core(*[[NS()]] * 5)
    clock = [0.0]

    def sleep(seconds):
        clock[0] += seconds

    with pytest.raises(LifecycleError, match="timed out"):
        stop_workloads(
            apps,
            core,
            "ns",
            deployments=("a",),
            timeout=2,
            sleep=sleep,
            monotonic=lambda: clock[0],
        )
    assert apps.scaled == ["a"]


def test_bad_selector_never_scales_workloads():
    apps = Apps(deployment("a"))
    with pytest.raises(ValueError, match="selector"):
        stop_workloads(apps, Core(), "ns", selector="component in (plugin)")
    assert not apps.scaled


def test_failed_scale_stops_uninstall_instead_of_ignoring_failure():
    apps = Apps(deployment("a"))

    def forbidden(*args, **kwargs):
        raise ApiException(status=403)

    apps.patch_namespaced_deployment_scale = forbidden
    with pytest.raises(ApiException):
        stop_workloads(apps, Core(), "ns", deployments=("a",))


def test_report_bootstrap_preserves_existing_report():
    core = Core()
    ensure_report(core, "ns", "report")
    core.cm.data = {"report": "important existing inventory"}
    ensure_report(core, "ns", "report")
    assert len(core.created) == 1
    assert core.cm.data == {"report": "important existing inventory"}


def test_report_bootstrap_refuses_unrelated_configmap():
    core = Core()
    core.cm = NS(metadata=NS(labels={}))
    with pytest.raises(LifecycleError, match="not a StateMirror migration report"):
        ensure_report(core, "ns", "report")
    assert not core.created


def test_handoff_cleanup_is_scoped_and_guarded():
    core = Core()
    core.cm = NS(
        metadata=NS(
            labels={"state-mirror.nvidia.com/upgrade-handoff": "true"},
            uid="original",
            resource_version="12",
        )
    )
    cleanup_handoff(core, "ns", "handoff")
    assert core.deleted[0].preconditions.uid == "original"
    assert core.deleted[0].preconditions.resource_version == "12"
    cleanup_handoff(core, "ns", "handoff")  # idempotent missing handoff
    assert len(core.deleted) == 1


def test_handoff_cleanup_refuses_unrelated_configmap():
    core = Core()
    core.cm = NS(metadata=NS(labels={}))
    with pytest.raises(LifecycleError, match="not a StateMirror upgrade handoff"):
        cleanup_handoff(core, "ns", "other")
    assert not core.deleted


def test_stop_waits_for_controller_even_when_no_pods_exist():
    item = deployment("a")
    item.status.observed_generation = 1
    apps = Apps(item)
    core = Core([])
    waits = []

    def observe(seconds):
        waits.append(seconds)
        item.status.observed_generation = 2

    stop_workloads(apps, core, "ns", deployments=("a",), sleep=observe)
    assert len(waits) == 1
    assert len(core.reads) == 1


def test_cli_stop_executes_with_independent_client_and_closes_it(monkeypatch):
    from kubernetes import client, config

    from state_mirror import lifecycle

    apps = Apps(deployment("a"))
    core = Core([])
    closed = []

    class Session:
        def __init__(self, configuration):
            assert configuration.retries == 0

        def __enter__(self):
            return self

        def __exit__(self, *args):
            closed.append(True)

    monkeypatch.setattr(config, "load_incluster_config", lambda **kwargs: None)
    monkeypatch.setattr(client, "ApiClient", Session)
    monkeypatch.setattr(client, "AppsV1Api", lambda api: apps)
    monkeypatch.setattr(client, "CoreV1Api", lambda api: core)
    assert lifecycle.main(["stop", "--namespace", "ns", "--deployment", "a"]) == 0
    assert apps.scaled == ["a"]
    assert closed == [True]


def test_stop_waits_until_deployment_has_status():
    item = deployment("a")
    item.status = None
    apps = Apps(item)
    core = Core([])
    waits = []

    def observe(seconds):
        waits.append(seconds)
        item.status = NS(observed_generation=2, replicas=0)

    stop_workloads(apps, core, "ns", deployments=("a",), sleep=observe)
    assert len(waits) == 1
    assert len(core.reads) == 1


class ConflictingApps(Apps):
    def __init__(self, conflicts):
        super().__init__(deployment("a"))
        self.conflicts = conflicts
        self.versions = []
        self.replace_on_conflict = False

    def read_namespaced_deployment(self, *args, **kwargs):
        return deepcopy(super().read_namespaced_deployment(*args, **kwargs))

    def list_namespaced_deployment(self, *args, **kwargs):
        return deepcopy(super().list_namespaced_deployment(*args, **kwargs))

    def patch_namespaced_deployment_scale(self, name, namespace, body, **kwargs):
        self.versions.append(body["metadata"]["resourceVersion"])
        if self.conflicts:
            self.conflicts -= 1
            current = self.deployments[0]
            current.metadata.resource_version = str(int(current.metadata.resource_version) + 1)
            if self.replace_on_conflict:
                current.metadata.uid = "replacement-uid"
            raise ApiException(status=409)
        super().patch_namespaced_deployment_scale(name, namespace, body, **kwargs)


@pytest.mark.parametrize("selection", [{"deployments": ("a",)}, {"selector": "instance=release"}])
def test_scale_conflict_rereads_resource_version_and_retries(selection):
    apps = ConflictingApps(2)
    waits = []
    stop_workloads(apps, Core([]), "ns", sleep=waits.append, **selection)
    assert apps.versions == ["42", "43", "44"]
    assert apps.scaled == ["a"]
    assert waits == [0.1, 0.1]


def test_scale_conflicts_share_the_original_deadline():
    apps = ConflictingApps(100)
    core = Core()
    now = [0.0]

    def sleep(seconds):
        now[0] += seconds

    with pytest.raises(LifecycleError, match="timed out"):
        stop_workloads(
            apps,
            core,
            "ns",
            deployments=("a",),
            timeout=0.25,
            sleep=sleep,
            monotonic=lambda: now[0],
        )
    assert apps.versions == ["42", "43", "44"]
    assert now[0] == pytest.approx(0.25)
    assert not apps.scaled
    assert not core.reads


def test_conflict_retry_refuses_replacement_deployment():
    apps = ConflictingApps(1)
    apps.replace_on_conflict = True
    with pytest.raises(LifecycleError, match="was replaced"):
        stop_workloads(apps, Core(), "ns", deployments=("a",), sleep=lambda seconds: None)
    assert apps.versions == ["42"]
    assert not apps.scaled


def test_sharing_removal_stops_former_sharer_and_keeps_plain_and_retained_plugins():
    removed = deployment("sharing-removed")
    retained = deployment("sharing-retained")
    plain = deployment("plain")
    plain.spec.template.spec.init_containers = []
    apps = Apps(removed, retained, plain)
    stop_workloads(
        apps,
        Core([], []),
        "ns",
        selector="instance=release,component=plugin",
        keep=("sharing-retained",),
        state_mirror_only=True,
    )
    assert apps.scaled == ["sharing-removed"]


def test_named_plain_workload_is_not_scaled_by_state_mirror_only_stop():
    plain = deployment("a")
    plain.spec.template.spec.init_containers = []
    apps = Apps(plain)
    stop_workloads(apps, Core([]), "ns", deployments=("a",), state_mirror_only=True)
    assert not apps.scaled


def test_stop_refuses_replacement_after_successful_scale():
    class ReplacingApps(Apps):
        def patch_namespaced_deployment_scale(self, *args, **kwargs):
            super().patch_namespaced_deployment_scale(*args, **kwargs)
            replacement = deployment("a")
            replacement.metadata.uid = "replacement-uid"
            replacement.spec.selector.match_labels = {"app": "replacement"}
            self.deployments = (replacement,)

    apps = ReplacingApps(deployment("a"))
    core = Core([])
    with pytest.raises(LifecycleError, match="was replaced while stopping"):
        stop_workloads(apps, core, "ns", deployments=("a",))
    assert apps.scaled == ["a"]
    assert core.reads == []


@pytest.mark.parametrize("selection", [{"deployments": ("a",)}, {"selector": "instance=release"}])
@pytest.mark.parametrize("container_type", ["init_containers", "containers"])
def test_plain_template_with_old_state_mirror_pods_is_stopped(selection, container_type):
    workload = deployment("a")
    workload.spec.template.spec.init_containers = []
    pod = NS(spec=NS(init_containers=[], containers=[]))
    setattr(pod.spec, container_type, [NS(name="state-mirror")])
    core = Core([pod], [])
    apps = Apps(workload)
    stop_workloads(apps, core, "ns", state_mirror_only=True, **selection)
    assert apps.scaled == ["a"]
    assert core.reads[0]["label_selector"] == "app=a"
    assert core.reads[0]["_request_timeout"]
    assert len(core.reads) == 2


@pytest.mark.parametrize("selection", [{"deployments": ("a",)}, {"selector": "instance=release"}])
def test_old_state_mirror_pod_on_later_page_is_found(selection):
    workload = deployment("a")
    workload.spec.template.spec.init_containers = []
    plain = NS(spec=NS(init_containers=[], containers=[NS(name="application")]))
    old = NS(spec=NS(init_containers=[NS(name="state-mirror")], containers=[]))

    class PagedCore(Core):
        def list_namespaced_pod(self, namespace, **kwargs):
            self.reads.append(kwargs)
            if len(self.reads) == 1:
                return NS(items=[plain], metadata=NS(_continue="next-page"))
            if len(self.reads) == 2:
                assert kwargs["_continue"] == "next-page"
                return NS(items=[old], metadata=NS(_continue=None))
            return NS(items=[], metadata=NS(_continue=None))

    core = PagedCore()
    apps = Apps(workload)
    stop_workloads(apps, core, "ns", state_mirror_only=True, **selection)
    assert apps.scaled == ["a"]
    assert len(core.reads) == 3


@pytest.mark.parametrize("selection", [{"deployments": ("a",)}, {"selector": "instance=release"}])
def test_plain_template_and_plain_pods_remain_running(selection):
    workload = deployment("a")
    workload.spec.template.spec.init_containers = []
    plain = NS(spec=NS(init_containers=[], containers=[NS(name="application")]))
    apps = Apps(workload)
    core = Core([plain])
    stop_workloads(apps, core, "ns", state_mirror_only=True, **selection)
    assert apps.scaled == []
    assert len(core.reads) == 1


@pytest.mark.parametrize(("image", "expected"), [("target", []), ("old", ["kept"])])
def test_only_quiesce_legacy_sharer(image, expected):
    apps = Apps(deployment("kept"))
    pod = NS(spec=NS(init_containers=[NS(name="state-mirror", image=image)], containers=[]))
    core = Core([pod], [])
    stop_workloads(
        apps,
        core,
        "ns",
        selector="instance=release",
        keep=("kept",),
        state_mirror_only=True,
        target_image="target",
    )
    assert apps.scaled == expected


def test_failed_pod_still_waits_for_sidecar_but_not_evicted_object():
    def pod(done):
        return NS(
            spec=NS(init_containers=[NS(name="state-mirror")], containers=[NS(name="app")]),
            status=NS(
                phase="Failed",
                init_container_statuses=[
                    NS(name="state-mirror", state=NS(terminated=done, running=not done))
                ],
                container_statuses=[NS(name="app", state=NS(terminated=True))],
            ),
        )

    evicted = NS(status=NS(phase="Failed", reason="Evicted"))
    waiting = NS(status=NS(phase="Failed", container_statuses=[NS(state=NS(waiting=True))]))
    core = Core([pod(True), pod(False)], [pod(True), evicted, waiting])
    waits = []
    stop_workloads(Apps(deployment("old")), core, "ns", deployments=("old",), sleep=waits.append)
    assert len(waits) == 1


def test_uninstall_refuses_live_sidecar_absent_from_failed_revision():
    pod = NS(status=NS(phase="Running"), spec=deployment("removed").spec.template.spec)
    with pytest.raises(LifecycleError, match="roll it back"):
        stop_workloads(Apps(), Core([pod]), "ns", verify_stopped_selector="instance=release")
