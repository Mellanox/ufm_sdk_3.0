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

"""Mode and owner of a restored file: recorded when published, checked when restored."""

import json
import os
import shutil
import stat

import pytest

from state_mirror import restore, restore_owner, wire
from state_mirror.classifier import Classifier
from state_mirror.handlers import make_handler
from state_mirror.restore_owner import RestoreRefused
from state_mirror.store import RedisStore

UFM_VERSION = "7.0.1"
WRITTEN_BY = "state-mirror:test"
PLUGIN = wire.Identity("fabric-a", "plugin:ndt")
PREFIX = "ufm:fabric-a:owner:plugin:ndt:"


class FakePublication:
    def __init__(self):
        self.identity = PLUGIN
        self.files = []

    def stamp(self, export):
        return 1, 1

    def published(self, file):
        self.files.append(file)


def _classifier(root, members):
    return Classifier.from_dict(
        {
            "schemaVersion": 2,
            "deploymentId": "fabric-a",
            "owner": "plugin:ndt",
            "exports": [
                {
                    "name": "config",
                    "root": str(root),
                    "sharedRoot": "/opt/ufm/files/conf",
                    "members": members,
                }
            ],
        }
    )


def _handlers(classifier, client, publication=None):
    store = RedisStore(client)
    return [
        make_handler(e, store, UFM_VERSION, WRITTEN_BY, publication=publication)
        for e in classifier.entries
    ]


def _meta(client, relpath):
    return json.loads(client.store[PREFIX + "config:" + relpath + wire.META_SUFFIX])


def _set_meta(client, relpath, **fields):
    key = PREFIX + "config:" + relpath + wire.META_SUFFIX
    meta = json.loads(client.store[key])
    meta.update(fields)
    client.store[key] = json.dumps(meta).encode()


def _mode(path):
    return stat.S_IMODE(os.lstat(path).st_mode)


def _publish_tree(client, root):
    """A private file and a private directory, published by the plugin."""
    (root / "plugins" / "secret").mkdir(parents=True)
    os.chmod(root / "plugins" / "secret", 0o700)
    (root / "plugins" / "secret" / "cv_credentials").write_bytes(b"token")
    os.chmod(root / "plugins" / "secret" / "cv_credentials", 0o600)
    classifier = _classifier(root, [{"path": "plugins", "handler": "directory", "recursive": True}])
    publication = FakePublication()
    (handler,) = _handlers(classifier, client, publication)
    assert handler.mirror().succeeded
    return classifier, handler


def _wipe(root):
    for child in (root / "plugins" / "secret").iterdir():
        child.unlink()
    (root / "plugins" / "secret").rmdir()


class TestPublish:
    def test_file_and_directory_mode_and_owner_are_recorded(self, fake_redis, tmp_path):
        _publish_tree(fake_redis, tmp_path)
        meta = _meta(fake_redis, "plugins/secret/cv_credentials")
        assert meta["mode"] == 0o600
        assert (meta["uid"], meta["gid"]) == (os.getuid(), os.getgid())
        plugins = os.stat(tmp_path / "plugins")
        assert meta["dirs"] == {
            ".": {"mode": stat.S_IMODE(plugins.st_mode), "uid": os.getuid(), "gid": os.getgid()},
            "secret": {"mode": 0o700, "uid": os.getuid(), "gid": os.getgid()},
        }

    def test_a_chmod_alone_is_published(self, fake_redis, tmp_path):
        classifier, handler = _publish_tree(fake_redis, tmp_path)
        os.chmod(tmp_path / "plugins" / "secret" / "cv_credentials", 0o640)
        assert handler.mirror().writes == 1
        assert _meta(fake_redis, "plugins/secret/cv_credentials")["mode"] == 0o640

    def test_a_chown_alone_is_published(self, fake_redis, tmp_path):
        classifier, handler = _publish_tree(fake_redis, tmp_path)
        _set_meta(fake_redis, "plugins/secret/cv_credentials", uid=os.getuid() + 1)
        assert handler.mirror().writes == 1
        assert _meta(fake_redis, "plugins/secret/cv_credentials")["uid"] == os.getuid()

    def test_a_change_of_a_directory_alone_is_published(self, fake_redis, tmp_path):
        classifier, handler = _publish_tree(fake_redis, tmp_path)
        os.chmod(tmp_path / "plugins" / "secret", 0o750)
        assert handler.mirror().writes == 1
        assert _meta(fake_redis, "plugins/secret/cv_credentials")["dirs"]["secret"]["mode"] == 0o750

    def test_an_export_without_an_owner_has_no_owner_fields(self, fake_redis, tmp_path):
        meta = wire.build_meta(b"x", "blob", UFM_VERSION, WRITTEN_BY)
        assert "uid" not in json.loads(meta.to_json())


