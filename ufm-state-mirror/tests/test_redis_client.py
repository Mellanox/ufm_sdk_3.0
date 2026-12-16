# Copyright © 2026 NVIDIA CORPORATION & AFFILIATES. ALL RIGHTS RESERVED.
#
# This software product is a proprietary product of Nvidia Corporation and its affiliates
# (the "Company") and all right, title, and interest in and to the software
# product, including all associated intellectual property rights, are and
# shall remain exclusively with the Company.
#
# This software product is governed by the End User License Agreement
# provided with the software product.
"""Redis connection settings: user names for the data and the Sentinel connection."""

from unittest import mock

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
