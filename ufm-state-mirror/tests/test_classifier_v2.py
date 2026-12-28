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

"""Unit tests for the schema version 2 classifier: owner, exports and imports.

``TestValidationErrors`` has one test (or more) per rejected case of the
state-sharing design, section 0.5, numbered as in its table.
"""

import copy
import os

import pytest

from state_mirror.classifier import (
    VIEW_ROOTS_ENV,
    Baseline,
    Classifier,
    ClassifierError,
    Handler,
    Owner,
)

COMPONENT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EXAMPLES = os.path.join(COMPONENT_ROOT, "examples")

UFM_PREFIX = "ufm:fabric-a:owner:ufm:"
PLUGIN_PREFIX = "ufm:fabric-a:owner:plugin:port-warden:"
# A view root is a volume of the sidecar; an import has its own directory below it.
VIEW_ROOT = "/views"
VIEW = "/views/opensm"


def _ufm_doc(**over):
    doc = {
        "schemaVersion": 2,
        "deploymentId": "fabric-a",
        "owner": "ufm",
        "exports": [
            {
                "name": "opensm",
                "root": "/opt/ufm/files/conf/opensm",
                "members": [
                    {"path": "opensm.conf", "handler": "blob"},
                    {"path": "guid2lid", "handler": "atomic_blob"},
                ],
            }
        ],
    }
    doc.update(copy.deepcopy(over))
    return doc


def _import(**over):
    item = {
        "name": "opensm-config",
        "from": "ufm/opensm",
        "destination": VIEW,
    }
    item.update(copy.deepcopy(over))
    return item


def _plugin_doc(**over):
    doc = {
        "schemaVersion": 2,
        "deploymentId": "fabric-a",
        "owner": "plugin:port-warden",
        "exports": [
            {
                "name": "config",
                "root": "/config",
                "members": [{"path": ".", "handler": "directory", "recursive": True}],
            }
        ],
        "imports": [_import()],
    }
    doc.update(copy.deepcopy(over))
    return doc


@pytest.fixture(autouse=True)
def _view_roots(monkeypatch):
    """The view root the chart would set for the plugin of ``_plugin_doc``."""
    monkeypatch.setenv(VIEW_ROOTS_ENV, VIEW_ROOT)


def _rejects(doc, match, view_roots=None):
    with pytest.raises(ClassifierError, match=match):
        Classifier.from_dict(doc, view_roots=view_roots)


