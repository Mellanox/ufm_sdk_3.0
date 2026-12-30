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

"""Wait until the sidecar in the same pod is ready; then exit 0.

Run as an init container after the sidecar, in a pod whose plugin has a
required import: the plugin starts only after every required import is in
sync. By default the wait has no time limit, because the owner may not have published
yet (UFM not up). The sidecar is guarded meanwhile by its own liveness probe,
so a stuck sidecar is restarted and does not hold the pod for long.
"""

from __future__ import annotations

import logging
import os
import sys
import time
import urllib.error
import urllib.request
from typing import Callable

log = logging.getLogger("state_mirror.wait_ready")

POLL_S = 2.0
LOG_EVERY_S = 60.0


def ready(url: str, timeout_s: float = 2.0) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=timeout_s) as response:  # noqa: S310
            return response.status == 200
    except (urllib.error.URLError, OSError, ValueError):
        return False


def readiness_details(url: str, timeout_s: float = 2.0) -> str:
    """Read the bounded diagnostic body of /ready, including its HTTP 503 response."""
    try:
        try:
            response = urllib.request.urlopen(url, timeout=timeout_s)  # noqa: S310
        except urllib.error.HTTPError as exc:
            response = exc
        with response:
            return response.read(8192).decode("utf-8", errors="replace").strip()
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return str(exc)


def wait(
    url: str,
    *,
    timeout_s: int = 0,
    check: Callable[[str], bool] = ready,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
) -> None:
    started = monotonic()
    last_log = started
    while not check(url):
        now = monotonic()
        if timeout_s and now - started >= timeout_s:
            raise TimeoutError(
                f"required imports not ready after {timeout_s}s: {readiness_details(url)}"
            )
        if now - last_log >= LOG_EVERY_S:
            log.info(
                "waiting for the required imports: %s is not ready after %.0f s",
                url,
                now - started,
            )
            if check is ready:
                log.info("readiness details: %s", readiness_details(url))
            last_log = now
        sleep(min(POLL_S, timeout_s - (now - started)) if timeout_s else POLL_S)
    log.info("the sidecar is ready after %.0f s; the plugin can start", monotonic() - started)


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    port = os.environ.get("STATE_MIRROR_METRICS_PORT", "9180")
    timeout = int(os.environ.get("STATE_MIRROR_WAIT_TIMEOUT_SECONDS", "0"))
    try:
        wait(f"http://127.0.0.1:{port}/ready", timeout_s=timeout)
    except TimeoutError as exc:
        log.error("%s", exc)
        try:
            with open("/dev/termination-log", "w", encoding="utf-8") as termination:
                termination.write(str(exc)[:4096])
        except OSError as error:
            log.warning("cannot write termination message: %s", error)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