class TestRestore:
    def test_new_private_file_and_directory_come_back_private(self, fake_redis, tmp_path):
        classifier, _ = _publish_tree(fake_redis, tmp_path)
        _wipe(tmp_path)
        old_umask = os.umask(0o000)
        try:
            assert restore.run(classifier, RedisStore(fake_redis), UFM_VERSION) == 0
        finally:
            os.umask(old_umask)
        assert (tmp_path / "plugins" / "secret" / "cv_credentials").read_bytes() == b"token"
        assert _mode(tmp_path / "plugins" / "secret" / "cv_credentials") == 0o600
        assert _mode(tmp_path / "plugins" / "secret") == 0o700

    def test_existing_file_keeps_the_mode_on_disk(self, fake_redis, tmp_path):
        classifier, _ = _publish_tree(fake_redis, tmp_path)
        os.chmod(tmp_path / "plugins" / "secret" / "cv_credentials", 0o660)
        (tmp_path / "plugins" / "secret" / "cv_credentials").write_bytes(b"old")
        assert restore.run(classifier, RedisStore(fake_redis), UFM_VERSION) == 0
        assert (tmp_path / "plugins" / "secret" / "cv_credentials").read_bytes() == b"token"
        assert _mode(tmp_path / "plugins" / "secret" / "cv_credentials") == 0o660

    def test_old_metadata_behaves_as_before(self, fake_redis, tmp_path):
        classifier, _ = _publish_tree(fake_redis, tmp_path)
        for relpath in ("plugins/secret/cv_credentials",):
            key = PREFIX + "config:" + relpath + wire.META_SUFFIX
            meta = json.loads(fake_redis.store[key])
            for field in ("mode", "uid", "gid", "dirs"):
                meta.pop(field)
            fake_redis.store[key] = json.dumps(meta).encode()
        _wipe(tmp_path)
        assert restore.run(classifier, RedisStore(fake_redis), UFM_VERSION) == 0
        assert _mode(tmp_path / "plugins" / "secret" / "cv_credentials") == 0o644
        assert _mode(tmp_path / "plugins" / "secret") == 0o755

    def test_root_applies_the_recorded_owner_to_new_files_and_directories(
        self, fake_redis, tmp_path, monkeypatch
    ):
        classifier, _ = _publish_tree(fake_redis, tmp_path)
        _set_meta(fake_redis, "plugins/secret/cv_credentials", uid=1234, gid=5678)
        _set_meta(
            fake_redis,
            "plugins/secret/cv_credentials",
            dirs={"secret": {"mode": 0o700, "uid": 4321, "gid": 8765}},
        )
        _wipe(tmp_path)
        chowned = []
        monkeypatch.setattr(restore_owner.os, "geteuid", lambda: 0)
        monkeypatch.setattr(
            restore_owner.os, "fchown", lambda fd, uid, gid: chowned.append((uid, gid))
        )
        assert restore.run(classifier, RedisStore(fake_redis), UFM_VERSION) == 0
        assert sorted(chowned) == [(1234, 5678), (4321, 8765)]

    def test_not_root_does_not_try_to_change_the_owner(self, fake_redis, tmp_path, monkeypatch):
        classifier, _ = _publish_tree(fake_redis, tmp_path)
        _set_meta(fake_redis, "plugins/secret/cv_credentials", uid=1234, gid=5678)
        _wipe(tmp_path)
        monkeypatch.setattr(restore_owner.os, "geteuid", lambda: 1000)

        def fail(*_args):
            raise AssertionError("fchown must not be called")

        monkeypatch.setattr(restore_owner.os, "fchown", fail)
        assert restore.run(classifier, RedisStore(fake_redis), UFM_VERSION) == 0

    def test_single_file_member_gets_the_recorded_mode(self, fake_redis, tmp_path):
        target = tmp_path / "token.json"
        target.write_bytes(b"t")
        os.chmod(target, 0o600)
        classifier = _classifier(tmp_path, [{"path": "token.json", "handler": "blob"}])
        (handler,) = _handlers(classifier, fake_redis, FakePublication())
        assert handler.mirror().succeeded
        target.unlink()
        old_umask = os.umask(0o000)
        try:
            assert restore.run(classifier, RedisStore(fake_redis), UFM_VERSION) == 0
        finally:
            os.umask(old_umask)
        assert _mode(target) == 0o600


