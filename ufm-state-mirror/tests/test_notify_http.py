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

"""Raw loopback receivers for the bounded notification transport."""

import errno
import socket
import threading
import time
from contextlib import closing, contextmanager

import pytest

from state_mirror import __version__, notify_http

OK = b"HTTP/1.1 200 OK\r\n"


@pytest.fixture
def transport():
    with closing(notify_http.Transport()) as sender:
        yield sender


@contextmanager
def listener(ipv6=False, port=0):
    family, host = (socket.AF_INET6, "::1") if ipv6 else (socket.AF_INET, "127.0.0.1")
    try:
        sock = socket.socket(family, socket.SOCK_STREAM)
        try:
            sock.bind((host, port))
        except OSError:
            sock.close()
            raise
    except OSError as exc:
        if ipv6 and exc.errno in (errno.EADDRNOTAVAIL, errno.EAFNOSUPPORT):
            pytest.skip("no IPv6 loopback")
        raise
    with sock:
        sock.listen()
        sock.settimeout(3)
        yield sock


@contextmanager
def receiver(reply=OK, *, ipv6=False, port=0):
    requests = []
    errors = []
    done = threading.Event()

    def serve():
        try:
            conn, _ = server.accept()
            with conn:
                conn.settimeout(3)
                data = b""
                while b"\r\n\r\n" not in data:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    data += chunk
                requests.append(data)
                if callable(reply):
                    reply(conn, done)
                elif reply:
                    conn.sendall(reply)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:
            errors.append(exc)

    with listener(ipv6, port) as server:
        thread = threading.Thread(target=serve)
        thread.start()
        try:
            yield server.getsockname()[1], requests
        finally:
            done.set()
            thread.join(4)
            assert not thread.is_alive()
        assert not errors


def no_connection(sock):
    sock.setblocking(False)
    with pytest.raises(BlockingIOError):
        sock.accept()


@pytest.mark.parametrize("code", [302, 301, 303, 307, 308])
def test_a21_a22_no_redirect(transport, code):
    with listener() as other:
        target = f"http://127.0.0.1:{other.getsockname()[1]}/other"
        reply = f"HTTP/1.1 {code} Redirect\r\nLocation: {target}\r\n\r\n".encode()
        with receiver(reply) as (port, _):
            assert transport.post(f"http://localhost:{port}", 1) == "redirect"
        no_connection(other)


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost"])
def test_a23_a25_a44_literal_address_no_proxy_or_resolver(transport, monkeypatch, host):
    real = socket.socket.connect
    addresses = []

    def connect(sock, address):
        addresses.append(address)
        return real(sock, address)

    def unexpected(*args, **kwargs):
        pytest.fail("resolver called")

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket, "getaddrinfo", unexpected)
    monkeypatch.setattr(socket, "gethostbyname", unexpected)
    with listener() as proxy, receiver() as (port, requests):
        for name in ("http_proxy", "HTTP_PROXY", "ALL_PROXY"):
            monkeypatch.setenv(name, f"http://127.0.0.1:{proxy.getsockname()[1]}")
        assert transport.post(f"http://{host}:{port}", 1) is None
        assert addresses == [("127.0.0.1", port)]
        assert len(requests) == 1
        no_connection(proxy)


def test_a24_localhost_ipv6(transport):
    with receiver(ipv6=True) as (port, requests):
        assert transport.post(f"http://localhost:{port}", 1) is None
        assert f"Host: localhost:{port}\r\n".encode() in requests[0]


def hang(conn, done):
    done.wait(3)


def test_a24a_no_fallback_on_timeout(transport):
    with receiver(hang) as (port, _), listener(ipv6=True, port=port) as other:
        assert transport.post(f"http://localhost:{port}", 0.2) == "timeout"
        no_connection(other)


@pytest.mark.parametrize("ipv6_error", [errno.EADDRNOTAVAIL, errno.ECONNREFUSED])
def test_a24b_refused_on_both_addresses(transport, monkeypatch, ipv6_error):
    calls = []

    def refuse(sock, address):
        calls.append(address)
        raise OSError(ipv6_error if sock.family == socket.AF_INET6 else errno.ECONNREFUSED, "no")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    assert transport.post("http://localhost:8080", 1) == "connect"
    assert calls == [("127.0.0.1", 8080), ("::1", 8080)]


def test_a24c_ipv4_never_tries_ipv6(transport):
    with listener(ipv6=True) as other:
        assert transport.post(f"http://127.0.0.1:{other.getsockname()[1]}", 1) == "connect"
        no_connection(other)


@pytest.mark.parametrize(
    ("suffix", "target"),
    [
        ("/cert_refresh?x=1", "/cert_refresh?x=1"),
        ("", "/"),
        ("?x", "/?x"),
        ("/caf%C3%A9?", "/caf%C3%A9?"),
    ],
)
def test_a26_a26a_request_bytes(transport, suffix, target):
    with receiver() as (port, requests):
        assert transport.post(f"http://127.0.0.1:{port}{suffix}", 1) is None
    assert requests == [
        (
            f"POST {target} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
            "Content-Length: 0\r\nConnection: close\r\n"
            f"User-Agent: ufm-state-mirror/{__version__}\r\n\r\n"
        ).encode()
    ]


