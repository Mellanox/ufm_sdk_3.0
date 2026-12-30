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

"""Helm lifecycle operations, executed with independent hook credentials.

Stop writers and wait for their native sidecars before Helm removes access.
Stored application data is never deleted by this module.
"""

from __future__ import annotations

import argparse
import logging
import time
from typing import Callable

from state_mirror.k8s_client import detect_namespace
from state_mirror.logconfig import setup_logging

log = logging.getLogger(__name__)


class LifecycleError(RuntimeError):
    """The requested lifecycle operation did not finish safely."""


class Deadline:
    def __init__(self, seconds: float, monotonic: Callable = time.monotonic):
        if seconds <= 0:
            raise ValueError("timeout must be positive")
        self._clock = monotonic
        self._end = monotonic() + seconds

    def remaining(self) -> float:
        left = self._end - self._clock()
        if left <= 0:
            raise LifecycleError("timed out waiting for workloads and their final state save")
        return left

    def call(self, method, *args, **kwargs):
        left = self.remaining()
        return method(*args, _request_timeout=(min(5.0, left / 2), min(10.0, left / 2)), **kwargs)


def _matches(selector: str, labels: dict) -> bool:
    """Hook selectors deliberately use equality only; reject unsupported syntax."""
    matches = True
    for term in selector.split(","):
        key, sep, value = term.partition("=")
        if not sep or not key or not value or any(c in term for c in "!()"):
            raise ValueError("lifecycle selector must contain comma-separated key=value terms")
        matches = matches and labels.get(key) == value
    return matches


def _pod_selector(deployment) -> str:
    selector = deployment.spec.selector
    terms = [f"{key}={value}" for key, value in (selector.match_labels or {}).items()]
    for expr in selector.match_expressions or []:
        if expr.operator in ("In", "NotIn"):
            op = "in" if expr.operator == "In" else "notin"
            terms.append(f"{expr.key} {op} ({','.join(expr.values or [])})")
        elif expr.operator == "Exists":
            terms.append(expr.key)
        elif expr.operator == "DoesNotExist":
            terms.append(f"!{expr.key}")
        else:
            raise LifecycleError(f"unsupported Deployment selector operator {expr.operator!r}")
    if not terms:
        raise LifecycleError("refusing an empty Deployment pod selector")
    return ",".join(terms)


def _spec_has_state_mirror(spec) -> bool:
    return any(
        container.name == "state-mirror"
        for container in (spec.init_containers or []) + (spec.containers or [])
    )


def _pods(core, namespace, selector, deadline):
    page = None
    while True:
        listing = deadline.call(
            core.list_namespaced_pod,
            namespace,
            label_selector=selector,
            limit=100,
            _continue=page,
        )
        yield from listing.items
        page = listing.metadata._continue
        if not page:
            return


def _finished(pod) -> bool:
    status = getattr(pod, "status", None)
    if getattr(status, "phase", None) not in ("Failed", "Succeeded"):
        return False
    for group in ("init_container", "container", "ephemeral_container"):
        # Evicted pods may never have started any containers.
        statuses = getattr(status, group + "_statuses", None) or []
        if any(getattr(c.state, "running", None) for c in statuses):
            return False
    return True


def _has_state_mirror(deployment, core, namespace: str, deadline: Deadline) -> bool:
    if _spec_has_state_mirror(deployment.spec.template.spec):
        return True
    return any(
        not _finished(pod) and _spec_has_state_mirror(pod.spec)
        for pod in _pods(core, namespace, _pod_selector(deployment), deadline)
    )


def _needs_transition(deployment, core, namespace, deadline, target_image):
    # A rolling update may leave Pods from an older activation protocol.
    if not target_image:
        return False
    for pod in _pods(core, namespace, _pod_selector(deployment), deadline):
        if _finished(pod):
            continue
        for container in (pod.spec.init_containers or []) + (pod.spec.containers or []):
            if container.name == "state-mirror" and container.image != target_image:
                return True
    return False