class TestPrivateBeforeTheRename:
    def test_a_private_file_is_never_readable_under_its_name(
        self, fake_redis, tmp_path, monkeypatch
    ):
        """An interrupted restore must not leave the body with the default mode."""
        target = tmp_path / "token.json"
        target.write_bytes(b"t")
        os.chmod(target, 0o600)
        classifier = _classifier(tmp_path, [{"path": "token.json", "handler": "blob"}])
        (handler,) = _handlers(classifier, fake_redis, FakePublication())
        assert handler.mirror().succeeded
        target.unlink()
        modes = []
        real_replace = os.replace

        def replace(src, dst, *args, **kwargs):
            modes.append(_mode(src))
            return real_replace(src, dst, *args, **kwargs)

        monkeypatch.setattr(os, "replace", replace)
        old_umask = os.umask(0o000)
        try:
            assert restore.run(classifier, RedisStore(fake_redis), UFM_VERSION) == 0
        finally:
            os.umask(old_umask)
        assert modes == [0o600]
        assert _mode(target) == 0o600

    def test_a_private_sqlite_database_is_restored_private(self, fake_redis, tmp_path):
        import sqlite3

        db = tmp_path / "state.db"
        with sqlite3.connect(db) as conn:
            conn.execute("CREATE TABLE t (v TEXT)")
        conn.close()
        os.chmod(db, 0o600)
        classifier = _classifier(tmp_path, [{"path": "state.db", "handler": "sqlite"}])
        (handler,) = _handlers(classifier, fake_redis, FakePublication())
        assert handler.mirror().succeeded
        db.unlink()
        old_umask = os.umask(0o000)
        try:
            assert restore.run(classifier, RedisStore(fake_redis), UFM_VERSION) == 0
        finally:
            os.umask(old_umask)
        assert _mode(db) == 0o600

    def test_a_bad_recorded_mode_of_a_sqlite_database_fails_restore(self, fake_redis, tmp_path):
        import sqlite3

        db = tmp_path / "state.db"
        with sqlite3.connect(db) as conn:
            conn.execute("CREATE TABLE t (v TEXT)")
        conn.close()
        classifier = _classifier(tmp_path, [{"path": "state.db", "handler": "sqlite"}])
        (handler,) = _handlers(classifier, fake_redis, FakePublication())
        assert handler.mirror().succeeded
        key = PREFIX + "config:state.db" + wire.META_SUFFIX
        meta = json.loads(fake_redis.store[key])
        meta["mode"] = 0o4755
        fake_redis.store[key] = json.dumps(meta).encode()
        db.unlink()
        assert restore.run(classifier, RedisStore(fake_redis), UFM_VERSION) == 1
        assert not db.exists()


