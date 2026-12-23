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

"""Unit tests for the StateMirror handlers (blob, directory, sqlite)."""

import os
import sqlite3
import stat

import pytest

from state_mirror import wire
from state_mirror.classifier import Entry
from state_mirror.handlers import base, directory, make_handler
from state_mirror.handlers.base import BaseHandler, MirrorOutcome
from state_mirror.handlers.blob import BlobHandler
from state_mirror.handlers.directory import DirectoryHandler
from state_mirror.handlers.sqlite import SqliteHandler
from state_mirror.store import RedisStore

UFM_VERSION = "7.0.1"
WRITTEN_BY = "state-mirror:test"


def _handler(entry, client):
    return make_handler(entry, RedisStore(client), UFM_VERSION, WRITTEN_BY)


class TestBlobHandler:
    def test_mirror_then_restore_roundtrip(self, fake_redis, tmp_path):
        src = tmp_path / "a.json"
        src.write_bytes(b'{"v": 1}')
        entry = Entry.from_dict({"path": str(src), "handler": "blob", "redis_key": "ufm:state:a"})
        handler = _handler(entry, fake_redis)
        assert isinstance(handler, BlobHandler)

        assert handler.mirror().outcome is MirrorOutcome.WROTE
        # unchanged -> idempotent no-op
        assert handler.mirror().outcome is MirrorOutcome.READ_OK
        # change -> ships again
        src.write_bytes(b'{"v": 2}')
        assert handler.mirror().outcome is MirrorOutcome.WROTE

        # restore into a fresh location
        dest = tmp_path / "restored" / "a.json"
        restore_entry = Entry.from_dict(
            {"path": str(dest), "handler": "blob", "redis_key": "ufm:state:a"}
        )
        assert _handler(restore_entry, fake_redis).restore() is True
        assert dest.read_bytes() == b'{"v": 2}'

    def test_restore_missing_returns_false(self, fake_redis, tmp_path):
        entry = Entry.from_dict(
            {
                "path": str(tmp_path / "x"),
                "handler": "blob",
                "redis_key": "ufm:state:none",
            }
        )
        assert _handler(entry, fake_redis).restore() is False

    def test_bootstrap_empty(self, fake_redis, tmp_path):
        dest = tmp_path / "empty.conf"
        entry = Entry.from_dict(
            {
                "path": str(dest),
                "handler": "blob",
                "redis_key": "ufm:state:empty",
                "baseline": "empty",
            }
        )
        _handler(entry, fake_redis).bootstrap()
        assert dest.read_bytes() == b""
        # bootstrap also pushed to redis, so a fresh restore now succeeds
        assert _handler(entry, fake_redis).restore() is True

    def test_on_delete(self, fake_redis, tmp_path):
        src = tmp_path / "a.json"
        src.write_bytes(b"x")
        entry = Entry.from_dict({"path": str(src), "handler": "blob", "redis_key": "ufm:state:a"})
        h = _handler(entry, fake_redis)
        h.mirror()
        h.on_delete()
        assert fake_redis.get("ufm:state:a") is None
        assert fake_redis.get("ufm:state:a:meta") is None

    def test_mirror_propagates_local_inspection_error(self, fake_redis, tmp_path, monkeypatch):
        src = tmp_path / "a.json"
        src.write_bytes(b"content")
        entry = Entry.from_dict({"path": str(src), "handler": "blob", "redis_key": "ufm:state:a"})
        handler = _handler(entry, fake_redis)

        def deny_stat(_path):
            raise PermissionError("cannot inspect local file")

        with monkeypatch.context() as patch:
            patch.setattr(base.os, "stat", deny_stat)
            with pytest.raises(PermissionError):
                handler.mirror()