class TestLoad:
    def test_exports_and_imports_load(self):
        c = Classifier.from_dict(_plugin_doc())
        assert c.schema_version == 2
        assert c.deployment_id == "fabric-a"
        assert c.owner == Owner("plugin", "port-warden")
        assert c.owner.label == "plugin:port-warden"
        assert c.owner_prefix == PLUGIN_PREFIX
        assert [e.name for e in c.exports] == ["config"]
        assert [i.name for i in c.imports] == ["opensm-config"]

    def test_imports_only_loads_with_no_entries(self):
        doc = _plugin_doc()
        del doc["exports"]
        c = Classifier.from_dict(doc)
        assert c.entries == []
        assert len(c) == 0
        assert len(c.imports) == 1

    def test_exports_only_loads(self):
        c = Classifier.from_dict(_ufm_doc())
        assert c.imports == ()
        assert c.owner_prefix == UFM_PREFIX

    def test_file_member_is_lowered_to_an_entry_with_the_owner_key(self):
        c = Classifier.from_dict(_ufm_doc())
        entry = c.entries[0]
        assert entry.path == "/opt/ufm/files/conf/opensm/opensm.conf"
        assert entry.handler is Handler.BLOB
        assert entry.redis_key == UFM_PREFIX + "opensm:opensm.conf"
        assert entry.redis_key_prefix is None
        assert entry.export == "opensm"
        assert entry.export_path == "opensm.conf"
        assert c.exports[0].key_prefix == UFM_PREFIX + "opensm:"

    def test_directory_at_export_root_uses_the_export_prefix(self):
        c = Classifier.from_dict(_plugin_doc())
        entry = c.entries[0]
        assert entry.path == "/config"
        assert entry.is_directory
        assert entry.recursive is True
        assert entry.redis_key is None
        # A child's key is the export prefix plus its path below the export root.
        assert entry.redis_key_prefix == PLUGIN_PREFIX + "config:"

    def test_directory_below_export_root_prefixes_children_with_its_path(self):
        doc = _ufm_doc(
            exports=[
                {
                    "name": "plugins",
                    "root": "/opt/ufm/files/conf/plugins",
                    "members": [{"path": "tools", "handler": "directory", "recursive": True}],
                }
            ]
        )
        entry = Classifier.from_dict(doc).entries[0]
        assert entry.path == "/opt/ufm/files/conf/plugins/tools"
        assert entry.redis_key_prefix == UFM_PREFIX + "plugins:tools/"

    def test_member_defaults_and_overrides(self):
        doc = _ufm_doc(
            exports=[
                {
                    "name": "sqlite",
                    "root": "/opt/ufm/files/sqlite",
                    "members": [
                        {"path": "a.db", "handler": "sqlite"},
                        {
                            "path": "gv.db",
                            "handler": "sqlite",
                            "key": "main-db",
                            "rateLimitMs": 250,
                            "pollIntervalMs": 2000,
                            "snapshotMethod": "online_backup",
                            "baseline": "image",
                            "baselinePath": "/opt/ufm/baseline/gv.db",
                        },
                    ],
                }
            ]
        )
        default, custom = Classifier.from_dict(doc).entries
        assert (default.rate_limit_ms, default.poll_interval_ms) == (100, 200)
        assert default.baseline is Baseline.SKIP
        assert default.snapshot_method is None
        assert custom.redis_key == UFM_PREFIX + "sqlite:main-db"
        assert (custom.rate_limit_ms, custom.poll_interval_ms) == (250, 2000)
        assert custom.snapshot_method == "online_backup"
        assert custom.baseline is Baseline.IMAGE
        assert custom.baseline_path == "/opt/ufm/baseline/gv.db"

    def test_import_defaults(self):
        imported = Classifier.from_dict(_plugin_doc()).imports[0]
        assert imported.owner == Owner("ufm")
        assert imported.export == "opensm"
        assert imported.destination == VIEW
        assert imported.include == ()
        assert imported.required is False
        assert imported.file_mode is None

        assert imported.notify.enabled is False
        assert imported.notify.method == "POST"
        assert imported.notify.events == ("create", "update", "delete")
        assert imported.notify.notify_on_initial_sync is False
        assert imported.notify.debounce_milliseconds == 500
        assert imported.notify.timeout_seconds == 5
        assert imported.notify.failure_policy == "report"

    def test_import_with_include_and_mode(self):
        doc = _plugin_doc(
            imports=[
                _import(
                    include=["opensm.conf", "*.conf"],
                    required=True,
                    fileMode="0640",
                )
            ]
        )
        imported = Classifier.from_dict(doc).imports[0]
        assert imported.include == ("opensm.conf", "*.conf")
        assert imported.required is True
        assert imported.file_mode == 0o640

    def test_fields_starting_with_x_are_notes(self):
        doc = _plugin_doc()
        doc["x-note"] = "anything"
        doc["exports"][0]["x-phase"] = 3
        doc["exports"][0]["members"][0]["x-writer"] = "init.sh"
        doc["imports"][0]["x-why"] = "reads opensm.conf"
        assert len(Classifier.from_dict(doc)) == 1


class TestShortForm:
    def test_directory_source_is_the_export_root(self):
        doc = _ufm_doc(
            exports=[
                {
                    "name": "opensm",
                    "source": "/opt/ufm/files/conf/opensm",
                    "handler": "directory",
                    "recursive": True,
                }
            ]
        )
        c = Classifier.from_dict(doc)
        assert c.exports[0].root == "/opt/ufm/files/conf/opensm"
        assert c.entries[0].path == "/opt/ufm/files/conf/opensm"
        assert c.entries[0].recursive is True
        assert c.entries[0].redis_key_prefix == UFM_PREFIX + "opensm:"

    def test_file_source_uses_its_parent_as_the_export_root(self):
        doc = _ufm_doc(
            exports=[
                {
                    "name": "alarm",
                    "source": "/opt/ufm/files/csv/last_alarm_id",
                    "handler": "atomic_blob",
                }
            ]
        )
        c = Classifier.from_dict(doc)
        assert c.exports[0].root == "/opt/ufm/files/csv"
        assert c.entries[0].path == "/opt/ufm/files/csv/last_alarm_id"
        assert c.entries[0].redis_key == UFM_PREFIX + "alarm:last_alarm_id"

    def test_short_form_cannot_be_mixed_with_members(self):
        doc = _ufm_doc()
        doc["exports"][0]["source"] = "/opt/ufm/files/conf/opensm"
        _rejects(doc, "'source' \\(short form\\) cannot be combined")


