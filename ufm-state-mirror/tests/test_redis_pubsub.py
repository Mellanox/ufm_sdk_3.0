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

"""The Redis/Valkey subscription through the real redis-py.

A local server speaks as much of the protocol as a subscription needs, so what
redis-py sends, how it reports a lost connection and when it connects again by
itself are the real ones. It is not a Redis: the script that writes a manifest
and announces it is not run here. Skipped where redis-py is not installed.
"""

import socket
import socketserver
import threading
import time

import pytest

redis = pytest.importorskip("redis")

from redis.backoff import NoBackoff  # noqa: E402
from redis.retry import Retry  # noqa: E402

from state_mirror import events, keys  # noqa: E402
from state_mirror.events import READY, EventsError, RedisEvents  # noqa: E402
from state_mirror.subscriber_loop import Targets  # noqa: E402

TARGETS = Targets("fabric-a", frozenset({("ufm", "conf")}))
CHANNEL = keys.events_channel("fabric-a", "ufm")
PAYLOAD = b'{"export": "conf", "epoch": 1, "revision": 2}'


def _bulk(value):
    return b"$%d\r\n%s\r\n" % (len(value), value)


def _array(*values):
    return b"*%d\r\n" % len(values) + b"".join(
        b":%d\r\n" % value if isinstance(value, int) else _bulk(value) for value in values
    )


class _Server(socketserver.ThreadingTCPServer):
    """Answers SUBSCRIBE and PING, and delivers what the test publishes."""

    allow_reuse_address = True
    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), _Connection)
        self.connections = []
        self.subscribed = []  # (connection, channel), in the order they were made
        self.silent = False
        threading.Thread(target=self.serve_forever, daemon=True).start()

    @property
    def port(self):
        return self.server_address[1]

    def publish(self, channel, payload):
        for connection, subscribed in list(self.subscribed):
            if subscribed == channel and connection in self.connections:
                connection.request.sendall(_array(b"message", channel.encode(), payload))

    def drop_connections(self):
        for connection in list(self.connections):
            connection.request.shutdown(socket.SHUT_RDWR)

    def close(self):
        self.shutdown()
        self.drop_connections()
        self.server_close()


class _Connection(socketserver.StreamRequestHandler):
    def handle(self):
        self.server.connections.append(self)
        try:
            while True:
                command = self._read()
                if command is None:
                    return
                if not self.server.silent:
                    self._answer(command)
        except OSError:
            pass
        finally:
            self.server.connections.remove(self)

    def _read(self):
        line = self.rfile.readline()
        if not line.startswith(b"*"):
            return None
        parts = []
        for _ in range(int(line[1:])):
            size = int(self.rfile.readline()[1:])
            parts.append(self.rfile.read(size + 2)[:-2])
        return parts

    def _answer(self, command):
        name = command[0].upper()
        if name == b"SUBSCRIBE":
            for channel in command[1:]:
                self.server.subscribed.append((self, channel.decode()))
                count = sum(1 for connection, _c in self.server.subscribed if connection is self)
                self.request.sendall(_array(b"subscribe", channel, count))
        elif name == b"PING" and any(c is self for c, _channel in self.server.subscribed):
            self.request.sendall(_array(b"pong", command[1] if len(command) > 1 else b""))
        elif name == b"PING":
            self.request.sendall(b"+PONG\r\n")
        else:
            self.request.sendall(b"+OK\r\n")


@pytest.fixture
def server():
    server = _Server()
    yield server
    server.close()


@pytest.fixture(autouse=True)
def _short_waits(monkeypatch):
    monkeypatch.setattr(events, "READ_WAIT_S", 0.05)


def _client(server, **options):
    return redis.Redis(host="127.0.0.1", port=server.port, socket_timeout=2.0, **options)


def _listen(client):
    listening = RedisEvents(client).listen(TARGETS)
    assert next(listening) is READY
    return listening


def _next_key(listening, timeout=5.0):
    deadline = time.monotonic() + timeout
    for item in listening:
        if item is not None:
            return item
        assert time.monotonic() < deadline, "nothing was announced in time"
    raise AssertionError("the connection ended")


def test_ready_after_the_server_confirmed_and_an_announcement_is_the_manifest_key(server):
    listening = _listen(_client(server))
    assert [channel for _connection, channel in server.subscribed] == [CHANNEL]

    server.publish(CHANNEL, PAYLOAD)

    assert _next_key(listening) == keys.manifest_key("fabric-a", "ufm", "conf")
    listening.close()


def test_subscription_has_a_connection_of_its_own(server):
    client = _client(server)
    listening = _listen(client)

    assert client.ping()  # the client is still free for the store

    assert len(server.connections) == 2
    listening.close()


def test_ping_is_answered_on_a_subscribed_connection(server, monkeypatch):
    monkeypatch.setattr(events, "PING_INTERVAL_S", 0.1)
    monkeypatch.setattr(events, "PING_TIMEOUT_S", 0.5)
    listening = _listen(_client(server))

    deadline = time.monotonic() + 1.0
    while time.monotonic() < deadline:
        assert next(listening) is None  # pings are sent and answered; nothing fails

    listening.close()


def test_connection_the_server_closed_is_reported_not_made_again(server):
    listening = _listen(_client(server))

    server.drop_connections()

    with pytest.raises(redis.exceptions.ConnectionError):
        _next_key(listening)
    assert len(server.subscribed) == 1  # redis-py did not subscribe again


def test_connection_that_redis_py_made_again_is_given_up(server):
    """A client set up to retry connects and subscribes again without a word."""
    client = _client(
        server, retry=Retry(NoBackoff(), 3), retry_on_error=[redis.exceptions.ConnectionError]
    )
    listening = _listen(client)

    server.drop_connections()

    with pytest.raises(EventsError, match="made again"):
        _next_key(listening)
    assert len(server.subscribed) == 2  # it did subscribe again, which is how we know


def test_server_that_went_silent_is_found_by_the_ping(server, monkeypatch):
    monkeypatch.setattr(events, "PING_INTERVAL_S", 0.1)
    monkeypatch.setattr(events, "PING_TIMEOUT_S", 0.2)
    listening = _listen(_client(server))

    server.silent = True

    with pytest.raises(EventsError, match="no answer to a ping"):
        _next_key(listening)


def test_server_that_cannot_be_reached_is_a_connection_failure(server):
    client = _client(server)
    server.close()

    with pytest.raises(redis.exceptions.ConnectionError) as raised:
        next(RedisEvents(client).listen(TARGETS))

    assert RedisEvents(client).reason(raised.value) == "conn"