class TestDirectoryHandler:
    def test_directory_roundtrip(self, fake_redis, tmp_path):
        root = tmp_path / "plugins"
        (root / "sub").mkdir(parents=True)
        (root / "a.conf").write_bytes(b"AAA")
        (root / "sub" / "b.conf").write_bytes(b"BBB")
        entry = Entry.from_dict(
            {
                "path": str(root),
                "handler": "directory",
                "redis_key_prefix": "ufm:cfg:plugins:",
                "recursive": True,
            }
        )
        handler = _handler(entry, fake_redis)
        assert isinstance(handler, DirectoryHandler)
        assert handler.mirror().outcome is MirrorOutcome.WROTE
        assert fake_redis.get("ufm:cfg:plugins:a.conf") == b"AAA"
        assert fake_redis.get("ufm:cfg:plugins:sub/b.conf") == b"BBB"

        dest = tmp_path / "restored"
        restore_entry = Entry.from_dict(
            {
                "path": str(dest),
                "handler": "directory",
                "redis_key_prefix": "ufm:cfg:plugins:",
                "recursive": True,
            }
        )
        assert _handler(restore_entry, fake_redis).restore() is True
        assert (dest / "a.conf").read_bytes() == b"AAA"
        assert (dest / "sub" / "b.conf").read_bytes() == b"BBB"

    def test_child_delete(self, fake_redis, tmp_path):
        root = tmp_path / "plugins"
        root.mkdir()
        (root / "a.conf").write_bytes(b"AAA")
        entry = Entry.from_dict(
            {
                "path": str(root),
                "handler": "directory",
                "redis_key_prefix": "ufm:cfg:plugins:",
            }
        )
        handler = _handler(entry, fake_redis)
        handler.mirror()
        handler.on_delete_child("a.conf")
        assert fake_redis.get("ufm:cfg:plugins:a.conf") is None

    def test_present_non_directory_root_fails_reconcile(self, fake_redis, tmp_path):
        root = tmp_path / "plugins"
        root.write_bytes(b"not a directory")
        entry = Entry.from_dict(
            {
                "path": str(root),
                "handler": "directory",
                "redis_key_prefix": "ufm:cfg:plugins:",
                "recursive": True,
            }
        )
        result = _handler(entry, fake_redis).mirror()
        assert result.succeeded is False
        assert isinstance(result.failures[0], NotADirectoryError)
        assert result.backend_failures == ()

    def test_mirror_propagates_backend_error(self, fake_redis, tmp_path, monkeypatch):
        # A backend failure on a child must NOT be swallowed: it propagates so
        # the caller records the outage instead of seeing a healthy run (FIX-2).
        root = tmp_path / "plugins"
        root.mkdir()
        (root / "a.conf").write_bytes(b"AAA")
        entry = Entry.from_dict(
            {"path": str(root), "handler": "directory", "redis_key_prefix": "ufm:cfg:plugins:"}
        )
        handler = _handler(entry, fake_redis)

        def boom(*_a, **_k):
            raise wire.WireError("backend down", reason="conn")

        monkeypatch.setattr(handler.store, "get_meta", boom)
        result = handler.mirror()
        assert result.outcome is MirrorOutcome.LOCAL_NOOP
        assert len(result.failures) == 1
        assert isinstance(result.failures[0], wire.WireError)

    def test_mirror_skips_unreadable_child(self, fake_redis, tmp_path, monkeypatch):
        # A local read error for one child is skipped (not fatal) so the rest of
        # the tree still mirrors (FIX-2).
        root = tmp_path / "plugins"
        root.mkdir()
        (root / "a.conf").write_bytes(b"AAA")
        (root / "b.conf").write_bytes(b"BBB")
        entry = Entry.from_dict(
            {"path": str(root), "handler": "directory", "redis_key_prefix": "ufm:cfg:plugins:"}
        )
        handler = _handler(entry, fake_redis)
        real_read = handler._read_file_nofollow

        def selective(path):
            if path.endswith("a.conf"):
                raise OSError("unreadable")
            return real_read(path)

        monkeypatch.setattr(handler, "_read_file_nofollow", selective)
        result = handler.mirror()
        assert result.outcome is MirrorOutcome.WROTE
        assert len(result.failures) == 1  # b.conf still shipped despite a.conf failing
        assert fake_redis.get("ufm:cfg:plugins:a.conf") is None
        assert fake_redis.get("ufm:cfg:plugins:b.conf") == b"BBB"

    def test_directory_refuses_symlink_child(self, fake_redis, tmp_path):
        root = tmp_path / "plugins"
        root.mkdir()
        secret = tmp_path / "secret"
        secret.write_bytes(b"do-not-copy")
        (root / "linked.conf").symlink_to(secret)
        entry = Entry.from_dict(
            {"path": str(root), "handler": "directory", "redis_key_prefix": "ufm:cfg:"}
        )
        result = _handler(entry, fake_redis).mirror()
        assert result.outcome is MirrorOutcome.LOCAL_NOOP
        assert not result.failures
        assert fake_redis.get("ufm:cfg:linked.conf") is None

    def test_recursive_directory_skips_symlink_child(self, fake_redis, tmp_path):
        root = tmp_path / "plugins"
        root.mkdir()
        secret = tmp_path / "secret"
        secret.write_bytes(b"do-not-copy")
        (root / "linked.conf").symlink_to(secret)
        entry = Entry.from_dict(
            {
                "path": str(root),
                "handler": "directory",
                "redis_key_prefix": "ufm:cfg:",
                "recursive": True,
            }
        )
        result = _handler(entry, fake_redis).mirror()
        assert result.outcome is MirrorOutcome.LOCAL_NOOP
        assert not result.failures
        assert fake_redis.get("ufm:cfg:linked.conf") is None

    def test_directory_refuses_symlink_parent_component(self, fake_redis, tmp_path):
        root = tmp_path / "plugins"
        outside = tmp_path / "outside"
        root.mkdir()
        outside.mkdir()
        (outside / "secret.conf").write_bytes(b"secret")
        (root / "sub").symlink_to(outside, target_is_directory=True)

        entry = Entry.from_dict(
            {
                "path": str(root),
                "handler": "directory",
                "redis_key_prefix": "ufm:cfg:",
                "recursive": True,
            }
        )
        handler = _handler(entry, fake_redis)
        with pytest.raises(OSError, match="Not a directory|Too many levels"):
            handler._read_file_nofollow("sub/secret.conf")

    def test_recursive_walk_error_fails_reconcile(self, fake_redis, tmp_path, monkeypatch):
        root = tmp_path / "plugins"
        root.mkdir()
        entry = Entry.from_dict(
            {
                "path": str(root),
                "handler": "directory",
                "redis_key_prefix": "ufm:cfg:plugins:",
                "recursive": True,
            }
        )
        handler = _handler(entry, fake_redis)

        def fail_walk(_root, *, onerror):
            onerror(PermissionError("cannot traverse local subtree"))
            return iter(())

        with monkeypatch.context() as patch:
            patch.setattr(os, "walk", fail_walk)
            result = handler.mirror()
        assert result.succeeded is False
        assert isinstance(result.failures[0], PermissionError)
        assert result.backend_failures == ()

    def test_traversal_failure_preserves_earlier_backend_failure(
        self, fake_redis, tmp_path, monkeypatch
    ):
        root = tmp_path / "plugins"
        root.mkdir()
        child = root / "a.conf"
        child.write_bytes(b"AAA")
        entry = Entry.from_dict(
            {
                "path": str(root),
                "handler": "directory",
                "redis_key_prefix": "ufm:cfg:plugins:",
                "recursive": True,
            }
        )
        handler = _handler(entry, fake_redis)
        backend_failure = wire.WireError("backend down", reason="conn")

        def partial_walk():
            yield "a.conf", str(child)
            raise PermissionError("cannot traverse later subtree")

        def backend_down(*_args):
            raise backend_failure

        monkeypatch.setattr(handler, "_iter_local_files", partial_walk)
        monkeypatch.setattr(handler, "_push_if_changed", backend_down)
        result = handler.mirror()
        assert len(result.failures) == 2
        assert result.failures[0] is backend_failure
        assert isinstance(result.failures[1], PermissionError)
        assert result.backend_failures == (backend_failure,)

    def test_directory_restore_fails_closed_on_out_of_root_key(self, fake_redis, tmp_path):
        root = tmp_path / "plugins"
        safe_key = "ufm:cfg:plugins:safe.conf"
        key = "ufm:cfg:plugins:../escaped"
        body = b"unsafe"
        wire.write_pair(
            fake_redis,
            safe_key,
            b"safe",
            wire.build_meta(b"safe", "directory", UFM_VERSION, WRITTEN_BY),
        )
        wire.write_pair(
            fake_redis,
            key,
            body,
            wire.build_meta(body, "directory", UFM_VERSION, WRITTEN_BY),
        )
        entry = Entry.from_dict(
            {
                "path": str(root),
                "handler": "directory",
                "redis_key_prefix": "ufm:cfg:plugins:",
                "recursive": True,
            }
        )
        with pytest.raises(wire.WireError, match="out-of-root"):
            _handler(entry, fake_redis).restore()
        assert not (root / "safe.conf").exists()
        assert not (tmp_path / "escaped").exists()

    def test_directory_restore_refuses_symlink_parent(self, fake_redis, tmp_path):
        root = tmp_path / "plugins"
        outside = tmp_path / "outside"
        root.mkdir()
        outside.mkdir()
        (root / "sub").symlink_to(outside, target_is_directory=True)
        key = "ufm:cfg:plugins:sub/file.conf"
        body = b"safe"
        wire.write_pair(
            fake_redis,
            key,
            body,
            wire.build_meta(body, "directory", UFM_VERSION, WRITTEN_BY),
        )
        entry = Entry.from_dict(
            {
                "path": str(root),
                "handler": "directory",
                "redis_key_prefix": "ufm:cfg:plugins:",
                "recursive": True,
            }
        )
        with pytest.raises(OSError, match="Not a directory|Too many levels"):
            _handler(entry, fake_redis).restore()
        assert not (outside / "file.conf").exists()

    def test_directory_restore_new_child_uses_deterministic_readable_mode(
        self, fake_redis, tmp_path
    ):
        root = tmp_path / "plugins"
        key = "ufm:cfg:plugins:new.conf"
        body = b"config"
        wire.write_pair(
            fake_redis,
            key,
            body,
            wire.build_meta(body, "directory", UFM_VERSION, WRITTEN_BY),
        )
        entry = Entry.from_dict(
            {
                "path": str(root),
                "handler": "directory",
                "redis_key_prefix": "ufm:cfg:plugins:",
            }
        )
        old_umask = os.umask(0o077)
        try:
            assert _handler(entry, fake_redis).restore() is True
        finally:
            os.umask(old_umask)
        mode = stat.S_IMODE((root / "new.conf").stat().st_mode)
        assert mode == directory.DEFAULT_RESTORED_FILE_MODE

    def test_directory_restore_new_subdirs_use_deterministic_traversable_mode(
        self, fake_redis, tmp_path
    ):
        root = tmp_path / "plugins"
        preserved = root / "preserved"
        preserved.mkdir(parents=True)
        preserved.chmod(0o700)
        key = "ufm:cfg:plugins:preserved/tools/nvp/new.conf"
        body = b"config"
        wire.write_pair(
            fake_redis,
            key,
            body,
            wire.build_meta(body, "directory", UFM_VERSION, WRITTEN_BY),
        )
        entry = Entry.from_dict(
            {
                "path": str(root),
                "handler": "directory",
                "redis_key_prefix": "ufm:cfg:plugins:",
                "recursive": True,
            }
        )
        old_umask = os.umask(0o077)
        try:
            assert _handler(entry, fake_redis).restore() is True
        finally:
            os.umask(old_umask)

        assert stat.S_IMODE(preserved.stat().st_mode) == 0o700
        assert stat.S_IMODE((preserved / "tools").stat().st_mode) == (
            directory.DEFAULT_RESTORED_DIR_MODE
        )
        assert stat.S_IMODE((preserved / "tools" / "nvp").stat().st_mode) == (
            directory.DEFAULT_RESTORED_DIR_MODE
        )
        assert stat.S_IMODE((preserved / "tools" / "nvp" / "new.conf").stat().st_mode) == (
            directory.DEFAULT_RESTORED_FILE_MODE
        )

    def test_directory_restore_chown_failure_is_nonfatal(self, fake_redis, tmp_path, monkeypatch):
        root = tmp_path / "plugins"
        root.mkdir()
        (root / "existing.conf").write_bytes(b"old")
        key = "ufm:cfg:plugins:existing.conf"
        body = b"new"
        wire.write_pair(
            fake_redis,
            key,
            body,
            wire.build_meta(body, "directory", UFM_VERSION, WRITTEN_BY),
        )
        entry = Entry.from_dict(
            {
                "path": str(root),
                "handler": "directory",
                "redis_key_prefix": "ufm:cfg:plugins:",
            }
        )
        monkeypatch.setattr(directory.os, "geteuid", lambda: 0)

        def deny_chown(*_args):
            raise PermissionError

        monkeypatch.setattr(directory.os, "fchown", deny_chown)
        assert _handler(entry, fake_redis).restore() is True
        assert (root / "existing.conf").read_bytes() == body