class TestPluginRestore:
    @pytest.mark.parametrize("handler", ["blob", "atomic_blob", "sqlite", "directory"])
    @pytest.mark.parametrize("special", [0o4000, 0o2000, 0o1000])
    def test_nested_publish_restore(
        self, fake_redis, tmp_path, handler, special, caplog, monkeypatch
    ):
        import sqlite3

        source = tmp_path / "source"
        target = tmp_path / "target"
        target.mkdir()
        target.chmod(0o770)
        path = "a/b/member"
        rel = path + "/item" if handler == "directory" else path
        original = source / rel
        original.parent.mkdir(parents=True)
        if handler == "sqlite":
            db = sqlite3.connect(original)
            db.execute("CREATE TABLE t (v TEXT)")
            db.close()
        else:
            original.write_bytes(b"saved")
        original.chmod(special | 0o640)
        members = [{"path": path, "handler": handler}]
        (writer,) = _handlers(_classifier(source, members), fake_redis, FakePublication())
        before = _mode(original)
        if before != special | 0o640:
            # Some filesystems silently clear setuid/setgid on chmod. Inject
            # the missing bits at the common publication boundary there.
            from types import SimpleNamespace

            ship = writer._ship

            def with_bits(key, body, fs_path, child=None, status=None):
                info = status or os.stat(fs_path)
                recorded = SimpleNamespace(
                    st_mode=info.st_mode | special, st_uid=info.st_uid, st_gid=info.st_gid
                )
                return ship(key, body, fs_path, child=child, status=recorded)

            monkeypatch.setattr(writer, "_ship", with_bits)
        assert writer.mirror().succeeded
        assert _mode(original) == before
        assert "special permission bits" in caplog.text
        assert _meta(fake_redis, rel)["mode"] == 0o640
        assert restore.run(_classifier(target, members), RedisStore(fake_redis), UFM_VERSION) == 0
        assert _mode(target / rel) == 0o640
        assert _mode(target / "a") == _mode(target / "a/b") == 0o770
        if handler == "sqlite":
            db = sqlite3.connect(target / rel)
            db.execute("INSERT INTO t VALUES ('restored')")
            db.commit()
            db.close()
        else:
            assert (target / rel).read_bytes() == b"saved"

    def test_root_owner_checked_only_when_assigned(self, fake_redis, tmp_path, monkeypatch):
        classifier, _ = _publish_tree(fake_redis, tmp_path)
        path = "plugins/secret/cv_credentials"
        dirs = _meta(fake_redis, path)["dirs"]
        dirs["."] = {"mode": 0o700, "uid": 12345, "gid": 12345}
        _set_meta(fake_redis, path, dirs=dirs)
        monkeypatch.setenv(restore_owner.RESTORE_OWNERS_ENV, f"{os.getuid()}:{os.getgid()}")
        root = tmp_path / "plugins"
        root.chmod(0o750)
        _wipe(tmp_path)
        assert restore.run(classifier, RedisStore(fake_redis), UFM_VERSION) == 0
        assert _mode(root) == 0o750
        assert root.stat().st_uid == os.getuid()
        _wipe(tmp_path)
        root.rmdir()
        assert restore.run(classifier, RedisStore(fake_redis), UFM_VERSION) == 1
        assert not root.exists()

    def test_empty_plugin_directory_inherits_the_volume_permissions(
        self, any_store, tmp_path, monkeypatch
    ):
        from state_mirror.watcher import prepare_watch_dirs

        data = tmp_path / "data"
        data.mkdir()
        data.chmod(0o770)
        reports = data / "reports"
        classifier = _classifier(data, [{"path": "reports", "handler": "directory"}])
        old_umask = os.umask(0o077)
        try:
            assert restore.run(classifier, any_store, UFM_VERSION) == 0
            owners = []
            monkeypatch.setattr(os, "geteuid", lambda: 0)
            monkeypatch.setattr(os, "fchown", lambda fd, uid, gid: owners.append((uid, gid)))
            prepare_watch_dirs(classifier.entries)
        finally:
            os.umask(old_umask)
        assert _mode(reports) == 0o770
        assert owners == [(data.stat().st_uid, data.stat().st_gid)]

    def test_plugin_wal_restore_can_be_snapshotted_on_a_read_only_mount(self, fake_redis, tmp_path):
        import sqlite3
        from contextlib import closing

        data = tmp_path / "data"
        data.mkdir()
        db = data / "state.db"
        classifier = _classifier(data, [{"path": "state.db", "handler": "sqlite"}])
        (handler,) = _handlers(classifier, fake_redis, FakePublication())
        with closing(sqlite3.connect(db)) as writer:
            assert writer.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
            writer.execute("CREATE TABLE t (v TEXT)")
            writer.execute("INSERT INTO t VALUES ('committed in WAL')")
            writer.commit()
            assert (data / "state.db-wal").stat().st_size > 0
            assert handler.mirror().succeeded
            assert writer.execute("PRAGMA journal_mode").fetchone() == ("wal",)

        # Restore into a fresh volume. The writer's -wal and -shm files
        # belong to the old volume and may survive its last connection.
        data = tmp_path / "restored"
        data.mkdir()
        db = data / "state.db"
        classifier = _classifier(data, [{"path": "state.db", "handler": "sqlite"}])
        (handler,) = _handlers(classifier, fake_redis, FakePublication())
        assert restore.run(classifier, RedisStore(fake_redis), UFM_VERSION) == 0
        assert list(data.iterdir()) == [db]
        data.chmod(0o555)
        db.chmod(0o444)
        try:
            assert handler.mirror().writes == 1
            assert list(data.iterdir()) == [db]
        finally:
            data.chmod(0o755)
            db.chmod(0o600)
        key = handler.entry.redis_key
        copy = tmp_path / "result.db"
        copy.write_bytes(fake_redis.get(key))
        with closing(sqlite3.connect(copy)) as restored:
            assert restored.execute("PRAGMA journal_mode").fetchone() == ("delete",)
            assert restored.execute("SELECT v FROM t").fetchall() == [("committed in WAL",)]

        # The plugin re-enables WAL and closes its last connection between
        # polls. SQLite can remove both side files after checkpointing.
        with closing(sqlite3.connect(db)) as writer:
            assert writer.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
            writer.execute("INSERT INTO t VALUES ('later commit')")
            writer.commit()
        data.chmod(0o555)
        db.chmod(0o444)
        try:
            assert handler.mirror().writes == 1
        finally:
            data.chmod(0o755)
            db.chmod(0o600)

        # Check the backup through restore, without consulting the source.
        next_volume = tmp_path / "next"
        next_volume.mkdir()
        classifier = _classifier(next_volume, [{"path": "state.db", "handler": "sqlite"}])
        assert restore.run(classifier, RedisStore(fake_redis), UFM_VERSION) == 0
        with closing(sqlite3.connect(next_volume / "state.db")) as restored:
            assert restored.execute("SELECT v FROM t ORDER BY rowid").fetchall() == [
                ("committed in WAL",),
                ("later commit",),
            ]