class TestSharedRoot:
    def test_ufm_root_is_its_own_shared_path(self):
        export = Classifier.from_dict(_ufm_doc()).exports[0]
        assert export.shared_root == "/opt/ufm/files/conf/opensm"
        assert export.shared_path(export.members[0]) == "/opt/ufm/files/conf/opensm/opensm.conf"

    @pytest.mark.parametrize(
        ("root", "shared"),
        [
            ("/config", "/opt/ufm/files/conf/plugins/port-warden"),
            ("/config/sub", "/opt/ufm/files/conf/plugins/port-warden/sub"),
            ("/data", "/opt/ufm/files/data/plugins/port-warden"),
            ("/data/a/b", "/opt/ufm/files/data/plugins/port-warden/a/b"),
        ],
    )
    def test_plugin_volumes_map_to_the_plugin_directories(self, root, shared):
        doc = _plugin_doc()
        doc["exports"][0]["root"] = root
        assert Classifier.from_dict(doc).exports[0].shared_root == shared

    def test_plugin_may_name_any_path_under_the_ufm_files_tree(self):
        doc = _plugin_doc()
        doc["exports"][0].update(root="/shared", sharedRoot="/opt/ufm/files/conf/telemetry")
        export = Classifier.from_dict(doc).exports[0]
        assert export.shared_root == "/opt/ufm/files/conf/telemetry"
        assert export.shared_path(export.members[0]) == "/opt/ufm/files/conf/telemetry"


class TestEntriesClassifierUnchanged:
    """A classifier with ``entries`` behaves exactly as before version 2."""

    DOC = {
        "entries": [
            {
                "path": "/opt/ufm/files/conf/opensm/opensm.conf",
                "handler": "blob",
                "redis_key": "ufm:opensm:opensm.conf",
                "trigger": "watchdog",
                "baseline": "skip",
                "phase": 4,
            },
            {
                "path": "/opt/ufm/files/conf/plugins",
                "handler": "directory",
                "redis_key_prefix": "ufm:cfg:plugins:",
                "recursive": True,
                "trigger": "watchdog",
                "phase": 3,
            },
        ]
    }

    def test_loads_with_todays_keys_and_no_owner(self):
        c = Classifier.from_dict(copy.deepcopy(self.DOC))
        assert c.schema_version == 1
        assert c.deployment_id is None
        assert c.owner is None
        assert c.owner_prefix is None
        assert c.exports == ()
        assert c.imports == ()
        assert [e.redis_key or e.redis_key_prefix for e in c.entries] == [
            "ufm:opensm:opensm.conf",
            "ufm:cfg:plugins:",
        ]
        assert all(e.export is None and e.export_path is None for e in c.entries)

    def test_unknown_entry_fields_are_still_ignored(self):
        # The UFM chart's classifier carries 'trigger' and 'phase' on every entry.
        assert len(Classifier.from_dict(copy.deepcopy(self.DOC))) == 2

    def test_explicit_schema_version_1_is_the_same(self):
        doc = dict(copy.deepcopy(self.DOC), schemaVersion=1)
        assert Classifier.from_dict(doc).entries == Classifier.from_dict(self.DOC).entries

    def test_unsupported_schema_version(self):
        doc = dict(copy.deepcopy(self.DOC), schemaVersion=3)
        _rejects(doc, "unsupported schemaVersion 3")


