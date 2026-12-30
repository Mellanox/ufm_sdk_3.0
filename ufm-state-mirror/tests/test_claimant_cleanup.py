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

"""Release cleanup preserves other releases, disabled owners and saved bodies."""

import pytest

from state_mirror import index as index_mod
from state_mirror import keys, wire
from state_mirror.index import Claims, ExportRecord, Index, SharedPath, Subscription, read_index


def seed(store):
    index = Index("fabric")
    for owner, claimant in [
        ("plugin:removed", "ns/release/removed"),
        ("plugin:disabled", "ns/release/disabled"),
        ("plugin:foreign", "ns/release-other/foreign"),
        ("plugin:other-ns", "other/release/other"),
        ("ufm", "ns/release/ufm"),
    ]:
        record = ExportRecord(
            owner=owner,
            export="conf",
            claimant=claimant,
            shared_paths=(SharedPath(f"/config/{owner}"),),
            manifest_key=f"saved:{owner}",
            claimed_at="2026-12-23T12:00:00Z",
        )
        sub = Subscription(
            subscriber=owner,
            import_name="input",
            claimant=claimant,
            owner="ufm",
            export="conf",
            required=False,
            recorded_at=record.claimed_at,
        )
        index.exports[record.name] = record
        index.subscriptions[sub.name] = sub
        store.put(record.manifest_key, b"saved", wire.build_meta(b"saved", "blob", "7.1", "test"))
    body = index.to_body()
    store.put(keys.index_key("fabric"), body, wire.build_meta(body, "index", "7.1", "test"))
    return Claims(store, "fabric", "", "", ufm_version="7.1", written_by="test")


def test_cleanup_is_scoped_and_keeps_disabled_owner_and_data(any_store):
    claims = seed(any_store)
    assert claims.release_claimants("ns/release/", ("plugin:disabled",)) == 2
    index, _ = read_index(any_store, "fabric")
    assert "plugin:removed/conf" not in index.exports
    assert set(index.exports) == {
        "plugin:disabled/conf",
        "plugin:foreign/conf",
        "plugin:other-ns/conf",
        "ufm/conf",
    }
    assert set(index.subscriptions) == {
        "plugin:disabled/input",
        "plugin:foreign/input",
        "plugin:other-ns/input",
        "ufm/input",
    }
    assert any_store.get("saved:plugin:removed")[0] == b"saved"
    assert claims.release_claimants("ns/release/", ("plugin:disabled",)) == 0
    assert claims.release_claimants("ns/release/") == 2


@pytest.mark.parametrize("prefix", ["", "ns/", "ns/release", "ns//", "/release/", "ns/release/x/"])
def test_invalid_prefix_cannot_mutate_index(any_store, prefix):
    claims = seed(any_store)
    before = any_store.get(keys.index_key("fabric"))
    with pytest.raises(ValueError, match="claimant prefix"):
        claims.release_claimants(prefix)
    assert any_store.get(keys.index_key("fabric")) == before


def test_cleanup_retries_conflicting_index_write(any_store, monkeypatch):
    claims = seed(any_store)
    original = any_store.put_if_unchanged
    calls = []

    def conflict_once(*args, **kwargs):
        calls.append(1)
        return False if len(calls) == 1 else original(*args, **kwargs)

    monkeypatch.setattr(any_store, "put_if_unchanged", conflict_once)
    assert claims.release_claimants("ns/release/") == 4
    assert len(calls) == 2


def test_cli_releases_claimants(any_store, monkeypatch, capsys):
    from state_mirror import backends

    seed(any_store)
    monkeypatch.setattr(backends, "build_store", lambda backend: any_store)
    assert (
        index_mod.main(
            [
                "--deployment-id",
                "fabric",
                "release-claimants",
                "--claimant-prefix",
                "ns/release/",
                "--keep-owner",
                "plugin:disabled",
            ]
        )
        == 0
    )
    assert "released 2 record(s) under ns/release/" in capsys.readouterr().out


def test_changed_workload_does_not_keep_previous_claimant(any_store):
    claims = seed(any_store)
    kept = ("ns/release/disabled", "ns/release/replacement")
    assert claims.release_claimants("ns/release/", keep_claimants=kept) == 2
    index, _ = read_index(any_store, "fabric")
    assert "plugin:disabled/conf" in index.exports
    assert "plugin:removed/conf" not in index.exports
