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

"""StateMirror classifier: the single source of truth for which UFM files are
durable and how they are mirrored to/from Redis (HLD 5.3.3, 5.4).

The classifier is a YAML document of entries; each entry binds an on-disk path
to a handler (blob, atomic_blob, directory, sqlite), a storage key (or key prefix
for directories), and a first-install baseline. The document is validated at load
time and fails closed on any structural error so a malformed classifier never
silently drops state. Unknown keys are ignored, so a consumer may carry extra
descriptive fields without breaking the load.

Schema version 2 (state sharing between UFM and plugin pods) replaces the single
``entries`` list with an owner, a list of ``exports`` (files this owner
publishes) and a list of ``imports`` (exports of other owners copied into local
read-only views). A version 2 document is validated more strictly: an unknown
field is an error unless it starts with ``x-``. Every export member is lowered
to an :class:`Entry` whose backend key carries the deployment and the owner, so
the handlers run unchanged. A document with ``entries`` loads exactly as before.
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Iterable, Optional
from urllib.parse import urlsplit

import yaml

from state_mirror import keys
from state_mirror.wire import META_SUFFIX, Identity

log = logging.getLogger(__name__)

SCHEMA_VERSION_ENTRIES = 1
SCHEMA_VERSION_SHARING = 2

# Directory, directly below a view root, that the sidecar keeps for itself: it
# stages imported files there before renaming them into a view. An import
# destination is therefore a directory below its view root, never the view root
# itself and never inside this directory.
VIEW_PRIVATE_DIR = ".state-mirror"

OWNER_UFM = "ufm"
OWNER_PLUGIN = "plugin"

# First key segment under an owner prefix that holds StateMirror's own control
# objects (export manifests, the publisher record). No export may use it.
RESERVED_EXPORT_NAME = keys.CONTROL_SEGMENT

# The UFM files tree. A claim on a file is made by its path in this tree (the
# "shared path"), which is what the legacy PVC mode mounted into every pod.
SHARED_FILES_ROOT = "/opt/ufm/files"
# A plugin's own volumes and the directory each one stands for in the UFM tree.
PLUGIN_LOCAL_ROOTS = (("/config", "conf"), ("/data", "data"))

NOTIFY_METHODS = ("POST",)
NOTIFY_EVENTS = ("create", "update", "delete")
NOTIFY_FAILURE_POLICIES = ("report",)
NOTIFY_HOSTS = ("127.0.0.1", "localhost")

# Directories below which an import may write its view, separated by ':'. The
# chart sets it from the volumes it mounts for imports. It is not a field of
# the classifier: a guard written in the file it guards would always pass.
VIEW_ROOTS_ENV = "STATE_MIRROR_VIEW_ROOTS"

# Deployment ID, plugin name, export name and import name: lowercase letters,
# digits and '-', 1 to 48 characters, starting and ending with a letter or digit.
# None of them can contain ':', so they are safe as backend key segments. The
# whole string must match: '$' alone would let a trailing newline through, and
# the newline would become part of every backend key.
_NAME_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,46}[a-z0-9])?$")
_NAME_RULE = "lowercase letters, digits and '-', 1 to 48 characters"
_FILE_MODE_RE = re.compile(r"[0-7]{3,4}")


class ClassifierError(ValueError):
    """Raised when a classifier document is structurally invalid.

    Failing closed at load time is deliberate: a bad classifier would
    otherwise silently stop mirroring some files, which is invisible until a
    pod restart loses that state.
    """


class Handler(str, Enum):
    BLOB = "blob"
    ATOMIC_BLOB = "atomic_blob"
    DIRECTORY = "directory"
    SQLITE = "sqlite"


class Baseline(str, Enum):
    """First-install behavior when the backend has no key yet (HLD 5.3.8)."""

    IMAGE = "image"
    EMPTY = "empty"
    SKIP = "skip"


@dataclass(frozen=True)
class Entry:
    """A single classified path. Mirrors one HLD 5.3.3 classifier entry."""

    path: str
    handler: Handler
    redis_key: Optional[str] = None
    redis_key_prefix: Optional[str] = None
    rate_limit_ms: int = 100
    recursive: bool = False
    baseline: Baseline = Baseline.SKIP
    baseline_path: Optional[str] = None
    snapshot_method: Optional[str] = None
    poll_interval_ms: int = 200
    # Set only for a version 2 export member: the export it belongs to and its
    # path relative to the export root ("." for the root itself).
    export: Optional[str] = None
    export_path: Optional[str] = None
    # Set only for an export member that an ``entries`` classifier published
    # before: the key (the key prefix, for a directory) it was stored under.
    legacy_key: Optional[str] = None

    @property
    def is_directory(self) -> bool:
        return self.handler is Handler.DIRECTORY

    @staticmethod
    def from_dict(raw: dict[str, Any]) -> "Entry":
        if not isinstance(raw, dict):
            raise ClassifierError(f"entry must be a mapping, got {type(raw).__name__}")
        path = raw.get("path")
        if not path or not isinstance(path, str):
            raise ClassifierError("entry is missing a non-empty string 'path'")
        handler = _coerce_enum(Handler, raw.get("handler"), "handler", path)
        baseline = _coerce_enum(
            Baseline, raw.get("baseline", Baseline.SKIP.value), "baseline", path
        )
        rate_limit_ms = _coerce_positive_int(raw.get("rate_limit_ms", 100), "rate_limit_ms", path)
        poll_interval_ms = _coerce_positive_int(
            raw.get("poll_interval_ms", 200), "poll_interval_ms", path
        )
        entry = Entry(
            path=path,
            handler=handler,
            redis_key=raw.get("redis_key"),
            redis_key_prefix=raw.get("redis_key_prefix"),
            rate_limit_ms=rate_limit_ms,
            recursive=_coerce_bool(raw.get("recursive", False), "recursive", path),
            baseline=baseline,
            baseline_path=raw.get("baseline_path"),
            snapshot_method=raw.get("snapshot_method"),
            poll_interval_ms=poll_interval_ms,
        )
        entry.validate()
        return entry

    def validate(self) -> None:
        """Enforce handler-specific invariants. Raises ClassifierError."""
        if self.is_directory:
            if not self.redis_key_prefix:
                raise ClassifierError(f"{self.path}: directory handler requires 'redis_key_prefix'")
            if self.redis_key:
                raise ClassifierError(
                    f"{self.path}: directory handler must not set 'redis_key' "
                    f"(use 'redis_key_prefix')"
                )
        else:
            if not self.redis_key:
                raise ClassifierError(
                    f"{self.path}: {self.handler.value} handler requires 'redis_key'"
                )
            if self.redis_key_prefix:
                raise ClassifierError(
                    f"{self.path}: 'redis_key_prefix' is only valid for the directory handler"
                )
        if self.baseline is Baseline.IMAGE and not self.baseline_path:
            raise ClassifierError(f"{self.path}: baseline 'image' requires 'baseline_path'")
        if self.baseline_path and self.baseline is not Baseline.IMAGE:
            raise ClassifierError(
                f"{self.path}: 'baseline_path' is only valid with baseline 'image'"
            )


@dataclass(frozen=True)
class Owner:
    """Who publishes the files of a version 2 classifier: UFM or one plugin."""

    type: str
    name: Optional[str] = None

    @property
    def label(self) -> str:
        """``ufm`` or ``plugin:<name>``, as stored in metadata and the index."""
        return OWNER_UFM if self.type == OWNER_UFM else f"{OWNER_PLUGIN}:{self.name}"

    def key_prefix(self, deployment_id: str) -> str:
        """Backend key prefix of everything this owner writes (HLD 9.2)."""
        return keys.owner_prefix(deployment_id, self.label)


@dataclass(frozen=True)
class Member:
    """One path of an export. Today's entry fields, relative to the export root."""

    path: str
    handler: Handler
    key: str
    recursive: bool = False
    rate_limit_ms: int = 100
    poll_interval_ms: int = 200
    snapshot_method: Optional[str] = None
    baseline: Baseline = Baseline.SKIP
    baseline_path: Optional[str] = None
    # Key (key prefix, for a directory) under which an ``entries`` classifier
    # stored this path. Restore reads it until the export is migrated.
    legacy_key: Optional[str] = None


