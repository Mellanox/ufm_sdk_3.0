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

"""Shared fixtures for the state_mirror unit tests."""

import fnmatch
import logging
import queue
import re

import pytest

from state_mirror.store import ConfigMapStore, RedisStore


class _Pipe:
    def __init__(self, store):
        self._store = store
        self._ops = []

    def set(self, key, value):
        self._ops.append(("set", key, value))

    def delete(self, key):
        self._ops.append(("del", key))

    def get(self, key):
        self._ops.append(("get", key))
        return self

    def execute(self):
        results = []
        for op in self._ops:
            if op[0] == "set":
                self._store[op[1]] = op[2]
                results.append(True)
            elif op[0] == "del":
                self._store.pop(op[1], None)
                results.append(1)
            else:
                results.append(self._store.get(op[1]))
        return results


def redis_match(key, pattern):
    """Glob match as Redis MATCH does it: ``\\x`` is the literal character x."""
    regex, i = "", 0
    while i < len(pattern):
        char = pattern[i]
        if char == "\\" and i + 1 < len(pattern):
            i += 1
            regex += re.escape(pattern[i])
        elif char == "*":
            regex += ".*"
        elif char == "?":
            regex += "."
        elif char == "[" and "]" in pattern[i + 1 :]:
            end = pattern.index("]", i + 1)
            regex += "[" + pattern[i + 1 : end].replace("\\", "\\\\") + "]"
            i = end
        else:
            regex += re.escape(char)
        i += 1
    return re.fullmatch(regex, key, re.DOTALL) is not None


class _FakePubSub:
    """One subscription connection of :class:`FakeRedis`, as redis-py's ``PubSub``."""

    reconnected = False

    def __init__(self, server):
        self._server = server
        self.channels = set()
        self.queue = queue.Queue()
        self.pings = 0

    def subscribe(self, *channels):
        if self._server.events_error is not None:
            raise self._server.events_error
        self._server.sessions.append(self)
        for channel in channels:
            self.channels.add(channel)
            self.queue.put({"type": "subscribe", "channel": channel.encode(), "data": 1})

    def get_message(self, timeout=0.0):
        try:
            item = self.queue.get(timeout=min(timeout, 0.02))
        except queue.Empty:
            if self._server.closed:
                raise ConnectionError("the test is over") from None
            return None
        if isinstance(item, BaseException):
            raise item
        return item

    def ping(self):
        self.pings += 1
        if not self._server.silent:
            self.queue.put({"type": "pong", "channel": None, "data": b""})

    def close(self):
        if self in self._server.sessions:
            self._server.sessions.remove(self)


class FakeRedis:
    """Minimal in-memory stand-in for the subset of redis-py the sidecar uses."""

    def __init__(self):
        self.store = {}
        self.before_eval = None
        self.published = []
        self.sessions = []
        self.events_error = None  # raised by the next subscribe
        self.events_muted = False  # a write is not announced: an event that was lost
        self.silent = False  # the server answers nothing any more, and says nothing
        self.closed = False

    # --- publish/subscribe ---------------------------------------------------

    def pubsub(self):
        return _FakePubSub(self)

    def drop_events(self, error=None):
        """Break every subscription connection."""
        for session in list(self.sessions):
            session.queue.put(error or ConnectionError("Connection closed by server."))

    def close(self):
        self.closed = True

    def get(self, key):
        return self.store.get(key)

    def set(self, key, value):
        self.store[key] = value

    def delete(self, key):
        self.store.pop(key, None)

    def pipeline(self, transaction=True):
        return _Pipe(self.store)

    def keys(self, pattern):
        return [k for k in self.store if fnmatch.fnmatch(k, pattern)]

    def scan_iter(self, match=None, count=None):
        pattern = match if match is not None else "*"
        return iter([k for k in list(self.store) if redis_match(k, pattern)])

    def ping(self):
        return True

    def eval(
        self,
        script,
        numkeys,
        body_key,
        meta_key,
        mode,
        expected_body,
        expected_meta,
        body,
        meta,
        channel="",
        payload=b"",
    ):
        if self.before_eval is not None:
            hook, self.before_eval = self.before_eval, None
            hook(self)
        current_body = self.store.get(body_key)
        current_meta = self.store.get(meta_key)
        if mode == "absent":
            if current_body is not None or current_meta is not None:
                return 0
        elif (
            current_body is None
            or current_meta is None
            or current_body != expected_body
            or current_meta != expected_meta
        ):
            return 0
        self.store[body_key] = body
        self.store[meta_key] = meta
        if channel:
            self.published.append((channel, payload))
            if not (self.events_muted or self.silent):
                for session in list(self.sessions):
                    if channel in session.channels:
                        session.queue.put({"type": "message", "channel": channel, "data": payload})
        return 1


