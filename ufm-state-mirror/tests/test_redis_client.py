# Copyright © 2026 NVIDIA CORPORATION & AFFILIATES. ALL RIGHTS RESERVED.
#
# This software product is a proprietary product of Nvidia Corporation and its affiliates
# (the "Company") and all right, title, and interest in and to the software
# product, including all associated intellectual property rights, are and
# shall remain exclusively with the Company.
#
# This software product is governed by the End User License Agreement
# provided with the software product.
"""Redis/Sentinel timeouts, separate credentials and discovery-loop progress."""

import socket
import threading
from unittest import mock

import pytest

from state_mirror import health as health_mod
from state_mirror.health import HealthState, handle_request
from state_mirror.progress import mirror_heartbeat
from state_mirror.redis_client import RedisConfig, master_client

USER_VARS = (
    "REDIS_USERNAME",
    "REDIS_PASSWORD",
    "REDIS_SENTINEL_USERNAME",
    "REDIS_SENTINEL_PASSWORD",
)


def _clean_env(monkeypatch):
    for name in USER_VARS:
        monkeypatch.delenv(name, raising=False)


def test_from_env_reads_both_user_names(monkeypatch):
    _clean_env(monkeypatch)
    monkeypatch.setenv("REDIS_USERNAME", "ufm-plugin-ndt")
    monkeypatch.setenv("REDIS_SENTINEL_USERNAME", "sentinel-user")
    config = RedisConfig.from_env()
    assert config.username == "ufm-plugin-ndt"
    assert config.sentinel_username == "sentinel-user"


def test_from_env_without_user_names_keeps_the_default_user(monkeypatch):
    _clean_env(monkeypatch)
    monkeypatch.setenv("REDIS_PASSWORD", "pw")
    config = RedisConfig.from_env()
    assert config.username is None
    assert config.sentinel_username is None
    assert "username" not in config._common_kwargs()


def test_direct_connection_passes_user_name_and_password(monkeypatch):
    config = RedisConfig(username="u", password="p")
    with mock.patch("redis.Redis") as redis_cls:
        master_client(config)
    kwargs = redis_cls.call_args.kwargs
    assert kwargs["username"] == "u"
    assert kwargs["password"] == "p"


def test_direct_connection_without_user_name_has_no_username(monkeypatch):
    config = RedisConfig(password="p")
    with mock.patch("redis.Redis") as redis_cls:
        master_client(config)
    assert "username" not in redis_cls.call_args.kwargs


def test_sentinel_user_name_is_used_for_sentinel_only():
    config = RedisConfig(
        sentinel_hosts=[("s", 26379)],
        username="data-user",
        password="data-pw",
        sentinel_username="sentinel-user",
        sentinel_password="sentinel-pw",
    )
    with mock.patch("redis.sentinel.Sentinel") as sentinel_cls:
        master_client(config)
    sentinel_kwargs = sentinel_cls.call_args.kwargs["sentinel_kwargs"]
    assert sentinel_kwargs["username"] == "sentinel-user"
    assert sentinel_kwargs["password"] == "sentinel-pw"
    data_kwargs = sentinel_cls.return_value.master_for.call_args.kwargs
    assert data_kwargs["username"] == "data-user"
    assert data_kwargs["password"] == "data-pw"


def test_sentinel_without_sentinel_user_name_sends_none_to_sentinel():
    config = RedisConfig(sentinel_hosts=[("s", 26379)], username="data-user")
    with mock.patch("redis.sentinel.Sentinel") as sentinel_cls:
        master_client(config)
    assert "username" not in sentinel_cls.call_args.kwargs["sentinel_kwargs"]