class TestDirectoriesOfTheMember:
    def test_the_member_directory_comes_back_private(self, fake_redis, tmp_path):
        """``plugins`` is 0700 and its files 0644: an empty volume gets it back 0700."""
        (tmp_path / "plugins").mkdir()
        (tmp_path / "plugins" / "open").write_bytes(b"x")
        os.chmod(tmp_path / "plugins" / "open", 0o644)
        os.chmod(tmp_path / "plugins", 0o700)
        classifier = _classifier(tmp_path, [{"path": "plugins", "handler": "directory"}])
        (handler,) = _handlers(classifier, fake_redis, FakePublication())
        assert handler.mirror().succeeded
        os.unlink(tmp_path / "plugins" / "open")
        os.rmdir(tmp_path / "plugins")

        old_umask = os.umask(0o000)
        try:
            assert restore.run(classifier, RedisStore(fake_redis), UFM_VERSION) == 0
        finally:
            os.umask(old_umask)
        assert _mode(tmp_path / "plugins") == 0o700
        assert (tmp_path / "plugins" / "open").read_bytes() == b"x"

    def test_a_read_only_directory_is_filled_then_made_read_only(self, fake_redis, tmp_path):
        (tmp_path / "plugins" / "ro").mkdir(parents=True)
        (tmp_path / "plugins" / "ro" / "a").write_bytes(b"a")
        (tmp_path / "plugins" / "ro" / "b").write_bytes(b"b")
        os.chmod(tmp_path / "plugins" / "ro", 0o500)
        classifier = _classifier(
            tmp_path, [{"path": "plugins", "handler": "directory", "recursive": True}]
        )
        (handler,) = _handlers(classifier, fake_redis, FakePublication())
        assert handler.mirror().succeeded
        os.chmod(tmp_path / "plugins" / "ro", 0o700)
        shutil.rmtree(tmp_path / "plugins")

        assert restore.run(classifier, RedisStore(fake_redis), UFM_VERSION) == 0
        assert _mode(tmp_path / "plugins" / "ro") == 0o500
        assert (tmp_path / "plugins" / "ro" / "a").read_bytes() == b"a"
        assert (tmp_path / "plugins" / "ro" / "b").read_bytes() == b"b"
        os.chmod(tmp_path / "plugins" / "ro", 0o700)

    def test_a_directory_that_cannot_be_read_keeps_what_is_stored(
        self, fake_redis, tmp_path, monkeypatch
    ):
        classifier, handler = _publish_tree(fake_redis, tmp_path)
        before = _meta(fake_redis, "plugins/secret/cv_credentials")
        os.chmod(tmp_path / "plugins" / "secret" / "cv_credentials", 0o640)
        real_lstat = os.lstat

        def lstat(path, *args, **kwargs):
            if os.fspath(path).endswith(os.sep + "secret"):
                raise PermissionError(13, "denied", os.fspath(path))
            return real_lstat(path, *args, **kwargs)

        monkeypatch.setattr(os, "lstat", lstat)
        result = handler.mirror()

        assert not result.succeeded
        assert _meta(fake_redis, "plugins/secret/cv_credentials") == before