@dataclass(frozen=True)
class Export:
    """A named group of paths that this owner publishes."""

    name: str
    root: str
    shared_root: str
    key_prefix: str
    members: tuple[Member, ...]

    def local_path(self, member: Member) -> str:
        return os.path.normpath(os.path.join(self.root, member.path))

    def shared_path(self, member: Member) -> str:
        """The member's path in the UFM files tree, used for the ownership claim."""
        return os.path.normpath(os.path.join(self.shared_root, member.path))

    def entry(self, member: Member) -> Entry:
        """Lower a member to the entry the handlers and the watcher work on."""
        key = self.key_prefix + member.key
        is_directory = member.handler is Handler.DIRECTORY
        return Entry(
            path=self.local_path(member),
            handler=member.handler,
            redis_key=None if is_directory else key,
            redis_key_prefix=key if is_directory else None,
            rate_limit_ms=member.rate_limit_ms,
            recursive=member.recursive,
            baseline=member.baseline,
            baseline_path=member.baseline_path,
            snapshot_method=member.snapshot_method,
            poll_interval_ms=member.poll_interval_ms,
            export=self.name,
            export_path=member.path,
            legacy_key=member.legacy_key,
        )


@dataclass(frozen=True)
class Notify:
    """Optional local HTTP call after an imported file changes (HLD 10.5)."""

    enabled: bool = False
    method: str = "POST"
    url: Optional[str] = None
    events: tuple[str, ...] = NOTIFY_EVENTS
    notify_on_initial_sync: bool = False
    debounce_milliseconds: int = 500
    timeout_seconds: int = 5
    failure_policy: str = "report"


@dataclass(frozen=True)
class Import:
    """An export of another owner, copied into a local read-only view."""

    name: str
    owner: Owner
    export: str
    destination: str
    include: tuple[str, ...] = ()
    required: bool = False
    file_mode: Optional[int] = None
    notify: Notify = field(default_factory=Notify)


