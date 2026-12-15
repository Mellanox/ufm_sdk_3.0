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

"""Owner, deployment, export, path, mode, epoch and revision in stored metadata."""

import json
import os

import pytest

from state_mirror import restore, wire
from state_mirror.classifier import Classifier, Entry
from state_mirror.handlers import make_handler
from state_mirror.store import RedisStore

UFM_VERSION = "7.0.1"
WRITTEN_BY = "state-mirror:test"
UFM = wire.Identity("fabric-a", "ufm")
PREFIX = "ufm:fabric-a:owner:ufm:"


class FakePublication:
    """Stands in for the publisher: fixed epoch and revision, records reports."""

    def __init__(self, identity=UFM, epoch=7, revision=3):
        self.identity = identity
        self._stamp = (epoch, revision)
        self.files = []

    def stamp(self, export):
        return self._stamp

    def published(self, file):
        self.files.append(file)


def _classifier(root, members, deployment_id="fabric-a", owner=None):
    return Classifier.from_dict(
        {
            "schemaVersion": 2,
            "deploymentId": deployment_id,
            "owner": owner or {"type": "ufm"},
            "exports": [
                {
                    "name": "conf",
                    "root": str(root),
                    "sharedRoot": "/opt/ufm/files/conf",
                    "members": members,
                }
            ],
        }
    )


def _handlers(classifier, client, publication):
    store = RedisStore(client)
    return [
        make_handler(e, store, UFM_VERSION, WRITTEN_BY, publication=publication)
        for e in classifier.entries
    ]


def _meta(client, key):
    return json.loads(client.store[key + wire.META_SUFFIX])


class TestMetaFields:
    def test_roundtrip_of_the_owner_fields(self):
        meta = wire.build_meta(
            b"x",
            "blob",
            UFM_VERSION,
            WRITTEN_BY,
            identity=UFM,
            export="conf",
            path="a/b.conf",
            mode=0o640,
            epoch=4,
            revision=9,
        )
        again = wire.Meta.from_json(meta.to_json())
        assert again.schema_version == 2
        assert again.format_version == wire.FORMAT_VERSION == 1
        assert again.identity == UFM
        assert (again.export, again.path, again.mode) == ("conf", "a/b.conf", 0o640)
        assert (again.epoch, again.revision) == (4, 9)

    def test_object_without_an_owner_has_todays_metadata(self):
        payload = json.loads(wire.build_meta(b"x", "blob", UFM_VERSION, WRITTEN_BY).to_json())
        assert sorted(payload) == [
            "content_hash",
            "format_version",
            "handler",
            "schema_version",
            "size_bytes",
            "ufm_version",
            "written_at",
            "written_by",
        ]
        assert payload["schema_version"] == 1

    def test_metadata_of_the_current_release_parses(self):
        raw = (
            b'{"format_version":1,"ufm_version":"7.0.0","schema_version":1,"handler":"blob",'
            b'"content_hash":"sha256:00","size_bytes":1,"written_at":"2026-01-01T00:00:00Z",'
            b'"written_by":"state-mirror:1.0.1"}'
        )
        meta = wire.Meta.from_json(raw)
        assert meta.identity is None
        assert meta.epoch is None

    @pytest.mark.parametrize("field", ["owner", "deployment_id", "epoch", "revision", "mode"])
    def test_malformed_owner_field_is_rejected(self, field):
        payload = json.loads(
            wire.build_meta(
                b"x", "blob", UFM_VERSION, WRITTEN_BY, identity=UFM, mode=1, epoch=1, revision=1
            ).to_json()
        )
        payload[field] = ["not", "valid"]
        with pytest.raises(wire.WireError, match="malformed field"):
            wire.Meta.from_json(json.dumps(payload).encode())


class TestVerifyIdentity:
    def _meta(self, identity):
        return wire.build_meta(b"x", "blob", UFM_VERSION, WRITTEN_BY, identity=identity)

    def test_matching_object_is_accepted(self):
        wire.verify_identity(self._meta(UFM), "k", UFM)

    def test_other_deployment_is_rejected(self):
        with pytest.raises(wire.WireError, match="belongs to deployment 'fabric-b'"):
            wire.verify_identity(self._meta(wire.Identity("fabric-b", "ufm")), "k", UFM)

    def test_other_owner_is_rejected(self):
        with pytest.raises(wire.WireError, match="belongs to owner 'plugin:ndt'"):
            wire.verify_identity(self._meta(wire.Identity("fabric-a", "plugin:ndt")), "k", UFM)

    def test_object_without_owner_is_rejected_unless_allowed(self):
        with pytest.raises(wire.WireError, match="no owner or deployment"):
            wire.verify_identity(self._meta(None), "k", UFM)
        wire.verify_identity(self._meta(None), "k", UFM, allow_unowned=True)