class TestValidationErrors:
    # 1 -- two imports have the same name.
    def test_01_duplicate_import_name(self):
        doc = _plugin_doc(imports=[_import(), _import(destination="/views/other")])
        doc = _plugin_doc(imports=[_import(), _import(destination="/views/other")])
        _rejects(doc, "import 'opensm-config': duplicate import name")

    # 2 -- two import destinations are equal, or one is inside the other.
    @pytest.mark.parametrize("second", [VIEW, VIEW + "/sub"])
    def test_02_overlapping_import_destinations(self, second):
        doc = _plugin_doc(imports=[_import(), _import(name="second", destination=second)])
        _rejects(doc, "import 'second': destination .* overlaps the destination")

    # 3 -- two export members give the same backend key, or one key is a prefix
    # of another member's keys.
    def test_03_duplicate_export_key(self):
        doc = _ufm_doc()
        doc["exports"][0]["members"][1]["key"] = "opensm.conf"
        _rejects(doc, "collides with")

    def test_03_key_under_a_directory_prefix(self):
        doc = _ufm_doc(
            exports=[
                {
                    "name": "conf",
                    "root": "/opt/ufm/files/conf",
                    "members": [
                        {"path": "plugins", "handler": "directory"},
                        {"path": "a.json", "handler": "blob", "key": "plugins/a.json"},
                    ],
                }
            ]
        )
        _rejects(doc, "collides with")

    # 4 -- a handler is not one of the four. (That an import does not refer to a
    # sqlite member can only be checked against the owner's manifest at run
    # time: the importing classifier does not contain the other owner's export.)
    def test_04_unknown_handler(self):
        doc = _ufm_doc()
        doc["exports"][0]["members"][0]["handler"] = "tarball"
        _rejects(doc, "invalid handler 'tarball'")

    def test_04_missing_handler(self):
        doc = _ufm_doc()
        del doc["exports"][0]["members"][0]["handler"]
        _rejects(doc, "missing 'handler'")

    # 5 -- an import destination is not absolute.
    def test_05_relative_import_destination(self):
        _rejects(
            _plugin_doc(imports=[_import(destination="views/opensm")]),
            "import 'opensm-config': 'destination' 'views/opensm' must be an absolute path",
        )

    # 6 -- a path is both export and import.
    @pytest.mark.parametrize("destination", ["/config", "/config/opensm"])
    def test_06_import_destination_inside_an_export(self, destination):
        doc = _plugin_doc(imports=[_import(destination=destination)])
        _rejects(doc, "overlaps '/config', which export 'config' publishes", ["/"])

    def test_06_export_inside_an_import_destination(self):
        doc = _plugin_doc(imports=[_import(destination="/config")])
        doc["exports"][0]["root"] = "/config/sub"
        _rejects(doc, "overlaps '/config/sub', which export 'config' publishes", ["/"])

    # 7 -- schemaVersion is missing or is not 2 while exports or imports is present.
    @pytest.mark.parametrize("version", [None, 1, "2", True])
    def test_07_exports_without_schema_version_2(self, version):
        doc = _ufm_doc()
        if version is None:
            del doc["schemaVersion"]
        else:
            doc["schemaVersion"] = version
        _rejects(doc, "require schemaVersion: 2")

    # 8 -- entries together with exports or imports.
    def test_08_entries_with_exports(self):
        doc = _ufm_doc(entries=TestEntriesClassifierUnchanged.DOC["entries"])
        _rejects(doc, "'entries' cannot be combined with schema version 2")

    def test_08_entries_with_schema_version_2(self):
        doc = {"schemaVersion": 2, "entries": TestEntriesClassifierUnchanged.DOC["entries"]}
        _rejects(doc, "'entries' cannot be combined with schema version 2")

    # 9 -- both exports and imports are empty.
    @pytest.mark.parametrize("empty", [{}, {"exports": [], "imports": []}])
    def test_09_no_exports_and_no_imports(self, empty):
        doc = _ufm_doc(**empty)
        if not empty:
            del doc["exports"]
        _rejects(doc, "at least one export or one import")

    # 10 -- deploymentId is missing or breaks the character rule.
    @pytest.mark.parametrize(
        "value", [None, "", "Fabric-A", "-fabric", "fabric-", "fab:ric", "a" * 49, 7]
    )
    def test_10_bad_deployment_id(self, value):
        doc = _ufm_doc()
        if value is None:
            del doc["deploymentId"]
        else:
            doc["deploymentId"] = value
        _rejects(doc, "classifier: 'deploymentId' must be")

    def test_10_longest_deployment_id_is_accepted(self):
        assert Classifier.from_dict(_ufm_doc(deploymentId="a" * 48)).deployment_id == "a" * 48

    # 11 -- the owner is wrong.
    @pytest.mark.parametrize(
        "owner", ["operator", "plugin", "plugin:", "ufm:x", "UFM", {"type": "ufm"}, None]
    )
    def test_11_owner_is_not_ufm_or_a_plugin(self, owner):
        _rejects(_ufm_doc(owner=owner), "owner: (must be 'ufm' or 'plugin:<name>'|'name' must be)")

    def test_11_missing_owner(self):
        doc = _ufm_doc()
        del doc["owner"]
        _rejects(doc, "owner: must be 'ufm' or 'plugin:<name>', got None")

    def test_11_plugin_name_breaks_the_character_rule(self):
        _rejects(_plugin_doc(owner="plugin:Port_Warden"), "owner: 'name' must")

    # 12 -- two exports have the same name; an export is named state-mirror.
    def test_12_duplicate_export_name(self):
        doc = _ufm_doc()
        doc["exports"].append(
            {
                "name": "opensm",
                "root": "/opt/ufm/files/sqlite",
                "members": [{"path": "gv.db", "handler": "sqlite"}],
            }
        )
        _rejects(doc, "export 'opensm': duplicate export name")

    def test_12_reserved_export_name(self):
        doc = _ufm_doc()
        doc["exports"][0]["name"] = "state-mirror"
        _rejects(doc, "the name 'state-mirror' is reserved")

    def test_12_export_name_breaks_the_character_rule(self):
        doc = _ufm_doc()
        doc["exports"][0]["name"] = "open:sm"
        _rejects(doc, "exports\\[0\\]: 'name' must be")

    def test_name_with_a_trailing_newline_is_rejected(self):
        """A YAML block value (``deploymentId: |``) ends with a newline."""
        _rejects(_ufm_doc(deploymentId="fabric-a\n"), "'deploymentId' must be")
        _rejects(_plugin_doc(owner="plugin:port-warden\n"), "'name' must")
        doc = _ufm_doc()
        doc["exports"][0]["name"] = "opensm\n"
        _rejects(doc, "exports\\[0\\]: 'name' must be")
        _rejects(_plugin_doc(imports=[_import(name="opensm-config\n")]), "'name' must be")
        _rejects(_plugin_doc(imports=[_import(**{"from": "ufm/opensm\n"})]), "'export' must be")

    def test_import_of_the_reserved_export_name_is_rejected(self):
        """No owner can publish it, so a required import would never be ready."""
        doc = _plugin_doc(imports=[_import(**{"from": "ufm/state-mirror"}, required=True)])
        _rejects(doc, "'from' cannot name the reserved export 'state-mirror'")

    # 13 -- an export root is not absolute; a member path is absolute or leaves root.
    def test_13_relative_export_root(self):
        doc = _ufm_doc()
        doc["exports"][0]["root"] = "conf/opensm"
        _rejects(doc, "export 'opensm': 'root' 'conf/opensm' must be an absolute path")

    def test_13_absolute_member_path(self):
        doc = _ufm_doc()
        doc["exports"][0]["members"][0]["path"] = "/etc/passwd"
        _rejects(doc, "must be relative to the export root")

    @pytest.mark.parametrize("path", ["..", "../x", "a/../../x"])
    def test_13_member_path_leaves_the_root(self, path):
        doc = _ufm_doc()
        doc["exports"][0]["members"][0]["path"] = path
        _rejects(doc, "leaves the export root")

    def test_13_file_handler_on_the_export_root(self):
        doc = _ufm_doc()
        doc["exports"][0]["members"][0]["path"] = "."
        _rejects(doc, "path '.' is the export root and needs the directory handler")

    # 14 -- two export members cover the same local path, or one is inside
    # another's recursive directory.
    def test_14_same_local_path_in_two_exports(self):
        doc = _ufm_doc()
        doc["exports"].append(
            {
                "name": "again",
                "root": "/opt/ufm/files/conf",
                "members": [{"path": "opensm/opensm.conf", "handler": "blob"}],
            }
        )
        _rejects(doc, "duplicate path: /opt/ufm/files/conf/opensm/opensm.conf")

    def test_14_file_inside_a_recursive_directory(self):
        doc = _ufm_doc()
        doc["exports"].append(
            {
                "name": "conf",
                "root": "/opt/ufm/files/conf",
                "members": [{"path": ".", "handler": "directory", "recursive": True}],
            }
        )
        _rejects(doc, "have overlapping ownership")

    # 15 -- sharedRoot is not absolute or is outside /opt/ufm/files; or root is
    # outside the known roots and no sharedRoot is given.
    def test_15_relative_shared_root(self):
        doc = _plugin_doc()
        doc["exports"][0]["sharedRoot"] = "conf/telemetry"
        _rejects(doc, "'sharedRoot' 'conf/telemetry' must be an absolute path")

    @pytest.mark.parametrize("shared", ["/etc", "/opt/ufm/files-other", "/opt/ufm/files/../x"])
    def test_15_shared_root_outside_the_ufm_files_tree(self, shared):
        doc = _plugin_doc()
        doc["exports"][0]["sharedRoot"] = shared
        _rejects(doc, "is outside /opt/ufm/files")

    def test_15_plugin_root_outside_known_roots_needs_shared_root(self):
        doc = _plugin_doc()
        doc["exports"][0]["root"] = "/var/lib/plugin"
        _rejects(doc, "'root' '/var/lib/plugin' is outside /opt/ufm/files, /config, /data")

    def test_15_ufm_root_outside_the_files_tree_needs_shared_root(self):
        # /config and /data stand for a plugin's directories, so they give UFM no
        # shared path.
        doc = _ufm_doc()
        doc["exports"][0]["root"] = "/config"
        _rejects(doc, "'root' '/config' is outside /opt/ufm/files; set 'sharedRoot'")

    # 16 -- an import destination is outside every view root the chart set.
    def test_16_destination_outside_view_roots(self):
        _rejects(
            _plugin_doc(imports=[_import(destination="/opt/ufm/files/conf/telemetry")]),
            "is not inside any view root \\(STATE_MIRROR_VIEW_ROOTS: /views\\)",
        )

    def test_16_no_view_roots(self, monkeypatch):
        monkeypatch.delenv(VIEW_ROOTS_ENV)
        _rejects(
            _plugin_doc(), "is not inside any view root \\(STATE_MIRROR_VIEW_ROOTS: not set\\)"
        )

    def test_16_relative_view_root(self):
        _rejects(_plugin_doc(), "STATE_MIRROR_VIEW_ROOTS: 'view root' 'views' must be", ["views"])

    def test_16_view_roots_are_read_from_the_environment(self, monkeypatch):
        monkeypatch.setenv(VIEW_ROOTS_ENV, f"/views{os.pathsep}/other-views")
        assert Classifier.from_dict(_plugin_doc()).view_roots == ("/views", "/other-views")

    def test_16_view_roots_are_not_a_classifier_field(self):
        _rejects(
            _plugin_doc(viewRoots=[VIEW]),
            "'viewRoots' is not a classifier field: the chart sets STATE_MIRROR_VIEW_ROOTS",
        )

    # 17 -- an import refers to the classifier's own owner, or 'from' is malformed.
    def test_17_import_from_own_owner(self):
        doc = _plugin_doc(imports=[_import(**{"from": "plugin:port-warden/config"})])
        _rejects(doc, "cannot refer to the classifier's own owner \\(plugin:port-warden\\)")

    def test_17_import_from_another_plugin_is_accepted(self):
        doc = _plugin_doc(imports=[_import(**{"from": "plugin:other/config"})])
        imported = Classifier.from_dict(doc).imports[0]
        assert (imported.owner.label, imported.export) == ("plugin:other", "config")

    @pytest.mark.parametrize(
        "source", [None, "opensm", "ufm/", "/opensm", "ufm/a/b", "operator/opensm", ["ufm", "x"]]
    )
    def test_17_from_is_not_an_owner_and_an_export(self, source):
        doc = _plugin_doc(imports=[_import(**{"from": source})])
        _rejects(doc, "'from' (must be '<owner>/<export>'|owner: must be)|'export' must be")

    @pytest.mark.parametrize("field", ["owner", "export"])
    def test_17_owner_and_export_are_one_field(self, field):
        doc = _plugin_doc(imports=[_import(**{field: "ufm"})])
        _rejects(doc, "'owner' and 'export' are written as one field, 'from: <owner>/<export>'")

    # 18 -- an include pattern is absolute or contains '..'.
    @pytest.mark.parametrize("pattern", ["/etc/passwd", "../secret", "a/../../b"])
    def test_18_bad_include_pattern(self, pattern):
        _rejects(_plugin_doc(imports=[_import(include=[pattern])]), "'include' pattern")

    # 19 -- the hook is wrong.
    @pytest.mark.parametrize(
        "url",
        [
            "http://10.0.0.5:9338/reload",
            "https://127.0.0.1:9338/reload",
            "http://127.0.0.1/reload",
            "http://localhost.example.com:80/",
            "http://user:pw@127.0.0.1:9338/",
            "127.0.0.1:9338",
            9338,
            "http://127.0.0.1:0/",
            "http://127.0.0.1:99999/",
            "http://[::1]:80/",
            "http://[localhost]:80",
            "http://x[localhost]:80",
            "http://[127.0.0.1]:80",
            "http://localhost:4_5",
            "http://127.0.0.1:+1",
            "http://localhost:80/a\\b",
            "http://0.0.0.0:80/",
            "http://127.0.0.2:80/",
            "http://127.0.0.1.example.com:80/",
            "http://@127.0.0.1:80/",
            "http://127.0.0.1:80\\@example.com/",
            "http://127.0.0.1:80/x#frag",
            "http://localhost:80/#",
            "http://localhost:80/a b",
            "http://localhost:80/a\tb",
            "\rhttp://localhost:80/",
            "http://localhost:80/\n",
            "http://localhost:80/\x00",
            "http://localhost:80/\x7f",
            "http://127.0.0.1:80/café",
        ],
    )
    def test_a31a_hook_url_is_not_loopback_http_with_a_port(self, url):
        doc = _plugin_doc(imports=[_import(notify={"enabled": True, "url": url})])
        _rejects(doc, "notify: 'url' must be http://127.0.0.1:<port> or http://localhost")

    @pytest.mark.parametrize(
        "url",
        [
            "http://127.0.0.1:9338/cert_refresh",
            "http://localhost:8080/r?x=1",
            "HTTP://127.0.0.1:80/x",
            "http://127.0.0.1:80/caf%C3%A9",
            "http://localhost:1",
            "http://127.0.0.1:65535/",
        ],
    )
    def test_a31a_valid_loopback_url_is_preserved(self, url):
        config = {
            "enabled": True,
            "url": url,
            "events": ["update"],
            "notifyOnInitialSync": True,
            "debounceMilliseconds": 60000,
            "timeoutSeconds": 60,
        }
        doc = _plugin_doc(imports=[_import(notify=config)])
        hook = Classifier.from_dict(doc).imports[0].notify
        assert hook.enabled
        assert hook.notify_on_initial_sync
        assert hook.url == url
        assert hook.events == ("update",)
        assert hook.debounce_milliseconds == 60000
        assert hook.timeout_seconds == 60

    @pytest.mark.parametrize(
        ("field", "value"), [("debounceMilliseconds", 60001), ("timeoutSeconds", 61)]
    )
    def test_a31_rejects_excessive_delay(self, field, value):
        _rejects(_plugin_doc(imports=[_import(notify={field: value})]), field)

    def test_a31_empty_events_only_when_disabled(self):
        hook = {"url": "http://localhost:8080/r", "events": [], "enabled": False}
        doc = _plugin_doc(imports=[_import(notify=hook)])
        assert Classifier.from_dict(doc).imports[0].notify.events == ()
        hook["enabled"] = True
        _rejects(_plugin_doc(imports=[_import(notify=hook)]), "events")

    @pytest.mark.parametrize("invalid", [None, True, "POST", []])
    def test_a31_notify_requires_mapping(self, invalid):
        _rejects(_plugin_doc(imports=[_import(notify=invalid)]), "notify: must be a mapping")

    def test_a31_unknown_notify_field(self):
        _rejects(
            _plugin_doc(imports=[_import(notify={"retries": 3})]), "notify: unknown field 'retries'"
        )

    @pytest.mark.parametrize("field", ["enabled", "notifyOnInitialSync"])
    def test_a31_hook_flag_must_be_boolean(self, field):
        _rejects(_plugin_doc(imports=[_import(notify={field: 1})]), field)

    def test_a31_enabled_hook_needs_a_url(self):
        _rejects(
            _plugin_doc(imports=[_import(notify={"enabled": True})]),
            "'url' is required when the hook is enabled",
        )

    def test_a31_hook_method_not_allowed(self):
        doc = _plugin_doc(imports=[_import(notify={"method": "DELETE"})])
        _rejects(doc, "'method' 'DELETE' is not allowed")

    def test_a31_hook_event_not_allowed(self):
        doc = _plugin_doc(imports=[_import(notify={"events": ["rename"]})])
        _rejects(doc, "event 'rename' is not allowed")

    def test_a31_hook_failure_policy_not_allowed(self):
        doc = _plugin_doc(imports=[_import(notify={"failurePolicy": "required"})])
        _rejects(doc, "'failurePolicy' 'required' is not allowed")

    @pytest.mark.parametrize("field", ["debounceMilliseconds", "timeoutSeconds"])
    @pytest.mark.parametrize("value", [0, -1, "5", True])
    def test_a31_hook_number_is_not_positive(self, field, value):
        doc = _plugin_doc(imports=[_import(notify={field: value})])
        _rejects(doc, f"'{field}' must be")

    # 20 -- a member rule of today is broken.
    def test_20_image_baseline_without_path(self):
        doc = _ufm_doc()
        doc["exports"][0]["members"][0]["baseline"] = "image"
        _rejects(doc, "baseline 'image' requires 'baselinePath'")

    def test_20_baseline_path_without_image_baseline(self):
        doc = _ufm_doc()
        doc["exports"][0]["members"][0]["baselinePath"] = "/x"
        _rejects(doc, "'baselinePath' is only valid with baseline 'image'")

    def test_20_unknown_baseline(self):
        doc = _ufm_doc()
        doc["exports"][0]["members"][0]["baseline"] = "copy"
        _rejects(doc, "invalid baseline 'copy'")

    @pytest.mark.parametrize("field", ["rateLimitMs", "pollIntervalMs"])
    @pytest.mark.parametrize("value", [0, -5, "100", 1.5, True])
    def test_20_number_is_not_a_positive_integer(self, field, value):
        doc = _ufm_doc()
        doc["exports"][0]["members"][0][field] = value
        _rejects(doc, f"'{field}' must be")

    def test_20_recursive_is_not_a_boolean(self):
        doc = _plugin_doc()
        doc["exports"][0]["members"][0]["recursive"] = "yes"
        _rejects(doc, "'recursive' must be a boolean")

    def test_20_required_is_not_a_boolean(self):
        _rejects(_plugin_doc(imports=[_import(required="yes")]), "'required' must be a boolean")

    @pytest.mark.parametrize(
        "mode", [-1, 420, 644, True, "0o644", "644 ", "0644\n", "888", "64", "00644", ""]
    )
    def test_20_file_mode_is_not_a_quoted_octal_string(self, mode):
        """A number is refused: unquoted 644 in YAML is decimal, the mode 1204."""
        _rejects(
            _plugin_doc(imports=[_import(fileMode=mode)]),
            "'fileMode' must be a quoted octal string",
        )

    @pytest.mark.parametrize(("text", "mode"), [("0644", 0o644), ("600", 0o600), ("4755", 0o4755)])
    def test_20_file_mode_as_text(self, text, mode):
        c = Classifier.from_dict(_plugin_doc(imports=[_import(fileMode=text)]))
        assert c.imports[0].file_mode == mode

    @pytest.mark.parametrize(
        ("text", "accepted"), [('"0644"', True), ("0644", False), ("644", False)]
    )
    def test_20_file_mode_as_yaml_reads_it(self, text, accepted):
        """Unquoted, YAML gives 420 for 0644 and the decimal 644 for 644."""
        import yaml

        doc = _plugin_doc(imports=[_import(fileMode=yaml.safe_load(f"mode: {text}")["mode"])])
        if accepted:
            assert Classifier.from_dict(doc).imports[0].file_mode == 0o644
        else:
            _rejects(doc, "'fileMode' must be a quoted octal string")

    # 21 -- a field is unknown and does not start with 'x-'.
    def test_21_unknown_top_level_field(self):
        _rejects(_ufm_doc(instanceId="fabric-a"), "classifier: unknown field 'instanceId'")

    def test_21_unknown_export_field(self):
        doc = _ufm_doc()
        doc["exports"][0]["keyPrefix"] = "ufm:x:"
        _rejects(doc, "export 'opensm': unknown field 'keyPrefix'")

    def test_21_unknown_member_field(self):
        # 'trigger' and 'phase' are ignored in an entries classifier, not here.
        doc = _ufm_doc()
        doc["exports"][0]["members"][0]["trigger"] = "watchdog"
        _rejects(doc, "unknown field 'trigger'")

    def test_21_misspelt_required_is_not_dropped(self):
        _rejects(
            _plugin_doc(imports=[_import(requred=True)]),
            "import 'opensm-config': unknown field 'requred'",
        )

    # 22 -- an import destination is a view root itself, or is inside the
    # directory of the view root that the sidecar keeps for staging.
    def test_22_destination_is_a_view_root(self):
        _rejects(
            _plugin_doc(imports=[_import(destination=VIEW_ROOT)]),
            "import 'opensm-config': destination '/views' is a view root itself",
        )

    def test_22_destination_is_another_view_root(self):
        doc = _plugin_doc(imports=[_import(destination="/views/nested")])
        _rejects(
            doc, "destination '/views/nested' is a view root itself", [VIEW_ROOT, "/views/nested"]
        )

    @pytest.mark.parametrize("destination", ["/views/.state-mirror", "/views/.state-mirror/x"])
    def test_22_destination_inside_the_reserved_directory(self, destination):
        _rejects(
            _plugin_doc(imports=[_import(destination=destination)]),
            "is inside the reserved directory '/views/.state-mirror'",
        )

    def test_22_a_name_that_only_starts_like_the_reserved_directory_is_accepted(self):
        doc = _plugin_doc(imports=[_import(destination="/views/.state-mirror-copy")])
        assert Classifier.from_dict(doc).imports[0].destination == "/views/.state-mirror-copy"

    def test_every_problem_is_reported_in_one_error(self):
        doc = _plugin_doc(
            deploymentId="Bad_ID",
            imports=[_import(destination="relative", requred=True)],
        )
        doc["exports"][0]["members"][0]["handler"] = "tarball"
        with pytest.raises(ClassifierError) as excinfo:
            Classifier.from_dict(doc)
        message = str(excinfo.value)
        assert message.startswith("invalid classifier: ")
        for part in ("'deploymentId' must be", "invalid handler", "'requred'", "absolute path"):
            assert part in message