@dataclass
class Classifier:
    """A validated classifier: entries, and for version 2 its exports and imports.

    ``entries`` is what the handlers, the watcher and restore work on. For a
    version 2 document it holds one entry per export member; it is empty for a
    classifier that only imports.
    """

    entries: list[Entry] = field(default_factory=list)
    schema_version: int = SCHEMA_VERSION_ENTRIES
    deployment_id: Optional[str] = None
    owner: Optional[Owner] = None
    view_roots: tuple[str, ...] = ()
    exports: tuple[Export, ...] = ()
    imports: tuple[Import, ...] = ()
    # Explicit authorization to remove exports published by an earlier classifier.
    retired_exports: tuple[str, ...] = ()

    def require_retirement(self, names: Iterable[str]) -> None:
        """Refuse accidental export loss before changing claims or publication."""
        missing = sorted(set(names) - set(self.retired_exports))
        if missing:
            raise ClassifierError(
                "export(s) "
                + ", ".join(missing)
                + " are absent from this classifier; preserve them or explicitly name them "
                "in retiredExports to retire them and empty subscriber views"
            )

    @property
    def owner_prefix(self) -> Optional[str]:
        """Backend key prefix of this owner; ``None`` for an ``entries`` classifier."""
        if self.owner is None or self.deployment_id is None:
            return None
        return self.owner.key_prefix(self.deployment_id)

    @property
    def identity(self) -> Optional[Identity]:
        """Deployment and owner stamped on every object this classifier writes."""
        if self.owner is None or self.deployment_id is None:
            return None
        return Identity(self.deployment_id, self.owner.label)

    @staticmethod
    def from_dict(doc: dict[str, Any], view_roots: Optional[list[str]] = None) -> "Classifier":
        """Validate ``doc``. ``view_roots`` defaults to the ``VIEW_ROOTS_ENV`` setting."""
        if not isinstance(doc, dict):
            raise ClassifierError("classifier document must be a mapping")
        version = doc.get("schemaVersion")
        if _is_version(version, SCHEMA_VERSION_SHARING) or "exports" in doc or "imports" in doc:
            if view_roots is None:
                view_roots = view_roots_from_env()
            return _SharingParser(doc, view_roots).parse()
        if version is not None and not _is_version(version, SCHEMA_VERSION_ENTRIES):
            raise ClassifierError(
                f"unsupported schemaVersion {version!r} "
                f"(supported: {SCHEMA_VERSION_ENTRIES}, {SCHEMA_VERSION_SHARING})"
            )
        entries = doc.get("entries")
        if not entries or not isinstance(entries, list):
            raise ClassifierError("classifier must define a non-empty 'entries' list")
        classifier = Classifier([Entry.from_dict(e) for e in entries])
        classifier._check_uniqueness()
        return classifier

    @staticmethod
    def load_file(yaml_path: str) -> "Classifier":
        """Load and validate a classifier YAML file."""
        try:
            with open(yaml_path, "r", encoding="utf-8") as f:
                doc = yaml.safe_load(f)
        except OSError as exc:
            log.error("cannot read classifier %s: %s", yaml_path, exc)
            raise ClassifierError(f"cannot read classifier {yaml_path}: {exc}") from exc
        except yaml.YAMLError as exc:
            log.error("classifier %s is not valid YAML: %s", yaml_path, exc)
            raise ClassifierError(f"classifier {yaml_path} is not valid YAML: {exc}") from exc
        classifier = Classifier.from_dict(doc)
        if classifier.schema_version == SCHEMA_VERSION_SHARING:
            log.info(
                "loaded classifier %s for owner %s in deployment %s: "
                "%d export(s) with %d entries, %d import(s)",
                yaml_path,
                classifier.owner.label,
                classifier.deployment_id,
                len(classifier.exports),
                len(classifier),
                len(classifier.imports),
            )
        else:
            log.info("loaded classifier %s with %d entries", yaml_path, len(classifier))
        return classifier

    def _check_uniqueness(self) -> None:
        errors = self._uniqueness_errors()
        if errors:
            raise ClassifierError("invalid classifier: " + "; ".join(errors))

    def _uniqueness_errors(self) -> list[str]:
        """Report overlapping filesystem ownership and backend keyspaces.

        Reports *every* problem in one error rather than failing on the first,
        so a misconfigured classifier surfaces all its issues at once -- but
        still fails closed (a bad classifier never loads). Beyond exact
        duplicates this also rejects *nested* keyspaces: a non-directory
        ``redis_key`` that falls under a directory ``redis_key_prefix`` (or one
        prefix nested under another) would collide on restore, where the
        directory handler enumerates every key under its prefix. A file nested
        below a recursive directory is likewise rejected because two handlers
        would otherwise own the same filesystem path.
        """
        errors: list[str] = []
        paths: set[str] = set()
        seen: list[tuple[str, bool]] = []  # (key_or_prefix, is_prefix), in order
        entries_seen: list[Entry] = []
        for e in self.entries:
            normalized_path = os.path.realpath(e.path)
            if normalized_path in paths:
                errors.append(f"duplicate path: {e.path}")
            paths.add(normalized_path)
            for other in entries_seen:
                if _filesystem_path_overlap(e, other):
                    errors.append(
                        f"filesystem paths {e.path!r} and {other.path!r} have overlapping ownership"
                    )
            entries_seen.append(e)
            key = e.redis_key_prefix if e.is_directory else e.redis_key
            if key is None:
                continue  # missing key already reported by Entry.validate()
            for other_key, other_is_prefix in seen:
                if _keys_collide(key, e.is_directory, other_key, other_is_prefix):
                    errors.append(
                        f"redis key/prefix {key!r} ({e.path}) collides with {other_key!r}"
                    )
                elif _metadata_keys_collide(key, e.is_directory, other_key, other_is_prefix):
                    errors.append(
                        f"redis key/prefix {key!r} ({e.path}) collides with a metadata key "
                        f"generated for {other_key!r}"
                    )
            seen.append((key, e.is_directory))
        legacy_seen: list[tuple[str, bool]] = []
        for e in self.entries:
            if e.legacy_key is None:
                continue
            for other_key, other_is_prefix in legacy_seen:
                if _keys_collide(
                    e.legacy_key, e.is_directory, other_key, other_is_prefix
                ) or _metadata_keys_collide(
                    e.legacy_key, e.is_directory, other_key, other_is_prefix
                ):
                    errors.append(
                        f"legacyKey {e.legacy_key!r} ({e.path}) collides with {other_key!r}"
                    )
            legacy_seen.append((e.legacy_key, e.is_directory))
        return errors

    def __len__(self) -> int:
        return len(self.entries)