class TestSqliteHandler:
    @staticmethod
    def _make_db(path, rows):
        conn = sqlite3.connect(path)
        conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT)")
        conn.executemany("INSERT INTO t (v) VALUES (?)", [(r,) for r in rows])
        conn.commit()
        conn.close()

    def test_change_counter_increases(self, tmp_path):
        db = str(tmp_path / "gv.db")
        self._make_db(db, ["a"])
        c1 = SqliteHandler.read_change_counter(db)
        assert c1 > 0
        conn = sqlite3.connect(db)
        conn.execute("INSERT INTO t (v) VALUES ('b')")
        conn.commit()
        conn.close()
        assert SqliteHandler.read_change_counter(db) > c1

    def test_change_counter_missing_file(self, tmp_path):
        assert SqliteHandler.read_change_counter(str(tmp_path / "nope.db")) == 0

    def test_snapshot_mirror_and_restore(self, fake_redis, tmp_path):
        db = str(tmp_path / "gv.db")
        self._make_db(db, ["a", "b", "c"])
        entry = Entry.from_dict(
            {
                "path": db,
                "handler": "sqlite",
                "redis_key": "ufm:sqlite:gv.db",
                "snapshot_method": "online_backup",
            }
        )
        handler = _handler(entry, fake_redis)
        assert isinstance(handler, SqliteHandler)
        assert handler.mirror().outcome is MirrorOutcome.WROTE

        # restore to a new path and confirm it opens with the same rows
        dest = str(tmp_path / "restored" / "gv.db")
        restore_entry = Entry.from_dict(
            {"path": dest, "handler": "sqlite", "redis_key": "ufm:sqlite:gv.db"}
        )
        assert _handler(restore_entry, fake_redis).restore() is True
        assert os.path.exists(dest)
        conn = sqlite3.connect(dest)
        count = conn.execute("SELECT COUNT(*) FROM t").fetchone()[0]
        conn.close()
        assert count == 3