def test_a27_does_not_wait_for_body(transport, caplog, monkeypatch):
    caller = threading.current_thread()
    consumed = bytearray()
    recv = socket.socket.recv

    def record(sock, size):
        data = recv(sock, size)
        if threading.current_thread() is caller:
            consumed.extend(data)
        return data

    monkeypatch.setattr(socket.socket, "recv", record)

    def stream(conn, done):
        conn.sendall(OK + b"Content-Length: 10485760\r\n\r\n")
        for _ in range(10240):
            conn.sendall(b"secret!!" * 128)
            if done.wait(0.01):
                break

    with receiver(stream) as (port, _):
        assert transport.post(f"http://localhost:{port}", 1) is None
    assert consumed == OK
    assert "secret!!" not in caplog.text


@pytest.mark.parametrize(
    ("response", "expected"),
    [
        (b"HTTP/1.0 204 No Content\r\n", None),
        (b"HTTP/1.1 299\r\n", None),
        (b"HTTP/1.1 100 Continue\r\n" + OK, "status"),
        (b"HTTP/1.1 103 Early Hints\r\n" + OK, "status"),
        (b"HTTP/1.1 404 Not Found\r\n", "status"),
        (b"HTTP/1.1 500 Error\r\n", "status"),
        (b"HTTP/2 200\r\n", "protocol"),
        (b"HTTP/1.1 20\r\n", "protocol"),
        (b"HTTP/1.1 2000\r\n", "protocol"),
        (b"HTTP/1.1 abc OK\r\n", "protocol"),
        (b"ICY 200 OK\r\n", "protocol"),
        (b"\r\n", "protocol"),
        (b"HTTP/1.1 2", "protocol"),
        (b"", "protocol"),
        (b"x" * 5000, "protocol"),
        (b"HTTP/1.1 200 ".ljust(4094) + b"\r\n", None),
        (b"HTTP/1.1 200 ".ljust(4095) + b"\r\n", "protocol"),
    ],
)
def test_a19b_a19c_a19d_a19e_a43_status(transport, response, expected):
    with receiver(response) as (port, _):
        assert transport.post(f"http://localhost:{port}", 1) == expected


@pytest.mark.parametrize("slow", [True, False])
def test_a19_a19a_deadline(transport, slow):
    def trickle(conn, done):
        for byte in OK:
            conn.sendall(bytes([byte]))
            if done.wait(0.4):
                break

    with receiver(trickle if slow else hang) as (port, _):
        start = time.monotonic()
        assert transport.post(f"http://localhost:{port}", 1) == "timeout"
        assert 1 <= time.monotonic() - start <= 1.3


@contextmanager
def blocked_request(monkeypatch, phase):
    waiting = threading.Event()
    original = notify_http._Wait.ready
    sockets = []

    sends = []
    real_send = socket.socket.send

    def send(sock, data, *args):
        if sock.family == socket.AF_INET:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
            sends.append(len(data))
        return real_send(sock, data, *args)

    def pending_connect(sock, address):
        raise BlockingIOError(errno.EINPROGRESS, "in progress")

    def ready(wait):
        for key in list(wait.selector.get_map().values()):
            if key.fileobj.family != socket.AF_INET:
                continue
            sock = key.fileobj
            if phase == "connect":
                # Simulate a TCP handshake that never becomes writable.
                wait.selector.unregister(sock)
            elif phase == "send":
                if not sends:
                    continue
            elif key.events != notify_http.selectors.EVENT_READ:
                continue
            sockets.append(sock)
            waiting.set()
        original(wait)

    monkeypatch.setattr(notify_http._Wait, "ready", ready)
    if phase == "connect":
        monkeypatch.setattr(socket.socket, "connect", pending_connect)
    if phase == "send":
        monkeypatch.setattr(socket.socket, "send", send)
    with listener() as server:
        port = server.getsockname()[1]
        path = "a" * (4 * 1024 * 1024) if phase == "send" else ""
        url = f"http://127.0.0.1:{port}/{path}"
        yield url, waiting, sockets


@pytest.mark.parametrize("phase", ["connect", "send", "receive"])
def test_a45_a45a_interrupt_wait(transport, monkeypatch, phase):
    result = []
    with blocked_request(monkeypatch, phase) as (url, waiting, sockets):
        thread = threading.Thread(target=lambda: result.append(transport.post(url, 60)))
        thread.start()
        try:
            assert waiting.wait(3)
        finally:
            transport.stop()
            thread.join(2)
        assert not thread.is_alive()
        assert result == ["stopped"]
        assert sockets[-1].fileno() == -1
