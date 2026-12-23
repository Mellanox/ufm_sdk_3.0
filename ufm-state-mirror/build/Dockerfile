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
# ufm-state-mirror: the StateMirror init container (Redis -> emptyDir restore)
# and runtime sidecar (emptyDir -> Redis mirror). The same image runs both;
# the role is selected by the container command:
#   restore (init):  python -m state_mirror.restore
#   mirror (sidecar): python -m state_mirror.mirror

# UFM standardizes on Ubuntu; Noble ships the Python 3.12 the engine targets.
# Deps install into /opt/venv (on PATH) to satisfy PEP 668 and keep `python` usable.
FROM ubuntu:24.04 AS base

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    DEBIAN_FRONTEND=noninteractive \
    PATH=/opt/venv/bin:$PATH

# Disable retries while upgrading APT itself (CVE-2026-109518).
RUN apt-get -o Acquire::Retries=0 update \
    && apt-get -o Acquire::Retries=0 upgrade -y --no-install-recommends \
    && apt-get -o Acquire::Retries=0 install -y --no-install-recommends python3 ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Fail the build if a stale Ubuntu mirror cannot supply the security updates.
RUN set -eu; \
    require_version() { \
        installed="$(dpkg-query -W -f='${Version}' "$1")"; \
        dpkg --compare-versions "$installed" ge "$2" || { \
            echo "$1 $installed is older than required $2" >&2; exit 1; \
        }; \
    }; \
    require_version apt 2.8.4ubuntu0.1; \
    require_version libapt-pkg6.0t64 2.8.4ubuntu0.1; \
    require_version libc6 2.39-0ubuntu8.13; \
    require_version libc-bin 2.39-0ubuntu8.13; \
    require_version login 1:4.13+dfsg1-4ubuntu3.4; \
    require_version passwd 1:4.13+dfsg1-4ubuntu3.4

# Keep pip and the Ubuntu bootstrap wheels out of the runtime image.
FROM base AS dependencies
RUN apt-get update \
    && apt-get install -y --no-install-recommends python3-venv \
    && python3 -m venv /opt/venv
COPY requirements.txt /app/requirements.txt
RUN python -m pip install --no-cache-dir -r /app/requirements.txt \
    && python -m pip check \
    && python -m pip uninstall -y pip

FROM base
WORKDIR /app
COPY --from=dependencies /opt/venv /opt/venv
COPY state_mirror /app/state_mirror

# Non-root: the sidecar only needs read/write on the shared emptyDir, which is
# mounted with appropriate ownership by the pod spec.
RUN useradd --create-home --uid 10001 statemirror
USER 10001

# Liveness/readiness/metrics endpoint.
EXPOSE 9180

# Default to the sidecar; the init container overrides command to run restore.
ENTRYPOINT ["python", "-m"]
CMD ["state_mirror.mirror"]