@pytest.mark.parametrize("timeouts", [(5.0, 5.0), (1.25, 0.75)])
@pytest.mark.parametrize("sentinel_auth", [False, True])
@pytest.mark.parametrize("tls", [False, True])
def test_real_pools_bound_sentinel_io_without_mixing_credentials(timeouts, sentinel_auth, tls):
    from redis.connection import SSLConnection

    read_timeout, connect_timeout = timeouts
    config = RedisConfig(
        sentinel_hosts=[("sentinel-a", 26379), ("sentinel-b", 26379)],
        username="data-user",
        password="data-password",
        sentinel_username="sentinel-user" if sentinel_auth else None,
        sentinel_password="sentinel-password" if sentinel_auth else None,
        use_tls=tls,
        ca_cert="/certs/test-ca.pem" if tls else None,
        socket_timeout=read_timeout,
        socket_connect_timeout=connect_timeout,
    )
    client = master_client(config)
    master_pool = client.connection_pool
    master_kwargs = master_pool.connection_kwargs
    assert master_kwargs["socket_timeout"] == read_timeout
    assert master_kwargs["socket_connect_timeout"] == connect_timeout
    assert master_kwargs["username"] == "data-user"
    assert master_kwargs["password"] == "data-password"
    for node in master_pool.sentinel_manager.sentinels:
        pool = node.connection_pool
        kwargs = pool.connection_kwargs
        assert kwargs["socket_timeout"] == read_timeout
        assert kwargs["socket_connect_timeout"] == connect_timeout
        assert kwargs["username"] == config.sentinel_username
        assert kwargs["password"] == config.sentinel_password
        assert issubclass(pool.connection_class, SSLConnection) is tls
        assert kwargs.get("ssl_ca_certs") == config.ca_cert
    assert master_kwargs.get("ssl_ca_certs") == config.ca_cert


class _Clock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class _Socket:
    """Only transport writes are needed; the test supplies decoded replies."""

    def __init__(self):
        self.command = b""

    def sendall(self, command):
        self.command = bytes(command)

    def shutdown(self, *_args):
        pass

    def close(self):
        pass


@pytest.mark.parametrize("failure_stage", ["connect", "read"])
@pytest.mark.parametrize("background", [False, True])
def test_discovery_timeouts_progress_only_the_calling_loop_and_recover(
    monkeypatch, failure_stage, background
):
    from redis.connection import Connection
    from redis.exceptions import TimeoutError as RedisTimeout
    from redis.sentinel import MasterNotFoundError

    # Eight sequential five-second failures outlast the thirty-second liveness
    # window even though every individual network operation is bounded.
    hosts = [(f"sentinel-{n}", 26379) for n in range(8)]
    client = master_client(RedisConfig(sentinel_hosts=hosts))
    clock = _Clock()
    monkeypatch.setattr(health_mod.time, "monotonic", clock)
    state = HealthState()
    state.tick(0, 0)
    attempts = []
    liveness = []
    recovered = False

    def connect(connection):
        if not recovered:
            attempts.append((connection.host, connection.port))
            if failure_stage == "connect":
                assert connection.socket_connect_timeout == 5.0
                clock.advance(connection.socket_connect_timeout)
                liveness.append(handle_request("/healthz", state)[0])
                raise socket.timeout("injected dropped Sentinel connection")
        return _Socket()

    def read_response(connection, *_args, **_kwargs):
        if not recovered:
            assert connection.socket_timeout == 5.0
            clock.advance(connection.socket_timeout)
            liveness.append(handle_request("/healthz", state)[0])
            raise RedisTimeout("injected silent Sentinel")
        command = connection._sock.command
        if b"SENTINEL" in command:
            return [
                [
                    b"name",
                    b"ufm",
                    b"ip",
                    b"127.0.0.1",
                    b"port",
                    b"6379",
                    b"flags",
                    b"master",
                    b"num-other-sentinels",
                    b"2",
                ]
            ]
        return b"PONG" if b"PING" in command else b"OK"

    monkeypatch.setattr(Connection, "_connect", connect)
    monkeypatch.setattr(Connection, "read_response", read_response)
    monkeypatch.setattr(Connection, "can_read", lambda *_args, **_kwargs: False)
    errors = []

    def ping():
        try:
            client.ping()
        except Exception as exc:
            errors.append(exc)

    token = mirror_heartbeat.set(state.heartbeat)
    try:
        if background:
            thread = threading.Thread(target=ping)
            thread.start()
            thread.join(timeout=5)
            assert not thread.is_alive()
        else:
            ping()
        assert len(errors) == 1
        assert isinstance(errors[0], MasterNotFoundError)
        assert attempts == hosts  # No extra retry was added to any connection.
        assert clock.now == 140.0
        if background:
            # Event/subscriber work must never keep a stalled mirror alive.
            assert handle_request("/healthz", state)[0] == 503
            assert 503 in liveness
        else:
            assert liveness == [200] * len(hosts)
            assert handle_request("/healthz", state)[0] == 200

        recovered = True
        assert client.ping() is True
        assert handle_request("/healthz", state)[0] == 200
        clock.advance(31)
        assert handle_request("/healthz", state)[0] == 503
    finally:
        mirror_heartbeat.reset(token)
        client.close()
        for node in client.connection_pool.sentinel_manager.sentinels:
            node.close()