def _scale_down(apps, namespace: str, deployment, deadline: Deadline, sleep: Callable) -> None:
    name = deployment.metadata.name
    uid = deployment.metadata.uid
    while True:
        try:
            deadline.call(
                apps.patch_namespaced_deployment_scale,
                name,
                namespace,
                {
                    "metadata": {"resourceVersion": deployment.metadata.resource_version},
                    "spec": {"replicas": 0},
                },
            )
            return
        except Exception as exc:
            if getattr(exc, "status", None) != 409:
                raise
        # Status writes also change resourceVersion. Retry the same workload
        # with fresh metadata, sharing the original stop deadline.
        sleep(min(0.1, deadline.remaining()))
        deployment = deadline.call(apps.read_namespaced_deployment, name, namespace)
        if deployment.metadata.uid != uid:
            raise LifecycleError(f"Deployment {name!r} was replaced while stopping")


def stop_workloads(
    apps,
    core,
    namespace: str,
    *,
    selector: str | None = None,
    verify_stopped_selector: str | None = None,
    deployments: tuple[str, ...] = (),
    keep: tuple[str, ...] = (),
    target_image: str | None = None,
    state_mirror_only: bool = False,
    timeout: float = 120,
    sleep: Callable = time.sleep,
    monotonic: Callable = time.monotonic,
) -> None:
    deadline = Deadline(timeout, monotonic)
    selected = {}
    if selector:
        _matches(selector, {})  # validate before any mutation
        # Older charts label pod templates but not Deployment metadata.
        page = None
        while True:
            listing = deadline.call(
                apps.list_namespaced_deployment, namespace, limit=100, _continue=page
            )
            for deployment in listing.items:
                labels = deployment.spec.template.metadata.labels or {}
                if (
                    _matches(selector, labels)
                    and (
                        deployment.metadata.name not in keep
                        or _needs_transition(deployment, core, namespace, deadline, target_image)
                    )
                    and (
                        not state_mirror_only
                        or _has_state_mirror(deployment, core, namespace, deadline)
                    )
                ):
                    selected[deployment.metadata.name] = deployment
            page = listing.metadata._continue
            if not page:
                break
    for name in deployments:
        try:
            deployment = deadline.call(apps.read_namespaced_deployment, name, namespace)
            if name in keep and not _needs_transition(
                deployment, core, namespace, deadline, target_image
            ):
                continue
            if not state_mirror_only or _has_state_mirror(deployment, core, namespace, deadline):
                selected[name] = deployment
        except Exception as exc:
            if getattr(exc, "status", None) != 404:
                raise
    selectors = {name: _pod_selector(deployment) for name, deployment in selected.items()}
    uids = {name: deployment.metadata.uid for name, deployment in selected.items()}
    for name, deployment in selected.items():
        _scale_down(apps, namespace, deployment, deadline, sleep)
        log.info("stopping Deployment %s before removing StateMirror access", name)
    pending = dict(selectors)
    while pending:
        for name, pod_selector in list(pending.items()):
            try:
                current = deadline.call(apps.read_namespaced_deployment, name, namespace)
            except Exception as exc:
                if getattr(exc, "status", None) != 404:
                    raise
            else:
                if current.metadata.uid != uids[name]:
                    raise LifecycleError(f"Deployment {name!r} was replaced while stopping")
                if current.spec.replicas != 0:
                    raise LifecycleError(f"Deployment {name!r} was scaled up while stopping")
                status = current.status
                if (
                    status is None
                    or (status.observed_generation or 0) < current.metadata.generation
                    or (status.replicas or 0) != 0
                ):
                    continue
            if all(_finished(pod) for pod in _pods(core, namespace, pod_selector, deadline)):
                del pending[name]
        if pending:
            sleep(min(1.0, deadline.remaining()))
    # A failed upgrade can leave a running workload absent from the
    # revision Helm uses for uninstall. Never release its claims.
    if verify_stopped_selector and any(
        not _finished(pod) and _spec_has_state_mirror(pod.spec)
        for pod in _pods(core, namespace, verify_stopped_selector, deadline)
    ):
        raise LifecycleError(
            "StateMirror pods remain outside the stopped workloads. "
            "Retry the upgrade or roll it back before uninstall"
        )
    log.info("all selected pods ended; Helm may remove StateMirror access")