class TestFsGroupDirectories:
    """kubelet makes every directory of a volume with fsGroup setgid (0o2775)."""

    def test_the_setgid_bit_of_a_directory_is_not_recorded(self, fake_redis, tmp_path):
        (tmp_path / "plugins" / "sub").mkdir(parents=True)
        os.chmod(tmp_path / "plugins" / "sub", 0o2775)
        if not os.stat(tmp_path / "plugins" / "sub").st_mode & stat.S_ISGID:
            pytest.skip("this file system does not keep the setgid bit of a directory")
        (tmp_path / "plugins" / "sub" / "file").write_bytes(b"x")
        classifier = _classifier(
            tmp_path, [{"path": "plugins", "handler": "directory", "recursive": True}]
        )
        (handler,) = _handlers(classifier, fake_redis, FakePublication())
        assert handler.mirror().succeeded
        assert _meta(fake_redis, "plugins/sub/file")["dirs"]["sub"]["mode"] == 0o775

    @pytest.mark.parametrize("exists", [True, False])
    def test_a_recorded_setgid_directory_is_restored_without_the_bit(
        self, fake_redis, tmp_path, exists
    ):
        """An export published before the bit was masked records it."""
        classifier, _ = _publish_tree(fake_redis, tmp_path)
        _set_meta(
            fake_redis,
            "plugins/secret/cv_credentials",
            dirs={"secret": {"mode": 0o2775, "uid": os.getuid(), "gid": os.getgid()}},
        )
        if exists:
            os.unlink(tmp_path / "plugins" / "secret" / "cv_credentials")
        else:
            _wipe(tmp_path)

        assert restore.run(classifier, RedisStore(fake_redis), UFM_VERSION) == 0
        assert (tmp_path / "plugins" / "secret" / "cv_credentials").read_bytes() == b"token"
        if not exists:
            assert _mode(tmp_path / "plugins" / "secret") == 0o775

    def test_a_setuid_directory_is_still_refused(self, fake_redis, tmp_path):
        classifier, _ = _publish_tree(fake_redis, tmp_path)
        _set_meta(
            fake_redis,
            "plugins/secret/cv_credentials",
            dirs={"secret": {"mode": 0o6775, "uid": 0, "gid": 0}},
        )
        _wipe(tmp_path)
        assert restore.run(classifier, RedisStore(fake_redis), UFM_VERSION) == 1