class TestWrittenObjects:
    def test_file_member_carries_the_fields(self, fake_redis, tmp_path):
        target = tmp_path / "a.conf"
        target.write_bytes(b"one")
        os.chmod(target, 0o640)
        publication = FakePublication()
        (handler,) = _handlers(
            _classifier(tmp_path, [{"path": "a.conf", "handler": "blob"}]), fake_redis, publication
        )
        assert handler.mirror().writes == 1

        meta = _meta(fake_redis, PREFIX + "conf:a.conf")
        assert meta["schema_version"] == 2
        assert meta["format_version"] == 1
        assert meta["deployment_id"] == "fabric-a"
        assert meta["owner"] == "ufm"
        assert meta["export"] == "conf"
        assert meta["path"] == "a.conf"
        assert meta["mode"] == 0o640
        assert meta["epoch"] == 7
        assert meta["revision"] == 3

    def test_directory_child_carries_its_path_below_the_export_root(self, fake_redis, tmp_path):
        (tmp_path / "plugins" / "sub").mkdir(parents=True)
        (tmp_path / "plugins" / "sub" / "x.cfg").write_bytes(b"x")
        publication = FakePublication(wire.Identity("fabric-a", "plugin:ndt"))
        classifier = _classifier(
            tmp_path,
            [{"path": "plugins", "handler": "directory", "recursive": True}],
            owner={"type": "plugin", "name": "ndt"},
        )
        (handler,) = _handlers(classifier, fake_redis, publication)
        assert handler.mirror().writes == 1

        key = "ufm:fabric-a:owner:plugin:ndt:conf:plugins/sub/x.cfg"
        meta = _meta(fake_redis, key)
        assert meta["owner"] == "plugin:ndt"
        assert meta["path"] == "plugins/sub/x.cfg"
        (reported,) = publication.files
        assert (reported.export, reported.path, reported.key) == ("conf", "plugins/sub/x.cfg", key)
        assert reported.content_hash == wire.content_hash(b"x")
        assert reported.size == 1

    def test_unchanged_file_is_reported_but_not_written(self, fake_redis, tmp_path):
        (tmp_path / "a.conf").write_bytes(b"one")
        publication = FakePublication()
        (handler,) = _handlers(
            _classifier(tmp_path, [{"path": "a.conf", "handler": "blob"}]), fake_redis, publication
        )
        handler.mirror()
        before = dict(fake_redis.store)
        result = handler.mirror()
        assert (result.writes, result.reads) == (0, 1)
        assert fake_redis.store == before
        assert len(publication.files) == 2

    def test_mode_change_alone_rewrites_the_metadata(self, fake_redis, tmp_path):
        (tmp_path / "a.conf").write_bytes(b"alpha")
        os.chmod(tmp_path / "a.conf", 0o644)
        classifier = _classifier(tmp_path, [{"path": "a.conf", "handler": "blob"}])
        publication = FakePublication()
        (handler,) = _handlers(classifier, fake_redis, publication)
        handler.mirror()

        os.chmod(tmp_path / "a.conf", 0o600)
        assert handler.mirror().writes == 1

        assert publication.files[-1].mode == 0o600
        assert _meta(fake_redis, PREFIX + "conf:a.conf")["mode"] == 0o600

    def test_symlinked_member_is_published_with_the_mode_of_its_target(
        self, fake_redis, tmp_path
    ):
        (tmp_path / "real.conf").write_bytes(b"alpha")
        os.chmod(tmp_path / "real.conf", 0o600)
        (tmp_path / "a.conf").symlink_to(tmp_path / "real.conf")
        classifier = _classifier(tmp_path, [{"path": "a.conf", "handler": "blob"}])
        publication = FakePublication()
        (handler,) = _handlers(classifier, fake_redis, publication)
        handler.mirror()
        assert publication.files[-1].mode == 0o600
        assert _meta(fake_redis, PREFIX + "conf:a.conf")["mode"] == 0o600

        os.chmod(tmp_path / "real.conf", 0o640)
        assert handler.mirror().writes == 1
        assert publication.files[-1].mode == 0o640
        assert _meta(fake_redis, PREFIX + "conf:a.conf")["mode"] == 0o640

    def test_member_renamed_under_the_same_key_rewrites_the_metadata(self, fake_redis, tmp_path):
        (tmp_path / "a.conf").write_bytes(b"alpha")
        key = PREFIX + "conf:kept"
        old = _classifier(tmp_path, [{"path": "a.conf", "handler": "blob", "key": "kept"}])
        _handlers(old, fake_redis, FakePublication())[0].mirror()
        assert _meta(fake_redis, key)["path"] == "a.conf"

        os.rename(tmp_path / "a.conf", tmp_path / "b.conf")
        new = _classifier(tmp_path, [{"path": "b.conf", "handler": "blob", "key": "kept"}])
        assert _handlers(new, fake_redis, FakePublication())[0].mirror().writes == 1

        assert _meta(fake_redis, key)["path"] == "b.conf"

    def test_entries_classifier_writes_no_owner_fields(self, fake_redis, tmp_path):
        target = tmp_path / "a.json"
        target.write_bytes(b"{}")
        entry = Entry.from_dict({"path": str(target), "handler": "blob", "redis_key": "ufm:a"})
        make_handler(entry, RedisStore(fake_redis), UFM_VERSION, WRITTEN_BY).mirror()
        meta = _meta(fake_redis, "ufm:a")
        assert meta["schema_version"] == 1
        assert "owner" not in meta
        assert "deployment_id" not in meta