@pytest.fixture
def fake_redis():
    server = FakeRedis()
    yield server
    server.close()


class _FakeWatch:
    END = object()

    def __init__(self, label_selector):
        self.wanted = dict(term.split("=", 1) for term in label_selector.split(",") if term)
        self.queue = queue.Queue()

    def selects(self, labels):
        return all(labels.get(label) == value for label, value in self.wanted.items())


class FakeConfigMapApi:
    """In-memory CoreV1-ish ConfigMap API for unit tests."""

    def __init__(self):
        self.objs: dict[str, dict] = {}
        self.next_resource_version = 1
        self.before_cas = None
        self.list_selectors = []
        self.watches = []
        self.watch_calls = []
        self.events_error = None  # raised by the next watch_cms
        self.events_muted = False  # a write is not announced: an event that was lost
        self.closed = False

    def probe_cms(self, label_selector):
        self.list_cms(label_selector, metadata_only=True)

    def read_cm(self, name):
        obj = self.objs.get(name)
        if obj is None:
            return None
        return {
            "name": name,
            "resource_version": obj["resource_version"],
            "annotations": dict(obj["annotations"]),
            "data": dict(obj["data"]),
            "binary_data": dict(obj["binary_data"]),
        }

    def write_cm(self, name, *, labels, annotations, data, binary_data):
        kind = "MODIFIED" if name in self.objs else "ADDED"
        self.objs[name] = {
            "resource_version": str(self.next_resource_version),
            "labels": dict(labels),
            "annotations": dict(annotations),
            "data": dict(data),
            "binary_data": dict(binary_data),
        }
        self.next_resource_version += 1
        if not self.events_muted:
            self._announce(kind, name, self.objs[name])

    def write_cm_cas(
        self,
        name,
        *,
        expected_resource_version,
        labels,
        annotations,
        data,
        binary_data,
    ):
        if self.before_cas is not None:
            hook, self.before_cas = self.before_cas, None
            hook(self)
        current = self.objs.get(name)
        current_version = current["resource_version"] if current is not None else None
        if current_version != expected_resource_version:
            return False
        self.write_cm(
            name,
            labels=labels,
            annotations=annotations,
            data=data,
            binary_data=binary_data,
        )
        return True

    def delete_cm(self, name):
        obj = self.objs.pop(name, None)
        if obj is not None:
            self._announce("DELETED", name, obj)

    # --- watch -------------------------------------------------------------

    def watch_cms(self, label_selector, *, timeout_s):
        """One watch. The test ends it (``end_watches``) or makes it fail."""
        self.watch_calls.append(label_selector)
        if self.events_error is not None:
            raise self.events_error
        watch = _FakeWatch(label_selector)
        self.watches.append(watch)
        try:
            yield None
            while True:
                try:
                    item = watch.queue.get(timeout=0.02)
                except queue.Empty:
                    if self.closed:
                        return
                    continue
                if item is _FakeWatch.END:
                    return
                if isinstance(item, BaseException):
                    raise item
                yield item
        finally:
            self.watches.remove(watch)

    def _announce(self, kind, name, obj):
        for watch in list(self.watches):
            if watch.selects(obj["labels"]):
                watch.queue.put(
                    {"type": kind, "name": name, "annotations": dict(obj["annotations"])}
                )

    def drop_events(self, error=None):
        """End every open watch, as the API server does; with ``error``, make it fail."""
        for watch in list(self.watches):
            watch.queue.put(_FakeWatch.END if error is None else error)

    def close(self):
        self.closed = True

    def list_cms(self, label_selector, *, metadata_only=False):
        wanted = dict(term.split("=", 1) for term in label_selector.split(",") if term)
        self.list_selectors.append(label_selector)
        out = []
        for name, obj in self.objs.items():
            if all(obj["labels"].get(label) == value for label, value in wanted.items()):
                out.append(
                    {
                        "name": name,
                        "resource_version": obj["resource_version"],
                        "annotations": dict(obj["annotations"]),
                        "data": dict(obj["data"]),
                        "binary_data": dict(obj["binary_data"]),
                    }
                )
        return out


@pytest.fixture
def cm_api():
    api = FakeConfigMapApi()
    yield api
    api.close()


@pytest.fixture
def cm_store(cm_api):
    return ConfigMapStore(cm_api)


@pytest.fixture(params=["redis", "configmap"])
def any_store(request, fake_redis, cm_api):
    """The same test against both backends."""
    return RedisStore(fake_redis) if request.param == "redis" else ConfigMapStore(cm_api)


@pytest.fixture(autouse=True)
def _restore_root_logging():
    """CLI tests can install a handler pointing to a temporary capture stream."""
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    yield
    root.handlers[:] = handlers
    root.setLevel(level)