class TestFileRemovedDuringScan:
    def test_mode_and_owner_come_from_the_descriptor_that_was_read(self, fake_redis, tmp_path):
        """The application removes a file after the handler read it."""
        (tmp_path / "plugins").mkdir()
        (tmp_path / "plugins" / "gone").write_bytes(b"body")
        os.chmod(tmp_path / "plugins" / "gone", 0o640)
        (tmp_path / "plugins" / "kept").write_bytes(b"kept")
        classifier = _classifier(tmp_path, [{"path": "plugins", "handler": "directory"}])
        publication = FakePublication()
        (handler,) = _handlers(classifier, fake_redis, publication)
        real_read = handler._read_file_nofollow

        def read_then_remove(relpath):
            result = real_read(relpath)
            if relpath == "gone":
                os.unlink(tmp_path / "plugins" / "gone")
            return result

        handler._read_file_nofollow = read_then_remove
        result = handler.mirror()

        assert result.succeeded
        published = {file.path: file for file in publication.files}
        assert published["plugins/gone"].mode == 0o640
        assert published["plugins/gone"].uid == os.getuid()
        assert "plugins/kept" in published


class TestRefusedValues:
    @pytest.mark.parametrize(
        ("field", "value", "text"),
        [
            ("mode", 0o4755, "setuid"),
            ("mode", 0o2755, "setuid"),
            ("mode", 0o1777, "setuid"),
            ("mode", 0o10000, "out of range"),
            ("mode", -1, "out of range"),
            ("uid", -1, "out of range"),
            ("uid", 2**32 - 1, "out of range"),
            ("gid", 2**40, "out of range"),
        ],
    )
    def test_a_bad_value_fails_restore_and_names_the_file(
        self, fake_redis, tmp_path, caplog, field, value, text
    ):
        classifier, _ = _publish_tree(fake_redis, tmp_path)
        _set_meta(fake_redis, "plugins/secret/cv_credentials", **{field: value})
        _wipe(tmp_path)
        assert restore.run(classifier, RedisStore(fake_redis), UFM_VERSION) == 1
        assert not (tmp_path / "plugins" / "secret" / "cv_credentials").exists()
        assert "cv_credentials" in caplog.text
        assert text in caplog.text

    def test_a_bad_directory_value_leaves_no_directory_behind(self, fake_redis, tmp_path):
        classifier, _ = _publish_tree(fake_redis, tmp_path)
        _set_meta(
            fake_redis,
            "plugins/secret/cv_credentials",
            dirs={"secret": {"mode": 0o4755, "uid": 0, "gid": 0}},
        )
        _wipe(tmp_path)
        assert restore.run(classifier, RedisStore(fake_redis), UFM_VERSION) == 1
        assert not (tmp_path / "plugins" / "secret").exists()

    def test_only_one_of_uid_and_gid_is_refused(self, fake_redis, tmp_path):
        classifier, _ = _publish_tree(fake_redis, tmp_path)
        _set_meta(fake_redis, "plugins/secret/cv_credentials", gid=None)
        key = PREFIX + "config:plugins/secret/cv_credentials" + wire.META_SUFFIX
        meta = json.loads(fake_redis.store[key])
        meta.pop("gid")
        fake_redis.store[key] = json.dumps(meta).encode()
        _wipe(tmp_path)
        assert restore.run(classifier, RedisStore(fake_redis), UFM_VERSION) == 1

    def test_a_bad_value_fails_restore_even_for_a_file_that_exists(self, fake_redis, tmp_path):
        # The value is checked whether or not it would be applied, so tampering is not silent.
        classifier, _ = _publish_tree(fake_redis, tmp_path)
        _set_meta(fake_redis, "plugins/secret/cv_credentials", mode=0o4755)
        assert restore.run(classifier, RedisStore(fake_redis), UFM_VERSION) == 1