class TestRestore:
    def _publish(self, client, root, deployment_id="fabric-a"):
        (root / "a.conf").write_bytes(b"one")
        (root / "d").mkdir()
        (root / "d" / "child").write_bytes(b"two")
        classifier = _classifier(
            root,
            [{"path": "a.conf", "handler": "blob"}, {"path": "d", "handler": "directory"}],
            deployment_id=deployment_id,
        )
        publication = FakePublication(wire.Identity(deployment_id, "ufm"))
        for handler in _handlers(classifier, client, publication):
            assert handler.mirror().succeeded
        return classifier

    def test_restore_of_the_owners_own_objects(self, fake_redis, tmp_path):
        classifier = self._publish(fake_redis, tmp_path)
        (tmp_path / "a.conf").unlink()
        (tmp_path / "d" / "child").unlink()
        assert restore.run(classifier, RedisStore(fake_redis), UFM_VERSION) == 0
        assert (tmp_path / "a.conf").read_bytes() == b"one"
        assert (tmp_path / "d" / "child").read_bytes() == b"two"

    @pytest.mark.parametrize("key", ["conf:a.conf", "conf:d/child"])
    @pytest.mark.parametrize(
        ("field", "value"), [("owner", "plugin:ndt"), ("deployment_id", "fabric-b")]
    )
    def test_restore_rejects_an_object_of_another_owner_or_deployment(
        self, fake_redis, tmp_path, key, field, value
    ):
        classifier = self._publish(fake_redis, tmp_path)
        meta_key = PREFIX + key + wire.META_SUFFIX
        meta = json.loads(fake_redis.store[meta_key])
        meta[field] = value
        fake_redis.store[meta_key] = json.dumps(meta).encode()
        (tmp_path / "a.conf").unlink()
        (tmp_path / "d" / "child").unlink()

        assert restore.run(classifier, RedisStore(fake_redis), UFM_VERSION) == 1
        restored = tmp_path / ("a.conf" if key.endswith("a.conf") else "d/child")
        assert not restored.exists()

    def test_object_of_the_current_release_still_restores(self, fake_redis, tmp_path):
        # Written without the owner fields, restored by an entries classifier.
        target = tmp_path / "a.json"
        entry = Entry.from_dict({"path": str(target), "handler": "blob", "redis_key": "ufm:a"})
        body = b"old"
        wire.write_pair(
            fake_redis, "ufm:a", body, wire.build_meta(body, "blob", "7.0.0", "state-mirror:1.0.1")
        )
        assert make_handler(entry, RedisStore(fake_redis), UFM_VERSION, WRITTEN_BY).restore()
        assert target.read_bytes() == b"old"

    def test_restore_of_an_export_member_does_not_publish(self, fake_redis, tmp_path):
        # First install: the init container seeds the baseline locally; only the
        # runtime sidecar, which holds the publisher epoch, writes to the backend.
        classifier = _classifier(
            tmp_path, [{"path": "a.conf", "handler": "blob", "baseline": "empty"}]
        )
        assert restore.run(classifier, RedisStore(fake_redis), UFM_VERSION) == 0
        assert (tmp_path / "a.conf").read_bytes() == b""
        assert fake_redis.store == {}
