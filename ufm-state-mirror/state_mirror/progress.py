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

"""Backend progress belongs only to the mirror loop making the call."""

from contextvars import ContextVar
from typing import Callable, Optional

# The subscriber and event listener share the store. Their traffic must never
# mask a stalled mirror loop. Only the loop installs a callback in its context.
mirror_heartbeat: ContextVar[Optional[Callable[[], None]]] = ContextVar(
    "mirror_heartbeat", default=None
)


def backend_progress() -> None:
    beat = mirror_heartbeat.get()
    if beat is not None:
        beat()