class TestAllowedOwners:
    def test_owner_outside_the_list_is_refused(self, fake_redis, tmp_path, monkeypatch):
        classifier, _ = _publish_tree(fake_redis, tmp_path)
        _wipe(tmp_path)
        monkeypatch.setenv(restore_owner.RESTORE_OWNERS_ENV, "1:1,2:2")
        assert restore.run(classifier, RedisStore(fake_redis), UFM_VERSION) == 1
        assert not (tmp_path / "plugins" / "secret" / "cv_credentials").exists()

    def test_owner_in_the_list_is_restored(self, fake_redis, tmp_path, monkeypatch):
        classifier, _ = _publish_tree(fake_redis, tmp_path)
        _wipe(tmp_path)
        monkeypatch.setenv(restore_owner.RESTORE_OWNERS_ENV, f"1:1, {os.getuid()}:{os.getgid()}")
        assert restore.run(classifier, RedisStore(fake_redis), UFM_VERSION) == 0
        assert (tmp_path / "plugins" / "secret" / "cv_credentials").exists()

    def test_no_list_allows_any_valid_owner(self, monkeypatch):
        monkeypatch.delenv(restore_owner.RESTORE_OWNERS_ENV, raising=False)
        assert restore_owner.allowed_owners() is None

    @pytest.mark.parametrize(
        "value",
        [
            "1",
            "a:b",
            "1:",
            ":1",
            "1:2:3x",
            "\u00b2:1",  # superscript two: isdigit() is true, int() raises
            "\u00b3:1",
            "1:\u00b2",
            "-1:1",
            ",",
            "1000:1000,",
            "1000: 1000",
            "1:1,,2:2",
        ],
    )
    def test_a_bad_list_fails_closed(self, monkeypatch, value):
        monkeypatch.setenv(restore_owner.RESTORE_OWNERS_ENV, value)
        with pytest.raises(
            RestoreRefused, match=f"{restore_owner.RESTORE_OWNERS_ENV}.*invalid item"
        ):
            restore_owner.allowed_owners()

    @pytest.mark.parametrize(
        "value", ["4294967295:1", "1:4294967295", "99999999999999999999:1", "1:" + "9" * 5000]
    )
    def test_an_id_above_the_largest_valid_one_is_refused(self, monkeypatch, value):
        monkeypatch.setenv(restore_owner.RESTORE_OWNERS_ENV, value)
        with pytest.raises(RestoreRefused, match="out-of-range item"):
            restore_owner.allowed_owners()

    def test_boundary_and_leading_zero_ids_are_accepted(self, monkeypatch):
        monkeypatch.setenv(
            restore_owner.RESTORE_OWNERS_ENV,
            "0:4294967294, 0001:1,0008:1,000000000000000000000000000001:1",
        )
        assert restore_owner.allowed_owners() == frozenset({(0, 4294967294), (1, 1), (8, 1)})