def _coerce_enum(enum_cls, value, field_name: str, path: str):
    if value is None:
        raise ClassifierError(f"{path}: missing '{field_name}'")
    try:
        return enum_cls(value)
    except ValueError:
        allowed = ", ".join(e.value for e in enum_cls)
        raise ClassifierError(
            f"{path}: invalid {field_name} '{value}' (allowed: {allowed})"
        ) from None


def _coerce_positive_int(value: Any, field_name: str, path: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ClassifierError(f"{path}: '{field_name}' must be an integer")
    if value <= 0:
        raise ClassifierError(f"{path}: '{field_name}' must be > 0")
    return value


def _coerce_bool(value: Any, field_name: str, path: str) -> bool:
    """Strictly coerce a YAML boolean.

    A plain ``bool()`` cast is unsafe: a quoted ``"false"`` is a non-empty
    string and would become ``True``, silently flipping the meaning. Accept only
    a real boolean or the explicit strings ``true``/``false`` (case-insensitive).
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        low = value.strip().lower()
        if low == "true":
            return True
        if low == "false":
            return False
    raise ClassifierError(f"{path}: '{field_name}' must be a boolean (true/false), got {value!r}")


def _keys_collide(key_a: str, a_is_prefix: bool, key_b: str, b_is_prefix: bool) -> bool:
    """True if two key/prefix specs share keyspace.

    Exact keys collide only when equal; a prefix collides with any key or prefix
    that starts with it (in either direction), since the directory handler reads
    back every key under its prefix.
    """
    return (
        key_a == key_b
        or (a_is_prefix and key_b.startswith(key_a))
        or (b_is_prefix and key_a.startswith(key_b))
    )


def _metadata_keys_collide(key_a: str, a_is_prefix: bool, key_b: str, b_is_prefix: bool) -> bool:
    """Whether either entry can overwrite the other's generated metadata key."""
    if not a_is_prefix and not b_is_prefix:
        return key_a == key_b + META_SUFFIX or key_b == key_a + META_SUFFIX
    if a_is_prefix != b_is_prefix:
        prefix = key_a if a_is_prefix else key_b
        exact_key = key_b if a_is_prefix else key_a
        return (exact_key + META_SUFFIX).startswith(prefix)
    return False


def _filesystem_path_overlap(a: Entry, b: Entry) -> bool:
    """Whether two handlers can mirror the same filesystem object."""
    a_path = os.path.realpath(a.path)
    b_path = os.path.realpath(b.path)
    if a_path == b_path:
        return False

    def contains(directory: str, candidate: str) -> bool:
        try:
            return os.path.commonpath([directory, candidate]) == directory
        except ValueError:
            return False

    def owns(entry: Entry, directory: str, other: Entry, candidate: str) -> bool:
        if not entry.is_directory:
            return False
        if entry.recursive:
            return contains(directory, candidate)
        return not other.is_directory and os.path.dirname(candidate) == directory

    return owns(a, a_path, b, b_path) or owns(b, b_path, a, a_path)


# --- schema version 2: owner, exports and imports ----------------------------

_TOP_FIELDS = ("schemaVersion", "deploymentId", "owner", "exports", "imports", "retiredExports")
_MEMBER_FIELDS = (
    "path",
    "handler",
    "recursive",
    "key",
    "rateLimitMs",
    "pollIntervalMs",
    "snapshotMethod",
    "baseline",
    "baselinePath",
    "legacyKey",
)
_EXPORT_FIELDS = ("name", "root", "sharedRoot", "members")
# The short form of HLD 10.1: one member written on the export itself.
_EXPORT_SHORT_FIELDS = ("name", "source", "sharedRoot") + tuple(
    f for f in _MEMBER_FIELDS if f != "path"
)
_IMPORT_FIELDS = ("name", "from", "destination", "include", "required", "fileMode", "notify")
_NOTIFY_FIELDS = (
    "enabled",
    "method",
    "url",
    "events",
    "notifyOnInitialSync",
    "debounceMilliseconds",
    "timeoutSeconds",
    "failurePolicy",
)
# Fields that are refused with an explanation instead of "unknown field".
_TOP_HINTS = {
    "viewRoots": f"'viewRoots' is not a classifier field: the chart sets {VIEW_ROOTS_ENV}",
}
_IMPORT_HINTS = {
    "owner": "'owner' and 'export' are written as one field, 'from: <owner>/<export>'",
    "export": "'owner' and 'export' are written as one field, 'from: <owner>/<export>'",
}


def _is_loopback_url(url: Any) -> bool:
    """Check the raw target before urlsplit can strip whitespace or control characters."""
    if not isinstance(url, str) or not url.isascii() or not url.isprintable():
        return False
    if any(char in url for char in (" ", "@", "\\", "#")):
        return False
    try:
        parts = urlsplit(url)
        # Older Python versions accept brackets and non-decimal port syntax.
        host, _, port = parts.netloc.partition(":")
        return (
            parts.scheme == "http"
            and host.lower() in NOTIFY_HOSTS
            and port.isdecimal()
            and 1 <= int(port) <= 65535
        )
    except ValueError:
        return False


def view_roots_from_env() -> list[str]:
    """The view roots the chart configured; none when the variable is unset."""
    return [root for root in os.environ.get(VIEW_ROOTS_ENV, "").split(os.pathsep) if root]


def _is_version(value: Any, expected: int) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value == expected


def _inside(directory: str, candidate: str) -> bool:
    """Whether ``candidate`` is ``directory`` or lies below it (both normalized)."""
    if directory == candidate:
        return True
    return candidate.startswith(directory.rstrip(os.sep) + os.sep)


def view_layout_problem(destination: str, view_roots: Iterable[str]) -> Optional[str]:
    """Why ``destination`` cannot hold a view below ``view_roots``; ``None`` if it can.

    Both are normalized absolute paths. The application mounts the destination
    only, so the files staged in ``<view root>/.state-mirror`` stay out of its
    sight; that needs the destination to be a directory below the view root.
    """
    for root in view_roots:
        if destination == root:
            return (
                f"destination {destination!r} is a view root itself; it must be a directory "
                f"below the view root, so that files are staged outside the destination"
            )
        private = os.path.join(root, VIEW_PRIVATE_DIR)
        if _inside(private, destination):
            return f"destination {destination!r} is inside the reserved directory {private!r}"
    return None


def _paths_overlap(a: str, b: str) -> bool:
    return _inside(a, b) or _inside(b, a)


class _SharingParser:
    """Parse and validate a version 2 document, collecting every problem.

    Nothing is raised until the whole document has been read, so one load
    reports all mistakes together, as the ``entries`` loader does for overlaps.
    """

    def __init__(self, doc: dict[str, Any], view_roots: list[str]):
        self._doc = doc
        self._view_roots_setting = view_roots
        self._errors: list[str] = []

    def parse(self) -> Classifier:
        doc = self._doc
        self._unknown_fields(doc, _TOP_FIELDS + ("entries",), "classifier", _TOP_HINTS)
        if not _is_version(doc.get("schemaVersion"), SCHEMA_VERSION_SHARING):
            self._errors.append(
                f"'exports' and 'imports' require schemaVersion: {SCHEMA_VERSION_SHARING} "
                f"(got {doc.get('schemaVersion')!r})"
            )
        if "entries" in doc:
            self._errors.append(
                "'entries' cannot be combined with schema version 2 "
                "('exports' and 'imports'); use one or the other"
            )

        deployment_id = self._name(doc.get("deploymentId"), "deploymentId", "classifier")
        owner = self._owner(doc.get("owner"), "owner")
        view_roots = self._view_roots(self._view_roots_setting)
        exports = self._exports(doc.get("exports"), deployment_id, owner)
        imports = self._imports(doc.get("imports"), owner, view_roots)
        retired = []
        for item in self._list(doc.get("retiredExports"), "retiredExports"):
            name = self._name(item, "name", "retiredExports")
            if name:
                if name == RESERVED_EXPORT_NAME:
                    self._errors.append("retiredExports: reserved export name")
                if name in retired:
                    self._errors.append("retiredExports: duplicate export name")
                if any(export.name == name for export in exports):
                    self._errors.append(f"retiredExports: {name!r} is still an active export")
                retired.append(name)
        if (
            not exports
            and not imports
            and not retired
            and self._is_list_or_absent("exports", "imports")
        ):
            self._errors.append("classifier must define at least one export or one import")

        classifier = Classifier(
            entries=[export.entry(member) for export in exports for member in export.members],
            schema_version=SCHEMA_VERSION_SHARING,
            deployment_id=deployment_id,
            owner=owner,
            view_roots=tuple(view_roots),
            exports=tuple(exports),
            imports=tuple(imports),
            retired_exports=tuple(retired),
        )
        for entry in classifier.entries:
            self._collect(entry.validate)
        self._errors.extend(classifier._uniqueness_errors())
        self._check_export_import_overlap(exports, imports)
        if self._errors:
            raise ClassifierError("invalid classifier: " + "; ".join(self._errors))
        return classifier

    # --- owner -----------------------------------------------------------

    def _owner(self, raw: Any, ctx: str) -> Optional[Owner]:
        """``ufm`` or ``plugin:<name>``, the form used in logs, metadata and the index."""
        if raw == OWNER_UFM:
            return Owner(OWNER_UFM)
        prefix = OWNER_PLUGIN + ":"
        if not isinstance(raw, str) or not raw.startswith(prefix):
            self._errors.append(
                f"{ctx}: must be '{OWNER_UFM}' or '{OWNER_PLUGIN}:<name>', got {raw!r}"
            )
            return None
        name = self._name(raw[len(prefix) :], "name", ctx)
        return Owner(OWNER_PLUGIN, name) if name else None

    # --- exports ---------------------------------------------------------

    def _exports(
        self, raw: Any, deployment_id: Optional[str], owner: Optional[Owner]
    ) -> list[Export]:
        exports: list[Export] = []
        names: set[str] = set()
        for index, item in enumerate(self._list(raw, "exports")):
            ctx = f"exports[{index}]"
            if not isinstance(item, dict):
                self._errors.append(f"{ctx}: must be a mapping, got {type(item).__name__}")
                continue
            name = self._name(item.get("name"), "name", ctx)
            if name:
                ctx = f"export {name!r}"
                if name == RESERVED_EXPORT_NAME:
                    self._errors.append(f"{ctx}: the name '{RESERVED_EXPORT_NAME}' is reserved")
                if name in names:
                    self._errors.append(f"{ctx}: duplicate export name")
                names.add(name)
            export = self._export(item, name, ctx, deployment_id, owner)
            if export is not None:
                exports.append(export)
        return exports

    def _export(
        self,
        raw: dict[str, Any],
        name: Optional[str],
        ctx: str,
        deployment_id: Optional[str],
        owner: Optional[Owner],
    ) -> Optional[Export]:
        if "source" in raw:
            if "root" in raw or "members" in raw:
                self._errors.append(
                    f"{ctx}: 'source' (short form) cannot be combined with 'root' or 'members'"
                )
                return None
            self._unknown_fields(raw, _EXPORT_SHORT_FIELDS, ctx)
            root, member_docs = self._expand_short_form(raw, ctx)
        else:
            self._unknown_fields(raw, _EXPORT_FIELDS, ctx)
            root = self._abs_path(raw.get("root"), "root", ctx)
            member_docs = self._list(raw.get("members"), f"{ctx}: members", required=True)
        shared_root = self._shared_root(raw.get("sharedRoot"), root, owner, ctx)

        members = []
        for index, item in enumerate(member_docs):
            member = self._member(item, f"{ctx}: members[{index}]", root)
            if member is not None:
                members.append(member)
        if not (name and root and shared_root and deployment_id and owner and members):
            return None
        return Export(
            name=name,
            root=root,
            shared_root=shared_root,
            key_prefix=keys.export_prefix(deployment_id, owner.label, name),
            members=tuple(members),
        )

    def _expand_short_form(self, raw: dict[str, Any], ctx: str) -> tuple[Optional[str], list]:
        """``source`` + ``handler`` on the export itself mean one member.

        For a directory the export root is ``source``; for a file it is the
        file's parent directory.
        """
        source = self._abs_path(raw.get("source"), "source", ctx)
        if source is None:
            return None, []
        member = {f: raw[f] for f in _MEMBER_FIELDS if f in raw}
        if raw.get("handler") == Handler.DIRECTORY.value:
            member["path"] = "."
            return source, [member]
        member["path"] = os.path.basename(source)
        return os.path.dirname(source), [member]

    def _shared_root(
        self, raw: Any, root: Optional[str], owner: Optional[Owner], ctx: str
    ) -> Optional[str]:
        if raw is not None:
            shared = self._abs_path(raw, "sharedRoot", ctx)
            if shared is not None and not _inside(SHARED_FILES_ROOT, shared):
                self._errors.append(
                    f"{ctx}: 'sharedRoot' {shared!r} is outside {SHARED_FILES_ROOT}"
                )
                return None
            return shared
        if root is None or owner is None:
            return None
        if _inside(SHARED_FILES_ROOT, root):
            return root
        if owner.type == OWNER_PLUGIN:
            for local_root, kind in PLUGIN_LOCAL_ROOTS:
                if _inside(local_root, root):
                    rest = os.path.relpath(root, local_root)
                    return os.path.normpath(
                        os.path.join(SHARED_FILES_ROOT, kind, "plugins", owner.name, rest)
                    )
        allowed = [SHARED_FILES_ROOT]
        if owner.type == OWNER_PLUGIN:
            allowed += [local_root for local_root, _kind in PLUGIN_LOCAL_ROOTS]
        self._errors.append(
            f"{ctx}: 'root' {root!r} is outside {', '.join(allowed)}; "
            f"set 'sharedRoot' to the path under {SHARED_FILES_ROOT} that it stands for"
        )
        return None

    def _member(self, raw: Any, ctx: str, root: Optional[str]) -> Optional[Member]:
        if not self._mapping(raw, _MEMBER_FIELDS, ctx):
            return None
        before = len(self._errors)
        path = self._member_path(raw.get("path"), ctx)
        if path is not None:
            ctx = f"{ctx} ({path})"
        handler = self._collect(lambda: _coerce_enum(Handler, raw.get("handler"), "handler", ctx))
        baseline = self._collect(
            lambda: _coerce_enum(
                Baseline, raw.get("baseline", Baseline.SKIP.value), "baseline", ctx
            )
        )
        rate_limit_ms = self._collect(
            lambda: _coerce_positive_int(raw.get("rateLimitMs", 100), "rateLimitMs", ctx)
        )
        poll_interval_ms = self._collect(
            lambda: _coerce_positive_int(raw.get("pollIntervalMs", 200), "pollIntervalMs", ctx)
        )
        recursive = self._collect(
            lambda: _coerce_bool(raw.get("recursive", False), "recursive", ctx)
        )
        snapshot_method = self._optional_str(raw.get("snapshotMethod"), "snapshotMethod", ctx)
        baseline_path = self._optional_str(raw.get("baselinePath"), "baselinePath", ctx)
        if baseline is Baseline.IMAGE and not baseline_path:
            self._errors.append(f"{ctx}: baseline 'image' requires 'baselinePath'")
        if baseline_path and baseline is not None and baseline is not Baseline.IMAGE:
            self._errors.append(f"{ctx}: 'baselinePath' is only valid with baseline 'image'")
        key = self._member_key(raw.get("key"), path, handler, ctx)
        legacy_key = self._legacy_key(raw.get("legacyKey"), ctx)
        if handler is not None and handler is not Handler.DIRECTORY and path == ".":
            self._errors.append(
                f"{ctx}: path '.' is the export root and needs the directory handler"
            )
        if len(self._errors) > before or root is None:
            return None
        return Member(
            path=path,
            handler=handler,
            key=key,
            recursive=recursive,
            rate_limit_ms=rate_limit_ms,
            poll_interval_ms=poll_interval_ms,
            snapshot_method=snapshot_method,
            baseline=baseline,
            baseline_path=baseline_path,
            legacy_key=legacy_key,
        )

    def _legacy_key(self, raw: Any, ctx: str) -> Optional[str]:
        """Key of this path in the ``entries`` classifier that the install used before.

        It must lie outside the state-sharing layout: a key under an owner
        prefix belongs to that owner and is not something to migrate from.
        """
        if raw is None:
            return None
        if not isinstance(raw, str) or not raw:
            self._errors.append(f"{ctx}: 'legacyKey' must be a non-empty string")
            return None
        if keys.scope_of(raw) is not None:
            self._errors.append(
                f"{ctx}: 'legacyKey' {raw!r} is a state-sharing key; it must be the key "
                f"of an 'entries' classifier"
            )
            return None
        return raw

    def _member_path(self, raw: Any, ctx: str) -> Optional[str]:
        if not raw or not isinstance(raw, str):
            self._errors.append(f"{ctx}: missing a non-empty string 'path'")
            return None
        if os.path.isabs(raw):
            self._errors.append(f"{ctx}: 'path' {raw!r} must be relative to the export root")
            return None
        path = os.path.normpath(raw)
        if path == os.pardir or path.startswith(os.pardir + os.sep):
            self._errors.append(f"{ctx}: 'path' {raw!r} leaves the export root")
            return None
        return path

    def _member_key(
        self, raw: Any, path: Optional[str], handler: Optional[Handler], ctx: str
    ) -> Optional[str]:
        """Key under the export prefix; defaults to the member's path.

        A directory's key is the prefix of its children's keys, so by default a
        child's key is its path relative to the export root, which is also how
        the export manifest names it.
        """
        is_directory = handler is Handler.DIRECTORY
        if raw is None:
            if path is None:
                return None
            if not is_directory:
                return path
            return "" if path == "." else path + "/"
        if not isinstance(raw, str) or (not raw and not is_directory):
            self._errors.append(f"{ctx}: 'key' must be a non-empty string")
            return None
        return raw

    # --- imports ---------------------------------------------------------

    def _view_roots(self, raw: Any) -> list[str]:
        roots = []
        for item in raw:
            root = self._abs_path(item, "view root", VIEW_ROOTS_ENV)
            if root is not None:
                roots.append(root)
        return roots

    def _imports(self, raw: Any, owner: Optional[Owner], view_roots: list[str]) -> list[Import]:
        imports: list[Import] = []
        names: set[str] = set()
        for index, item in enumerate(self._list(raw, "imports")):
            ctx = f"imports[{index}]"
            if not isinstance(item, dict):
                self._errors.append(f"{ctx}: must be a mapping, got {type(item).__name__}")
                continue
            name = self._name(item.get("name"), "name", ctx)
            if name:
                ctx = f"import {name!r}"
                if name in names:
                    self._errors.append(f"{ctx}: duplicate import name")
                names.add(name)
            imported = self._import(item, name, ctx, owner, view_roots)
            if imported is None:
                continue
            for other in imports:
                if _paths_overlap(imported.destination, other.destination):
                    self._errors.append(
                        f"{ctx}: destination {imported.destination!r} overlaps the destination "
                        f"{other.destination!r} of import {other.name!r}"
                    )
            imports.append(imported)
        return imports

    def _import(
        self,
        raw: dict[str, Any],
        name: Optional[str],
        ctx: str,
        owner: Optional[Owner],
        view_roots: list[str],
    ) -> Optional[Import]:
        before = len(self._errors)
        self._unknown_fields(raw, _IMPORT_FIELDS, ctx, _IMPORT_HINTS)
        source_owner, export = self._source(raw.get("from"), ctx)
        if source_owner is not None and owner is not None and source_owner == owner:
            self._errors.append(
                f"{ctx}: an import cannot refer to the classifier's own owner ({owner.label})"
            )
        if export == RESERVED_EXPORT_NAME:
            # No owner can publish an export with this name, so the import
            # could never be satisfied.
            self._errors.append(
                f"{ctx}: 'from' cannot name the reserved export '{RESERVED_EXPORT_NAME}'"
            )
        destination = self._abs_path(raw.get("destination"), "destination", ctx)
        if destination is not None and not any(_inside(r, destination) for r in view_roots):
            self._errors.append(
                f"{ctx}: destination {destination!r} is not inside any view root "
                f"({VIEW_ROOTS_ENV}: {os.pathsep.join(view_roots) or 'not set'})"
            )
        elif destination is not None:
            problem = view_layout_problem(destination, view_roots)
            if problem:
                self._errors.append(f"{ctx}: {problem}")
        include = self._include(raw.get("include"), ctx)
        required = self._collect(lambda: _coerce_bool(raw.get("required", False), "required", ctx))
        file_mode = self._file_mode(raw.get("fileMode"), ctx)
        notify = self._notify(raw.get("notify", {}), f"{ctx}: notify")
        if len(self._errors) > before or name is None:
            return None
        return Import(
            name=name,
            owner=source_owner,
            export=export,
            destination=destination,
            include=tuple(include),
            required=required,
            file_mode=file_mode,
            notify=notify,
        )

    def _source(self, raw: Any, ctx: str) -> tuple[Optional[Owner], Optional[str]]:
        """The export an import reads: ``<owner>/<export>``, as ``index show`` prints it."""
        if not isinstance(raw, str) or raw.count("/") != 1:
            self._errors.append(
                f"{ctx}: 'from' must be '<owner>/<export>', such as 'ufm/opensm' "
                f"or 'plugin:ndt/config'; got {raw!r}"
            )
            return None, None
        owner, export = raw.split("/")
        return self._owner(owner, f"{ctx}: 'from' owner"), self._name(export, "export", ctx)

    def _include(self, raw: Any, ctx: str) -> list[str]:
        patterns = []
        for item in self._list(raw, f"{ctx}: include"):
            if not item or not isinstance(item, str):
                self._errors.append(f"{ctx}: an 'include' pattern must be a non-empty string")
            elif os.path.isabs(item) or os.pardir in item.split(os.sep):
                self._errors.append(
                    f"{ctx}: 'include' pattern {item!r} must be relative to the export root "
                    f"and must not contain '..'"
                )
            else:
                patterns.append(item)
        return patterns

    def _file_mode(self, raw: Any, ctx: str) -> Optional[int]:
        if raw is None:
            return None
        # A number is refused: YAML reads 0644 as octal (420) but 644 as the
        # decimal 644, which is the mode 1204, and the two cannot be told apart
        # after parsing. Only the digits as text are unambiguous.
        if not isinstance(raw, str) or not _FILE_MODE_RE.fullmatch(raw):
            self._errors.append(
                f"{ctx}: 'fileMode' must be a quoted octal string of 3 or 4 digits, "
                f'such as "0644"; got {raw!r}'
            )
            return None
        return int(raw, 8)

    def _notify(self, raw: Any, ctx: str) -> Notify:
        if not self._mapping(raw, _NOTIFY_FIELDS, ctx):
            return Notify()
        enabled = self._collect(lambda: _coerce_bool(raw.get("enabled", False), "enabled", ctx))
        method = raw.get("method", "POST")
        if method not in NOTIFY_METHODS:
            self._errors.append(
                f"{ctx}: 'method' {method!r} is not allowed (allowed: {', '.join(NOTIFY_METHODS)})"
            )
        url = raw.get("url")
        if url is None:
            if enabled:
                self._errors.append(f"{ctx}: 'url' is required when the hook is enabled")
        elif not _is_loopback_url(url):
            self._errors.append(
                f"{ctx}: 'url' must be http://127.0.0.1:<port> or http://localhost:<port>"
            )
        events = self._list(
            raw.get("events", list(NOTIFY_EVENTS)), f"{ctx}: events", required=bool(enabled)
        )
        for event in events:
            if event not in NOTIFY_EVENTS:
                self._errors.append(
                    f"{ctx}: event {event!r} is not allowed (allowed: {', '.join(NOTIFY_EVENTS)})"
                )
        policy = raw.get("failurePolicy", "report")
        if policy not in NOTIFY_FAILURE_POLICIES:
            self._errors.append(
                f"{ctx}: 'failurePolicy' {policy!r} is not allowed "
                f"(allowed: {', '.join(NOTIFY_FAILURE_POLICIES)})"
            )

        def bounded(field_name: str, default: int, maximum: int) -> int:
            value = _coerce_positive_int(raw.get(field_name, default), field_name, ctx)
            if value > maximum:
                raise ClassifierError(f"{ctx}: '{field_name}' must be <= {maximum}")
            return value

        return Notify(
            enabled=bool(enabled),
            method=method,
            url=url,
            events=tuple(e for e in events if isinstance(e, str)),
            notify_on_initial_sync=bool(
                self._collect(
                    lambda: _coerce_bool(
                        raw.get("notifyOnInitialSync", False), "notifyOnInitialSync", ctx
                    )
                )
            ),
            debounce_milliseconds=self._collect(
                lambda: bounded("debounceMilliseconds", 500, 60000)
            ),
            timeout_seconds=self._collect(lambda: bounded("timeoutSeconds", 5, 60)),
            failure_policy=policy,
        )

    def _check_export_import_overlap(self, exports: list[Export], imports: list[Import]) -> None:
        """One local path cannot be both published and an imported view."""
        for imported in imports:
            for export in exports:
                for member in export.members:
                    local = export.local_path(member)
                    if _paths_overlap(local, imported.destination):
                        self._errors.append(
                            f"import {imported.name!r}: destination {imported.destination!r} "
                            f"overlaps {local!r}, which export {export.name!r} publishes"
                        )

    # --- small helpers ---------------------------------------------------

    def _collect(self, call: Callable[[], Any]) -> Any:
        """Run a check that raises ClassifierError and keep its message."""
        try:
            return call()
        except ClassifierError as exc:
            self._errors.append(str(exc))
            return None

    def _unknown_fields(
        self,
        raw: dict[str, Any],
        allowed: tuple[str, ...],
        ctx: str,
        hints: Optional[dict[str, str]] = None,
    ) -> None:
        for name in raw:
            if name in allowed or (isinstance(name, str) and name.startswith("x-")):
                continue
            if hints and name in hints:
                message = f"{ctx}: {hints[name]}"
                if message not in self._errors:
                    self._errors.append(message)
                continue
            self._errors.append(
                f"{ctx}: unknown field {name!r} (a field for notes must start with 'x-')"
            )

    def _mapping(self, raw: Any, allowed: tuple[str, ...], ctx: str) -> bool:
        if not isinstance(raw, dict):
            self._errors.append(f"{ctx}: must be a mapping, got {type(raw).__name__}")
            return False
        self._unknown_fields(raw, allowed, ctx)
        return True

    def _list(self, raw: Any, ctx: str, required: bool = False) -> list:
        if raw is None and not required:
            return []
        if not isinstance(raw, list) or (required and not raw):
            kind = "a non-empty list" if required else "a list"
            self._errors.append(f"{ctx}: must be {kind}")
            return []
        return raw

    def _is_list_or_absent(self, *fields: str) -> bool:
        """False when a field has the wrong type, which was already reported."""
        return all(self._doc.get(f) is None or isinstance(self._doc.get(f), list) for f in fields)

    def _name(self, raw: Any, field_name: str, ctx: str) -> Optional[str]:
        if not isinstance(raw, str) or not _NAME_RE.fullmatch(raw):
            self._errors.append(
                f"{ctx}: '{field_name}' must be {_NAME_RULE}, "
                f"starting and ending with a letter or digit; got {raw!r}"
            )
            return None
        return raw

    def _abs_path(self, raw: Any, field_name: str, ctx: str) -> Optional[str]:
        if not raw or not isinstance(raw, str):
            self._errors.append(f"{ctx}: missing a non-empty string '{field_name}'")
            return None
        if not os.path.isabs(raw):
            self._errors.append(f"{ctx}: '{field_name}' {raw!r} must be an absolute path")
            return None
        return os.path.normpath(raw)

    def _optional_str(self, raw: Any, field_name: str, ctx: str) -> Optional[str]:
        if raw is not None and (not raw or not isinstance(raw, str)):
            self._errors.append(f"{ctx}: '{field_name}' must be a non-empty string")
            return None
        return raw