class TestRestorePreservesIdentity:
    """The root-run restore must not strip a file's original owner/mode when it
    overwrites it via tmp+rename (e.g. conf/* is ufmapp 731:731)."""

    def test_reapplies_owner_and_mode_on_overwrite(self, tmp_path, monkeypatch):
        dest = tmp_path / "conf" / "unhealthy_ports_counters.csv"
        dest.parent.mkdir(parents=True)
        dest.write_bytes(b"old")

        real_stat = os.stat
        # Pretend the pre-existing file is owned by ufmapp 731:731, mode 0640.
        seeded = os.stat_result((0o100640, 0, 0, 1, 731, 731, 3, 0, 0, 0))

        def fake_stat(p, *a, **k):
            if os.fspath(p) == str(dest):
                return seeded
            return real_stat(p, *a, **k)

        chown_calls: list = []
        chmod_calls: list = []
        monkeypatch.setattr(base.os, "stat", fake_stat)
        monkeypatch.setattr(base.os, "geteuid", lambda: 0)  # pretend root
        # Applied to the temporary file, before it takes the name.
        monkeypatch.setattr(
            base.os, "fchown", lambda fd, u, g: chown_calls.append((os.path.exists(dest), u, g))
        )
        real_fchmod = os.fchmod

        def fchmod(fd, m):
            chmod_calls.append((dest.read_bytes(), m))
            real_fchmod(fd, m)

        monkeypatch.setattr(base.os, "fchmod", fchmod)

        BaseHandler._write_file(str(dest), b"new content")

        assert dest.read_bytes() == b"new content"
        assert chown_calls == [(True, 731, 731)]
        assert chmod_calls == [(b"old", 0o640)]

    def test_skips_chown_when_not_root(self, tmp_path, monkeypatch):
        dest = tmp_path / "f.conf"
        dest.write_bytes(b"old")
        chown_calls: list = []
        monkeypatch.setattr(base.os, "geteuid", lambda: 1000)
        monkeypatch.setattr(base.os, "chown", lambda p, u, g: chown_calls.append(p))

        BaseHandler._write_file(str(dest), b"new")

        assert dest.read_bytes() == b"new"
        assert chown_calls == []  # non-root: best-effort skip, never raises

    def test_new_destination_is_left_to_default_ownership(self, tmp_path, monkeypatch):
        dest = tmp_path / "brand_new.conf"  # does not pre-exist
        chown_calls: list = []
        monkeypatch.setattr(base.os, "geteuid", lambda: 0)
        monkeypatch.setattr(base.os, "chown", lambda p, u, g: chown_calls.append(p))

        BaseHandler._write_file(str(dest), b"hello")

        assert dest.read_bytes() == b"hello"
        assert chown_calls == []  # first-install file -> consumer owns it


def test_unreadable_child_is_reported_once_and_remains_a_failure(
    fake_redis, tmp_path, monkeypatch, caplog
):
    (tmp_path / "private").write_bytes(b"secret")
    entry = Entry.from_dict(
        {
            "path": str(tmp_path),
            "handler": "directory",
            "redis_key_prefix": "files:",
        }
    )
    handler = _handler(entry, fake_redis)
    real_read = handler._read_file_nofollow

    def denied(path):
        raise PermissionError(13, "Permission denied", path)

    monkeypatch.setattr(handler, "_read_file_nofollow", denied)
    assert not handler.mirror().succeeded
    assert not handler.mirror().succeeded
    assert len([record for record in caplog.records if "cannot publish" in record.message]) == 1
    assert all(record.exc_info is None for record in caplog.records)
    monkeypatch.setattr(handler, "_read_file_nofollow", real_read)
    assert handler.mirror().succeeded
    monkeypatch.setattr(handler, "_read_file_nofollow", denied)
    assert not handler.mirror().succeeded
    assert len([record for record in caplog.records if "cannot publish" in record.message]) == 2