class TestExamples:
    def test_ufm_example(self):
        c = Classifier.load_file(os.path.join(EXAMPLES, "classifier-v2-ufm.yaml"))
        assert c.owner == Owner("ufm")
        assert [e.name for e in c.exports] == ["opensm", "sqlite"]
        assert len(c) == 4
        assert c.imports == ()

    def test_plugin_example(self):
        c = Classifier.load_file(os.path.join(EXAMPLES, "classifier-v2-plugin.yaml"))
        assert c.owner == Owner("plugin", "port-warden")
        assert [e.redis_key_prefix for e in c.entries] == [
            "ufm:cw-fabric-a-ufm-1:owner:plugin:port-warden:config:",
            "ufm:cw-fabric-a-ufm-1:owner:plugin:port-warden:data:",
        ]
        assert c.imports[0].required is True

    def test_import_only_example(self):
        c = Classifier.load_file(os.path.join(EXAMPLES, "classifier-v2-import-only.yaml"))
        assert c.entries == []
        assert c.imports[0].include == ("opensm.conf",)


class TestExplicitRetirement:
    def test_retirement_names_are_loaded(self):
        classifier = Classifier.from_dict(_ufm_doc(retiredExports=["old-conf"]))
        assert classifier.retired_exports == ("old-conf",)
        classifier.require_retirement(["old-conf"])
        with pytest.raises(ClassifierError, match="retiredExports"):
            classifier.require_retirement(["opensm"])

    @pytest.mark.parametrize("retired", ["opensm", ["opensm"], ["old", "old"], [4], ["../x"]])
    def test_invalid_retirement_is_refused(self, retired):
        _rejects(_ufm_doc(retiredExports=retired), "retiredExports")
