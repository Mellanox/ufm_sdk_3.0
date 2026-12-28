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

"""Bounded, cancellable HTTP POST for the subscriber's loopback reload hook."""

from __future__ import annotations

import re
import selectors
import socket
import threading
import time
from contextlib import ExitStack, suppress
from urllib.parse import urlsplit

from state_mirror import __version__
from state_mirror.classifier import _is_loopback_url

FAILURES = ("connect", "timeout", "status", "redirect", "protocol", "internal")
_MAX_LINE = 4096
_STATUS = re.compile(rb"HTTP/1\.[01] ([1-5][0-9]{2})(?: [^\r\n]*)?")


class _Stopped(Exception):
    pass


def _request(url: str) -> bytes:
    parts = urlsplit(url)
    target = parts.path or "/"
    if "?" in url:
        target += "?" + parts.query
    return (
        f"POST {target} HTTP/1.1\r\n"
        f"Host: {parts.netloc}\r\n"
        "Content-Length: 0\r\n"
        "Connection: close\r\n"
        f"User-Agent: ufm-state-mirror/{__version__}\r\n\r\n"
    ).encode("ascii")


def _status(line: bytes) -> str | None:
    match = _STATUS.fullmatch(line)
    if not match:
        return "protocol"
    code = int(match[1])
    if 200 <= code < 300:
        return None
    return "redirect" if 300 <= code < 400 else "status"


class Transport:
    """One worker owns the sockets. Only stop() is called from another thread."""

    def __init__(self) -> None:
        self._stopped = threading.Event()
        self._reader, self._writer = socket.socketpair()
        self._writer.setblocking(False)

    def stop(self) -> None:
        self._stopped.set()
        # The wakeup may already be queued or the worker may have exited.
        with suppress(OSError):
            self._writer.send(b"x")

    def close(self) -> None:
        self._reader.close()
        self._writer.close()

    def post(self, url: str, timeout: float) -> str | None:
        """Return None on acknowledgement, a failure reason, or 'stopped'."""
        if not _is_loopback_url(url):
            return "internal"
        parts = urlsplit(url)
        deadline = time.monotonic() + timeout
        request = _request(url)
        try:
            with ExitStack() as stack:
                selector = stack.enter_context(selectors.DefaultSelector())
                selector.register(self._reader, selectors.EVENT_READ)
                wait = _Wait(selector, self._stopped, deadline)
                try:
                    sock = _connect(stack, wait, socket.AF_INET, "127.0.0.1", parts.port)
                except ConnectionRefusedError:
                    if parts.hostname != "localhost":
                        raise
                    sock = _connect(stack, wait, socket.AF_INET6, "::1", parts.port)
                return _exchange(sock, wait, request)
        except _Stopped:
            return "stopped"
        except TimeoutError:
            return "timeout"
        except OSError:
            return "connect"


class _Wait:
    """Share a monotonic deadline and cancellation signal across all phases."""

    def __init__(self, selector, stopped, deadline):
        self.selector = selector
        self.stopped = stopped
        self.deadline = deadline

    def remaining(self) -> float:
        if self.stopped.is_set():
            raise _Stopped
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError
        return left

    def ready(self) -> None:
        while not self.selector.select(self.remaining()):
            continue
        self.remaining()  # Stop takes precedence even when both sockets are ready.


def _connect(stack, wait, family, address, port):
    wait.remaining()
    sock = stack.enter_context(socket.socket(family, socket.SOCK_STREAM))
    sock.setblocking(False)
    wait.selector.register(sock, selectors.EVENT_WRITE)
    try:
        try:
            sock.connect((address, port))
        except BlockingIOError:
            wait.ready()
            error = sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
            if error:
                raise OSError(error, "connect") from None
    except OSError:
        wait.selector.unregister(sock)
        raise
    return sock


def _exchange(sock, wait, request: bytes) -> str | None:
    data = memoryview(request)
    while data:
        wait.ready()
        try:
            sent = sock.send(data)
        except BlockingIOError:
            continue
        if not sent:
            raise ConnectionError
        data = data[sent:]

    wait.selector.modify(sock, selectors.EVENT_READ)
    line = bytearray()
    while len(line) < _MAX_LINE:
        # Consume exactly the status line, even if the server already sent a body.
        wait.remaining()
        try:
            chunk = sock.recv(1)
        except BlockingIOError:
            wait.ready()
            continue
        if not chunk:
            break
        line.extend(chunk)
        if line.endswith(b"\r\n"):
            return _status(bytes(line[:-2]))
    return "protocol"