def cleanup_handoff(core, namespace: str, name: str) -> None:
    from kubernetes.client import V1DeleteOptions, V1Preconditions

    from state_mirror.upgrade import HANDOFF_LABEL

    deadline = Deadline(30)
    try:
        cm = deadline.call(core.read_namespaced_config_map, name, namespace)
    except Exception as exc:
        if getattr(exc, "status", None) == 404:
            return
        raise
    if (cm.metadata.labels or {}).get(HANDOFF_LABEL) != "true":
        raise LifecycleError(f"refusing to delete {name!r}: not a StateMirror upgrade handoff")
    try:
        deadline.call(
            core.delete_namespaced_config_map,
            name,
            namespace,
            body=V1DeleteOptions(
                preconditions=V1Preconditions(
                    uid=cm.metadata.uid, resource_version=cm.metadata.resource_version
                )
            ),
        )
    except Exception as exc:
        if getattr(exc, "status", None) != 404:
            raise
    log.info("removed upgrade handoff %s; backend application state retained", name)


def ensure_report(core, namespace: str, name: str) -> None:
    from kubernetes.client import V1ConfigMap, V1ObjectMeta

    from state_mirror.inventory import REPORT_LABEL

    deadline = Deadline(30)
    try:
        existing = deadline.call(core.read_namespaced_config_map, name, namespace)
    except Exception as exc:
        if getattr(exc, "status", None) != 404:
            raise
        try:
            deadline.call(
                core.create_namespaced_config_map,
                namespace,
                V1ConfigMap(metadata=V1ObjectMeta(name=name, labels={REPORT_LABEL: "true"})),
            )
            return
        except Exception as create_exc:
            if getattr(create_exc, "status", None) != 409:
                raise
        existing = deadline.call(core.read_namespaced_config_map, name, namespace)
    if (existing.metadata.labels or {}).get(REPORT_LABEL) != "true":
        raise LifecycleError(f"refusing to use {name!r}: not a StateMirror migration report")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    stop = sub.add_parser("stop")
    stop.add_argument("--selector")
    stop.add_argument("--verify-stopped-selector")
    stop.add_argument("--deployment", action="append", default=[])
    stop.add_argument("--target-image")
    stop.add_argument("--keep-workload", action="append", default=[])
    stop.add_argument("--state-mirror-only", action="store_true")
    stop.add_argument("--timeout", type=float, default=120)
    for name in ("cleanup-handoff", "ensure-report"):
        command = sub.add_parser(name)
        command.add_argument("--name", required=True)
    for command in sub.choices.values():
        command.add_argument("--namespace", default=detect_namespace())
    args = parser.parse_args(argv)
    if args.command == "stop" and not (
        args.selector or args.deployment or args.verify_stopped_selector
    ):
        parser.error("stop requires --selector or --deployment")
    setup_logging("state_mirror.lifecycle")
    from kubernetes import client, config

    try:
        configuration = client.Configuration()
        config.load_incluster_config(client_configuration=configuration)
        configuration.retries = 0
        with client.ApiClient(configuration) as api:
            core = client.CoreV1Api(api)
            if args.command == "stop":
                stop_workloads(
                    client.AppsV1Api(api),
                    core,
                    args.namespace,
                    selector=args.selector,
                    verify_stopped_selector=args.verify_stopped_selector,
                    deployments=tuple(args.deployment),
                    keep=tuple(args.keep_workload),
                    target_image=args.target_image,
                    state_mirror_only=args.state_mirror_only,
                    timeout=args.timeout,
                )
            elif args.command == "cleanup-handoff":
                cleanup_handoff(core, args.namespace, args.name)
            else:
                ensure_report(core, args.namespace, args.name)
    except Exception as exc:
        log.error("%s failed: %s", args.command, exc)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
