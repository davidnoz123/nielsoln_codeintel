#!/usr/bin/env python3
"""
codeintel.py — Code Intelligence DB

Single-file, standard-library-only implementation.

Usage:
    python codeintel.py scan <path>   — scan a file or directory tree
    python codeintel.py map           — show current entity map
    python codeintel.py find <name>   — find entities by name
    python codeintel.py stale         — list files modified since last scan

Versions
--------
Three distinct versions exist and must not be conflated:

* SCANNER_VERSION       — this program's version.
* SCHEMA_BASE_VERSION   — the version of the embedded SCHEMA_SQL below.
* effective schema      — the schema actually present in a given database,
                          derived from the applied rows of its migration
                          ledger (schema_migration).  Never a constant; always
                          read from the database.  See CodeIndexDb.migration_state().

`status` reports all three.

Database location
-----------------
Each repository owns its own database at:

    <repo-root>/.codeintel/codeintel.sqlite

The repo root of a *scan target* determines the database — not the caller's
current working directory.  Commands with no repository target (status, find,
orient, drifts, stale, …) anchor on the repo root enclosing the cwd.  An
explicit --db_path overrides both and is used exactly as given.

Cross-repository queries are served by CodeIntelDbUnionConnection, which opens
several repository-local databases read-only.  Scanning never consolidates
repositories into one shared database.
"""

import ast
import csv
import datetime
import hashlib
import inspect
import json
import os
import re
import sqlite3
import subprocess
import sys
import typing
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

# ---------------------------------------------------------------------------
# Version constants
# ---------------------------------------------------------------------------

# This program's version.
SCANNER_VERSION = "codeintel 1.11.0"

# The version of the *extraction behaviour* — bumped ONLY when the facts the
# extractors produce change (the AST walk, the SQL state machine, hashing).
#
# This is deliberately not SCANNER_VERSION.  An index is a pure function of
# (source at a commit, extraction behaviour), so this constant is a cache key:
# it decides whether an index built elsewhere can be reused rather than rebuilt.
# SCANNER_VERSION is far too coarse for that job — a CLI flag or a docstring fix
# would invalidate the entire shared cache for no reason.  A change to the AST
# walk must invalidate it; a change to help text must not.
# 2.0.0 — the scanner now indexes only git-TRACKED files (previously it walked the
#         filesystem).  This changes which entities exist in an index, so every
#         cached fragment built by an earlier extractor must be rebuilt.  That is
#         precisely the job this constant exists to do.
EXTRACTOR_VERSION = "2.2.0"

# The version of the embedded SCHEMA_SQL below — the schema a brand-new
# database starts from, before any migration in codeintel_migrations.tsv is
# applied.  This is NOT the schema version of any given database: migrations
# carry a database forward from here.  For the version a database actually has,
# read its migration ledger (CodeIndexDb.migration_state()['effective_version']).
SCHEMA_BASE_VERSION = "1.3.0"

# A repository's database lives at <repo-root>/.codeintel/codeintel.sqlite.
# There is deliberately no module-level "default DB path" constant: any such
# constant is relative, and a relative path silently means "relative to the
# cwd", which is the bug this design exists to prevent.  Always resolve through
# _resolve_db_path() / _default_db_path_for_target(), which anchor on a repo root.
DB_DIR_NAME = ".codeintel"
DB_FILE_NAME = "codeintel.sqlite"

# Qualified names approved during bootstrap — the minimal hard-coded seed.
# Once bootstrapped, these functions obey the same hash-freshness rules as
# every other approved TextCallable.
BOOTSTRAP_TEXT_CALLABLE_QNAMES: frozenset = frozenset({
    "codeintel.text_callable_candidates",
    "codeintel.text_callables",
    "codeintel.approve_text_callable",
    "codeintel.reject_text_callable",
    "codeintel.text_callable_help_json",
})

# ---------------------------------------------------------------------------
# Embedded schema — v1.2.0 / v1.3.0
# Note: entity_location.detection_method has NO DEFAULT.
# Every extractor must supply the value explicitly.
# ---------------------------------------------------------------------------

SCHEMA_SQL = """\
PRAGMA foreign_keys = ON;

-- ---------------------------------------------------------------------------
-- Self-description / migration metadata
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- ---------------------------------------------------------------------------
-- Design / meta layer
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS meta_glossary_term (
    id                   INTEGER PRIMARY KEY,
    term                 TEXT NOT NULL UNIQUE,
    layer                TEXT NOT NULL,
    concise_meaning      TEXT NOT NULL,
    minimal_members_now  TEXT NOT NULL DEFAULT '[]',
    future_bucket        TEXT NOT NULL DEFAULT '[]',
    v1_status            TEXT NOT NULL DEFAULT 'keep',
    notes                TEXT
);

CREATE TABLE IF NOT EXISTS meta_relationship_type (
    id               INTEGER PRIMARY KEY,
    name             TEXT NOT NULL UNIQUE,
    concise_meaning  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS meta_glossary_relationship (
    id                    INTEGER PRIMARY KEY,
    subject_term_id       INTEGER NOT NULL REFERENCES meta_glossary_term(id) ON DELETE CASCADE,
    relationship_type_id  INTEGER NOT NULL REFERENCES meta_relationship_type(id),
    object_term_id        INTEGER NOT NULL REFERENCES meta_glossary_term(id) ON DELETE CASCADE,
    cardinality           TEXT NOT NULL,
    v1_status             TEXT NOT NULL DEFAULT 'keep',
    meaning               TEXT NOT NULL,
    notes                 TEXT,
    UNIQUE(subject_term_id, relationship_type_id, object_term_id, cardinality)
);

CREATE TABLE IF NOT EXISTS meta_design_bucket (
    id         INTEGER PRIMARY KEY,
    subject    TEXT NOT NULL,
    idea_kind  TEXT NOT NULL,
    idea_text  TEXT NOT NULL,
    status     TEXT NOT NULL DEFAULT 'open',
    created_at TEXT NOT NULL
);

-- ---------------------------------------------------------------------------
-- Core implementation layer
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS git_repo (
    id        INTEGER PRIMARY KEY,
    repo_slug TEXT NOT NULL,
    root_path TEXT NOT NULL,
    UNIQUE(root_path)
);

CREATE TABLE IF NOT EXISTS git_branch (
    id          INTEGER PRIMARY KEY,
    repo_id     INTEGER NOT NULL REFERENCES git_repo(id) ON DELETE CASCADE,
    branch_name TEXT NOT NULL,
    UNIQUE(repo_id, branch_name)
);

CREATE TABLE IF NOT EXISTS branch_artifact (
    id            INTEGER PRIMARY KEY,
    branch_id     INTEGER NOT NULL REFERENCES git_branch(id) ON DELETE CASCADE,
    artifact_kind TEXT NOT NULL,
    local_path    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS scan_run (
    id                INTEGER PRIMARY KEY,
    branch_id         INTEGER NOT NULL REFERENCES git_branch(id) ON DELETE CASCADE,
    started_at        TEXT NOT NULL,
    finished_at       TEXT,
    scanner_version   TEXT NOT NULL,
    files_scanned     INTEGER NOT NULL DEFAULT 0,
    entities_observed INTEGER NOT NULL DEFAULT 0,
    drifts_detected   INTEGER NOT NULL DEFAULT 0,
    status            TEXT NOT NULL DEFAULT 'running'
        CHECK (status IN ('running', 'complete', 'failed'))
);

CREATE TABLE IF NOT EXISTS source_file (
    id               INTEGER PRIMARY KEY,
    branch_id        INTEGER NOT NULL REFERENCES git_branch(id) ON DELETE CASCADE,
    file_path        TEXT NOT NULL,
    file_hash        TEXT NOT NULL,
    language         TEXT NOT NULL DEFAULT 'python',
    last_scan_run_id INTEGER REFERENCES scan_run(id),
    UNIQUE(branch_id, file_path)
);

CREATE TABLE IF NOT EXISTS code_entity (
    id               INTEGER PRIMARY KEY,
    branch_id        INTEGER NOT NULL REFERENCES git_branch(id) ON DELETE CASCADE,
    parent_entity_id INTEGER REFERENCES code_entity(id) ON DELETE CASCADE,
    entity_type      TEXT NOT NULL,
    name             TEXT NOT NULL,
    qualified_name   TEXT NOT NULL,
    lifecycle_status TEXT NOT NULL DEFAULT 'active'
        CHECK (lifecycle_status IN ('active', 'removed')),
    UNIQUE(branch_id, qualified_name)
);

CREATE TABLE IF NOT EXISTS entity_location (
    id               INTEGER PRIMARY KEY,
    entity_id        INTEGER NOT NULL REFERENCES code_entity(id) ON DELETE CASCADE,
    source_file_id   INTEGER NOT NULL REFERENCES source_file(id) ON DELETE CASCADE,
    scan_run_id      INTEGER REFERENCES scan_run(id),
    start_line       INTEGER NOT NULL,
    end_line         INTEGER NOT NULL,
    detection_method TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS entity_text (
    id        INTEGER PRIMARY KEY,
    entity_id INTEGER NOT NULL REFERENCES code_entity(id) ON DELETE CASCADE,
    text_kind TEXT NOT NULL,
    text_body TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS entity_hash (
    id          INTEGER PRIMARY KEY,
    entity_id   INTEGER NOT NULL REFERENCES code_entity(id) ON DELETE CASCADE,
    scan_run_id INTEGER REFERENCES scan_run(id),
    hash_kind   TEXT NOT NULL,
    hash_value  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS drift_event (
    id          INTEGER PRIMARY KEY,
    entity_id   INTEGER NOT NULL REFERENCES code_entity(id) ON DELETE CASCADE,
    scan_run_id INTEGER REFERENCES scan_run(id),
    drift_kind  TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'open'
        CHECK (status IN ('open', 'acknowledged', 'ignored')),
    old_hash    TEXT,
    new_hash    TEXT,
    acknowledged_at TEXT,
    acknowledged_by TEXT,
    acknowledgement_note TEXT,
    resolution_kind TEXT
);

-- ---------------------------------------------------------------------------
-- Per-scan observation uniqueness + query-path indexes
-- ---------------------------------------------------------------------------

CREATE UNIQUE INDEX IF NOT EXISTS ux_entity_location_entity_scan
    ON entity_location(entity_id, scan_run_id);

CREATE UNIQUE INDEX IF NOT EXISTS ux_entity_hash_entity_scan_kind
    ON entity_hash(entity_id, scan_run_id, hash_kind);

CREATE INDEX IF NOT EXISTS ix_source_file_branch_path
    ON source_file(branch_id, file_path);

CREATE INDEX IF NOT EXISTS ix_entity_location_source_scan
    ON entity_location(source_file_id, scan_run_id);

CREATE INDEX IF NOT EXISTS ix_entity_location_entity_scan
    ON entity_location(entity_id, scan_run_id);

CREATE INDEX IF NOT EXISTS ix_entity_hash_entity_kind_scan
    ON entity_hash(entity_id, hash_kind, scan_run_id);

CREATE INDEX IF NOT EXISTS ix_drift_event_open
    ON drift_event(entity_id, status)
    WHERE status = 'open';

CREATE INDEX IF NOT EXISTS ix_scan_run_branch_status
    ON scan_run(branch_id, status, started_at);

-- ---------------------------------------------------------------------------
-- Read views
-- ---------------------------------------------------------------------------

CREATE VIEW IF NOT EXISTS v_entity_current AS
SELECT
    e.id               AS entity_id,
    e.branch_id,
    e.parent_entity_id,
    e.qualified_name,
    e.entity_type,
    e.name,
    e.lifecycle_status,
    sf.file_path,
    sf.language,
    el.start_line,
    el.end_line,
    el.detection_method,
    el.scan_run_id     AS located_in_scan
FROM code_entity e
LEFT JOIN entity_location el
    ON el.id = (
        SELECT el2.id
        FROM entity_location el2
        WHERE el2.entity_id = e.id
        ORDER BY el2.scan_run_id DESC, el2.id DESC
        LIMIT 1
    )
LEFT JOIN source_file sf
    ON sf.id = el.source_file_id
WHERE e.lifecycle_status = 'active';

CREATE VIEW IF NOT EXISTS v_open_drifts AS
SELECT
    de.id          AS drift_event_id,
    de.scan_run_id,
    e.qualified_name,
    e.entity_type,
    e.lifecycle_status,
    sf.file_path,
    el.start_line,
    de.drift_kind,
    de.old_hash,
    de.new_hash,
    de.status
FROM drift_event de
JOIN code_entity e
    ON e.id = de.entity_id
LEFT JOIN entity_location el
    ON el.id = (
        SELECT el2.id
        FROM entity_location el2
        WHERE el2.entity_id = e.id
        ORDER BY el2.scan_run_id DESC, el2.id DESC
        LIMIT 1
    )
LEFT JOIN source_file sf
    ON sf.id = el.source_file_id
WHERE de.status = 'open';

-- ---------------------------------------------------------------------------
-- Call observations
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS call_observation (
    id               INTEGER PRIMARY KEY,
    caller_entity_id INTEGER NOT NULL REFERENCES code_entity(id) ON DELETE CASCADE,
    source_file_id   INTEGER NOT NULL REFERENCES source_file(id) ON DELETE CASCADE,
    scan_run_id      INTEGER REFERENCES scan_run(id),
    call_text        TEXT NOT NULL,
    call_kind        TEXT NOT NULL,
    start_line       INTEGER NOT NULL,
    end_line         INTEGER NOT NULL,
    confidence       TEXT NOT NULL DEFAULT 'observed'
);

CREATE INDEX IF NOT EXISTS ix_call_observation_caller_scan
    ON call_observation(caller_entity_id, scan_run_id);

CREATE INDEX IF NOT EXISTS ix_call_observation_call_text
    ON call_observation(call_text);

CREATE INDEX IF NOT EXISTS ix_call_observation_source_scan
    ON call_observation(source_file_id, scan_run_id);

CREATE VIEW IF NOT EXISTS v_call_observation AS
SELECT
    co.id AS call_observation_id,
    co.scan_run_id,
    caller.qualified_name AS caller_qualified_name,
    caller.entity_type   AS caller_entity_type,
    sf.file_path,
    co.call_text,
    co.call_kind,
    co.start_line,
    co.end_line,
    co.confidence
FROM call_observation co
JOIN code_entity caller ON caller.id = co.caller_entity_id
JOIN source_file sf     ON sf.id = co.source_file_id;

CREATE VIEW IF NOT EXISTS v_call_observation_current AS
SELECT
    co.id AS call_observation_id,
    co.scan_run_id,
    caller.qualified_name AS caller_qualified_name,
    caller.entity_type   AS caller_entity_type,
    sf.file_path,
    co.call_text,
    co.call_kind,
    co.start_line,
    co.end_line,
    co.confidence
FROM call_observation co
JOIN code_entity caller ON caller.id = co.caller_entity_id
JOIN source_file sf     ON sf.id = co.source_file_id
WHERE caller.lifecycle_status = 'active'
  AND co.scan_run_id = (
      SELECT el2.scan_run_id
      FROM entity_location el2
      WHERE el2.entity_id = co.caller_entity_id
      ORDER BY el2.scan_run_id DESC, el2.id DESC
      LIMIT 1
  );

-- ---------------------------------------------------------------------------
-- Symbol observations (external/interface coupling only)
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS symbol_observation (
    id              INTEGER PRIMARY KEY,
    owner_entity_id INTEGER NOT NULL REFERENCES code_entity(id) ON DELETE CASCADE,
    source_file_id  INTEGER NOT NULL REFERENCES source_file(id) ON DELETE CASCADE,
    scan_run_id     INTEGER REFERENCES scan_run(id),
    symbol_name     TEXT NOT NULL,
    access_kind     TEXT NOT NULL,
    scope_hint      TEXT NOT NULL DEFAULT 'unknown',
    start_line      INTEGER NOT NULL,
    end_line        INTEGER NOT NULL,
    confidence      TEXT NOT NULL DEFAULT 'observed'
);

CREATE INDEX IF NOT EXISTS ix_symbol_observation_owner_scan
    ON symbol_observation(owner_entity_id, scan_run_id);

CREATE INDEX IF NOT EXISTS ix_symbol_observation_symbol
    ON symbol_observation(symbol_name);

CREATE INDEX IF NOT EXISTS ix_symbol_observation_source_scan
    ON symbol_observation(source_file_id, scan_run_id);

CREATE VIEW IF NOT EXISTS v_symbol_observation AS
SELECT
    so.id AS symbol_observation_id,
    so.scan_run_id,
    owner.qualified_name AS owner_qualified_name,
    owner.entity_type   AS owner_entity_type,
    sf.file_path,
    so.symbol_name,
    so.access_kind,
    so.scope_hint,
    so.start_line,
    so.end_line,
    so.confidence
FROM symbol_observation so
JOIN code_entity owner ON owner.id = so.owner_entity_id
JOIN source_file sf    ON sf.id = so.source_file_id;

CREATE VIEW IF NOT EXISTS v_symbol_observation_current AS
SELECT
    so.id AS symbol_observation_id,
    so.scan_run_id,
    owner.qualified_name AS owner_qualified_name,
    owner.entity_type   AS owner_entity_type,
    sf.file_path,
    so.symbol_name,
    so.access_kind,
    so.scope_hint,
    so.start_line,
    so.end_line,
    so.confidence
FROM symbol_observation so
JOIN code_entity owner ON owner.id = so.owner_entity_id
JOIN source_file sf    ON sf.id = so.source_file_id
WHERE owner.lifecycle_status = 'active'
  AND so.scan_run_id = (
      SELECT el2.scan_run_id
      FROM entity_location el2
      WHERE el2.entity_id = so.owner_entity_id
      ORDER BY el2.scan_run_id DESC, el2.id DESC
      LIMIT 1
  );
"""

# ---------------------------------------------------------------------------
# SQL constraint-starter keywords — disqualify a line from being a column def
# ---------------------------------------------------------------------------

_SQL_CONSTRAINT_STARTERS = frozenset(
    {"PRIMARY", "UNIQUE", "FOREIGN", "CHECK", "CONSTRAINT"}
)

# ---------------------------------------------------------------------------
# SQL identifier validation — used by SchemaMigrator
# ---------------------------------------------------------------------------

_SQL_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _validate_sql_identifier(name: str, label: str) -> None:
    """Raise MigrationError if name is not a simple SQLite identifier."""
    if not _SQL_IDENTIFIER_RE.match(name):
        raise MigrationError(f"invalid {label}: {name!r}")

# ---------------------------------------------------------------------------
# Utility helpers
# ---------------------------------------------------------------------------


def _utcnow() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _hash_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _hash_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _find_git_root(start: Path) -> Optional[Path]:
    current = start.resolve()
    while True:
        if (current / ".git").exists():
            return current
        parent = current.parent
        if parent == current:
            return None
        current = parent


def _get_branch_name(git_root: Path) -> str:
    head = git_root / ".git" / "HEAD"
    try:
        content = head.read_text(encoding="utf-8").strip()
        if content.startswith("ref: refs/heads/"):
            return content[len("ref: refs/heads/"):]
        return content[:8] if len(content) >= 8 else content
    except OSError:
        return "main"


def _get_git_provenance(root: Path) -> Tuple[str, str]:
    """
    Return (commit_sha, tree_state) for a repository root.

    tree_state is one of:
      'clean'   — the working tree matches HEAD; this index is reproducible from
                  commit_sha alone, and may therefore be published to a shared cache.
      'dirty'   — the tree has uncommitted changes.  The index is perfectly valid
                  locally, but it is NOT reproducible from commit_sha, so its cache
                  key would be a lie.  It must never be published.
      'unknown' — not a git repo, or git is unavailable.

    commit_sha is '' when there is no commit to name.

    Uses the git binary (via stdlib subprocess) rather than parsing .git by hand:
    packed refs, worktrees, and submodules make hand-parsing fragile, and dirtiness
    cannot be determined from .git/HEAD at all.  Falls back to reading .git/HEAD
    when git is absent, in which case dirtiness is honestly reported as unknown.
    """
    def _git(*args: str) -> Optional[str]:
        try:
            out = subprocess.run(
                ["git", "-C", str(root), *args],
                capture_output=True, text=True, timeout=30,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if out.returncode != 0:
            return None
        return out.stdout.strip()

    sha = _git("rev-parse", "HEAD")
    if sha is None:
        # No git binary (or not a repo).  Fall back to reading HEAD directly: a
        # detached HEAD stores the sha inline.  Dirtiness stays unknown — better
        # to say so than to guess.
        head = root / ".git" / "HEAD"
        try:
            content = head.read_text(encoding="utf-8").strip()
        except OSError:
            return "", "unknown"
        if content and not content.startswith("ref:"):
            return content, "unknown"
        return "", "unknown"

    # Untracked files are deliberately EXCLUDED from this judgement
    # (--untracked-files=no).
    #
    # tree_state answers exactly one question: "is what we indexed reproducible
    # from commit_sha?"  Since only TRACKED files are indexed (see
    # _git_tracked_files), an untracked file cannot affect the index and therefore
    # cannot affect its reproducibility.  A stray scratch script in the working
    # directory says nothing about whether the code is reproducible.
    #
    # This also removes the need to special-case our own .codeintel/ output: it is
    # untracked, so it no longer makes every scanned repo look dirty.  Untracked
    # SOURCE files are a completeness matter, not a reproducibility one, and are
    # reported separately (see _untracked_source_files).
    porcelain = _git("status", "--porcelain", "--untracked-files=no")
    if porcelain is None:
        return sha, "unknown"
    return sha, ("dirty" if porcelain.strip() else "clean")


def _normalise_remote_url(url: str) -> str:
    """
    Canonicalise a git remote URL so it can be used as a global repo identity.

    This is the key that joins CodeIntel to versholn's compat.json, which keys repos
    by remote URL precisely because URLs are globally unambiguous where short names
    are not (VERSHOLN.md:322).  Two spellings of the same repo must therefore
    normalise to the same string, or the join silently misses.

    Rules:
      git@host:owner/repo.git      -> https://host/owner/repo.git
      ssh://git@host/owner/repo    -> https://host/owner/repo.git
      https://host/owner/repo      -> https://host/owner/repo.git
      trailing slashes removed, host lowercased, '.git' suffix enforced.

    SECURITY: embedded credentials are stripped.  versholn injects a PAT into clone
    URLs (versholn._inject_pat), so a cloned repo's origin can read
    https://x-access-token:<PAT>@github.com/...  A token must never be written to the
    index, which is a shared, copied, published artefact.
    """
    u = (url or "").strip()
    if not u:
        return ""

    # scp-style: git@host:owner/repo.git
    m = re.match(r"^[\w.+-]+@([^:/]+):(.+)$", u)
    if m:
        u = f"https://{m.group(1)}/{m.group(2)}"

    m = re.match(r"^(?:ssh|git|https?)://(.*)$", u)
    if m:
        rest = m.group(1)
    else:
        rest = u

    # Strip credentials:  user:token@host/...  ->  host/...
    rest = re.sub(r"^[^/@]*@", "", rest)

    if "/" in rest:
        host, _, path = rest.partition("/")
    else:
        host, path = rest, ""

    host = host.lower().rstrip(":")
    path = path.strip("/")
    if not path:
        return ""

    if not path.endswith(".git"):
        path = f"{path}.git"

    return f"https://{host}/{path}"


def _get_remote_url(root: Path) -> str:
    """Canonical remote URL of the repo at `root`, or '' if it has no origin."""
    try:
        out = subprocess.run(
            ["git", "-C", str(root), "remote", "get-url", "origin"],
            capture_output=True, text=True, timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    if out.returncode != 0:
        return ""
    return _normalise_remote_url(out.stdout.strip())


def _get_repo_info(scan_path: Path) -> Tuple[str, str, str]:
    """Return (repo_slug, root_path_str, branch_name)."""
    candidate = scan_path if scan_path.is_dir() else scan_path.parent
    git_root = _find_git_root(candidate)
    if git_root:
        return git_root.name, str(git_root), _get_branch_name(git_root)
    # No git root: use the scan root itself (the directory for a directory
    # scan, or the file's parent for a single-file scan).  Never fall back
    # to cwd unless cwd happens to be that root.
    root = candidate.resolve()
    return root.name, str(root), "main"


# ---------------------------------------------------------------------------
# Database path resolution
#
# One database per repository, at <repo-root>/.codeintel/codeintel.sqlite.
#
# The rules, in order:
#   1. An explicit db_path wins, always, and is used exactly as given.
#   2. Otherwise anchor on a *target*: the scan/source path for commands that
#      have one, or the cwd for commands that do not.
#   3. From that anchor, the repo root is the enclosing git root if there is
#      one; failing that, an ancestor that already owns a database; failing
#      that, the anchor itself.
#
# Nothing here depends on where codeintel.py itself lives.
# ---------------------------------------------------------------------------


def _db_path_for_root(root: Path) -> Path:
    """Return the canonical database path owned by repository root `root`."""
    return root / DB_DIR_NAME / DB_FILE_NAME


def _find_db_upwards(start: Path) -> Optional[Path]:
    """
    Search `start` and its ancestors for an existing repository database.

    This is what stops a non-git subdirectory scan from creating a second,
    nested database: `scan /proj/src` finds /proj's existing database rather
    than minting /proj/src/.codeintel/.  Git repositories never need this —
    their root is already canonical.
    """
    current = start.resolve()
    while True:
        candidate = _db_path_for_root(current)
        if candidate.exists():
            return candidate
        parent = current.parent
        if parent == current:
            return None
        current = parent


def _default_db_path_for_target(target: Path) -> Path:
    """
    Return the repository-local default database for `target`.

    `target` is a scan path, a source file, or a directory (typically the cwd
    for commands with no repository target).  The result never depends on the
    caller's cwd unless the cwd *is* the target.
    """
    anchor = target if target.is_dir() else target.parent
    anchor = anchor.resolve()

    git_root = _find_git_root(anchor)
    if git_root is not None:
        return _db_path_for_root(git_root)

    existing = _find_db_upwards(anchor)
    if existing is not None:
        return existing

    return _db_path_for_root(anchor)


def _resolve_db_path(db_path: str = "", target: Optional[Path] = None) -> Path:
    """
    Resolve the database path for a command.

    db_path — explicit override; when non-empty it is used exactly as given.
    target  — the repository/source target, when the command has one.  Commands
              with no target (status, find, drifts, …) pass None and anchor on
              the cwd.
    """
    if db_path:
        return Path(db_path).expanduser().resolve()
    anchor = Path.cwd() if target is None else target
    return _default_db_path_for_target(anchor)


def _version_tuple(version: str) -> Tuple[int, ...]:
    """
    Parse a dotted version into an int tuple for ordering.

    Version strings must never be compared lexicographically: as text,
    '1.10.0' sorts below '1.9.0'.  Non-numeric components sort as 0 rather
    than raising, so a malformed ledger row cannot crash `status`.
    """
    parts: List[int] = []
    for chunk in str(version).strip().split("."):
        try:
            parts.append(int(chunk))
        except ValueError:
            parts.append(0)
    return tuple(parts)


def _is_column_def(line: str) -> Optional[str]:
    """
    Return the column name if the line looks like a column definition inside
    a CREATE TABLE body, otherwise return None.
    """
    stripped = line.strip()
    if not stripped or stripped.startswith("--") or stripped.startswith(")"):
        return None
    m = re.match(r"^(\w+)\s+\w", stripped)
    if not m:
        return None
    first = m.group(1).upper()
    if first in _SQL_CONSTRAINT_STARTERS:
        return None
    return m.group(1)


@dataclass(frozen=True)
class MigrationSpec:
    key: str
    version: str
    sequence: int
    operation: str
    object_name: str
    payload: str
    notes: str = ""
    checksum: str = ""


class MigrationError(Exception):
    """Raised when schema migration parsing or application fails."""


class SchemaMigrator:
    """Small TSV-driven SQLite schema migrator."""

    def __init__(self, conn: sqlite3.Connection, applied_by: str = "") -> None:
        self._conn = conn
        self._applied_by = applied_by

    def migrate(self, tsv_path: Path) -> None:
        self._ensure_ledger()
        specs = self._read_tsv(tsv_path)
        self._register_and_validate(specs)
        self._conn.commit()
        self._apply_pending()
        self._conn.commit()

    def _ensure_ledger(self) -> None:
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_migration (
                key             TEXT PRIMARY KEY,
                version         TEXT NOT NULL,
                sequence        INTEGER NOT NULL,
                operation       TEXT NOT NULL,
                object_name     TEXT NOT NULL DEFAULT '',
                payload         TEXT NOT NULL,
                notes           TEXT NOT NULL DEFAULT '',
                checksum        TEXT NOT NULL,
                status          TEXT NOT NULL DEFAULT 'pending'
                    CHECK (status IN ('pending', 'applied', 'failed')),
                applied_at      TEXT,
                applied_by      TEXT,
                error_text      TEXT
            );
            """
        )

    def _read_tsv(self, tsv_path: Path) -> List[MigrationSpec]:
        try:
            with tsv_path.open("r", encoding="utf-8", newline="") as fh:
                reader = csv.DictReader(fh, delimiter="\t")
                required = {
                    "key",
                    "version",
                    "sequence",
                    "operation",
                    "object_name",
                    "payload",
                    "notes",
                }
                if reader.fieldnames is None or not required.issubset(reader.fieldnames):
                    raise MigrationError("migration TSV header is missing required columns")

                specs: List[MigrationSpec] = []
                for row in reader:
                    if not row:
                        continue
                    key = (row.get("key") or "").strip()
                    version = (row.get("version") or "").strip()
                    operation = (row.get("operation") or "").strip()
                    object_name = (row.get("object_name") or "").strip()
                    payload = (row.get("payload") or "").strip()
                    notes = (row.get("notes") or "").strip()
                    if not key or not version or not operation or not payload:
                        raise MigrationError(f"invalid migration row: {row}")
                    try:
                        sequence = int((row.get("sequence") or "").strip())
                    except ValueError as exc:
                        raise MigrationError(f"invalid sequence for migration {key!r}") from exc
                    checksum = self._checksum_for(
                        key=key,
                        version=version,
                        sequence=sequence,
                        operation=operation,
                        object_name=object_name,
                        payload=payload,
                        notes=notes,
                    )
                    specs.append(
                        MigrationSpec(
                            key=key,
                            version=version,
                            sequence=sequence,
                            operation=operation,
                            object_name=object_name,
                            payload=payload,
                            notes=notes,
                            checksum=checksum,
                        )
                    )
                return sorted(specs, key=lambda s: (s.sequence, s.key))
        except OSError as exc:
            raise MigrationError(f"failed to read migration TSV: {tsv_path}") from exc

    @staticmethod
    def _checksum_for(
        *,
        key: str,
        version: str,
        sequence: int,
        operation: str,
        object_name: str,
        payload: str,
        notes: str,
    ) -> str:
        joined = "|".join(
            [
                key,
                version,
                str(sequence),
                operation,
                object_name,
                payload,
                notes,
            ]
        )
        return hashlib.sha256(joined.encode("utf-8")).hexdigest()

    def _register_and_validate(self, specs: List[MigrationSpec]) -> None:
        """Register unseen migrations as pending; raise MigrationError on checksum mismatch."""
        for spec in specs:
            existing = self._conn.execute(
                "SELECT checksum FROM schema_migration WHERE key = ?",
                (spec.key,),
            ).fetchone()
            if existing is not None:
                if existing["checksum"] != spec.checksum:
                    raise MigrationError(
                        f"migration {spec.key!r} checksum mismatch; "
                        "registered migrations must not be edited"
                    )
                # Checksum matches — already registered, nothing to do.
                continue
            self._conn.execute(
                "INSERT INTO schema_migration"
                "(key, version, sequence, operation, object_name, payload, notes, checksum, status) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending')",
                (
                    spec.key,
                    spec.version,
                    spec.sequence,
                    spec.operation,
                    spec.object_name,
                    spec.payload,
                    spec.notes,
                    spec.checksum,
                ),
            )

    def _apply_pending(self) -> None:
        # Only pending rows are applied.  Failed rows are NOT retried automatically.
        # To retry a failed migration, inspect the error_text column in schema_migration,
        # fix the underlying problem, then manually reset the row's status to 'pending',
        # or create a new corrective migration with a different key.
        rows = self._conn.execute(
            "SELECT key, version, sequence, operation, object_name, payload, notes, checksum "
            "FROM schema_migration "
            "WHERE status = 'pending' "
            "ORDER BY sequence ASC, key ASC"
        ).fetchall()
        for row in rows:
            spec = MigrationSpec(
                key=row["key"],
                version=row["version"],
                sequence=row["sequence"],
                operation=row["operation"],
                object_name=row["object_name"],
                payload=row["payload"],
                notes=row["notes"],
                checksum=row["checksum"],
            )
            self._apply_one(spec)

    def _apply_one(self, spec: MigrationSpec) -> None:
        try:
            if spec.operation == "add_column":
                self._apply_add_column(spec.object_name, spec.payload)
            elif spec.operation == "exec_sql":
                self._conn.executescript(spec.payload)
            else:
                raise MigrationError(f"unsupported migration operation: {spec.operation}")
            self._conn.execute(
                "UPDATE schema_migration "
                "SET status = 'applied', applied_at = ?, applied_by = ?, error_text = NULL "
                "WHERE key = ?",
                (_utcnow(), self._applied_by, spec.key),
            )
        except Exception as exc:
            self._conn.execute(
                "UPDATE schema_migration "
                "SET status = 'failed', error_text = ? "
                "WHERE key = ?",
                (str(exc), spec.key),
            )
            self._conn.commit()
            raise MigrationError(f"failed migration {spec.key}: {exc}") from exc

    def _apply_add_column(self, table_name: str, payload: str) -> None:
        _validate_sql_identifier(table_name, "table name")
        stripped_payload = payload.strip()
        if not stripped_payload:
            raise MigrationError("add_column payload is empty")
        col_name = stripped_payload.split()[0]
        _validate_sql_identifier(col_name, "column name")

        existing = self._conn.execute(
            f"PRAGMA table_info({table_name})"
        ).fetchall()
        existing_cols = {row["name"] for row in existing}
        if col_name in existing_cols:
            return

        self._conn.execute(
            f"ALTER TABLE {table_name} ADD COLUMN {payload}"
        )


# ---------------------------------------------------------------------------
# Directory traversal
# ---------------------------------------------------------------------------

_IGNORE_DIRS = frozenset({
    ".git",
    ".codeintel",
    "__pycache__",
    ".venv",
    "venv",
    "env",
    "node_modules",
    "dist",
    "build",
})


def _git_tracked_files(root: Path) -> Optional[List[Path]]:
    """
    Files tracked by git under `root`, or None if this is not a usable git repo.

    THE FILE LIST COMES FROM GIT; THE CONTENT COMES FROM DISK.  So an uncommitted
    *edit* to a tracked file is still indexed (that is the common case while
    working), but an untracked file is not.

    Why tracked-only:

      * `.gitignore` already encodes "this is not my code", per repo, maintained by
        the repo's owner.  Using it retires the hardcoded _IGNORE_DIRS guess and is
        correct for every repo rather than approximately right for most.

      * Vendored and generated code would otherwise be indexed — and at
        constellation scale that does not merely add noise, it BREAKS the
        cross-repo features: a vendored library appears as the "same" function in
        every repo that vendors it, so `collisions` and `similar` fill up with
        findings that are not the user's code at all.

      * It makes tree_state mean what it should.  Dirtiness should mean "tracked
        content differs from the commit", not "there is a stray file in the
        directory".

    Returns None (not []) when git cannot answer, so the caller can fall back to a
    filesystem walk.  An empty repo legitimately yields [].
    """
    try:
        out = subprocess.run(
            ["git", "-C", str(root), "ls-files", "-z", "--cached"],
            capture_output=True, timeout=60,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0:
        return None

    names = [n for n in out.stdout.decode("utf-8", "replace").split("\0") if n]
    return sorted((root / n).resolve() for n in names)


def _git_file_provenance(root: Path) -> Optional[Dict[str, Tuple[str, str]]]:
    """
    Per-file git provenance for a repo: {repo_relative_path: (file_state, blob_sha)}.

    file_state answers "where did the content I indexed come from?"

      'committed' — the working tree matches HEAD.  What we indexed IS the commit's
                    content, so this file's facts are reproducible from commit_sha
                    alone.  blob_sha is git's blob id for that content.
      'modified'  — the working tree differs from HEAD (staged or not).  We indexed
                    the working-tree content, which has no identity in git, so
                    blob_sha is ''.
      'untracked' — not in git at all.  Only reachable via an explicit single-file
                    scan; a directory scan never indexes these.

    Returns None when this is not a usable git repo (caller records 'unknown').

    Two git calls for the whole repo, not one per file:
      * `ls-tree -r HEAD` — the blob id of every path AS COMMITTED;
      * `diff --name-only HEAD` — every path whose working tree differs from HEAD.

    WHY blob_sha matters beyond bookkeeping: it is a content-addressed key that git
    computes for free.  Identical content yields an identical blob id in every repo
    in the constellation, so a per-file index fragment keyed on (blob_sha,
    EXTRACTOR_VERSION) dedupes globally and is cacheable by construction.  This is
    the fragment key CODEINTEL_VERSHOLN.md §4 asks for; git has been supplying it
    all along.
    """
    def _git(*args: str) -> Optional[bytes]:
        try:
            out = subprocess.run(
                ["git", "-C", str(root), *args], capture_output=True, timeout=60
            )
        except (OSError, subprocess.SubprocessError):
            return None
        return out.stdout if out.returncode == 0 else None

    tracked = _git_tracked_files(root)
    if tracked is None:
        return None

    # Blob id of every path as committed.  Fails on a repo with no commits yet —
    # which is legitimate, and means nothing is committed.
    head_blobs: Dict[str, str] = {}
    raw = _git("ls-tree", "-r", "-z", "HEAD")
    if raw is not None:
        for record in raw.decode("utf-8", "replace").split("\0"):
            if not record:
                continue
            # "<mode> <type> <sha>\t<path>"
            meta, _, path = record.partition("\t")
            parts = meta.split()
            if len(parts) >= 3 and path:
                head_blobs[path] = parts[2]

    modified: set = set()
    raw = _git("diff", "--name-only", "-z", "HEAD")
    if raw is not None:
        modified = {
            n for n in raw.decode("utf-8", "replace").split("\0") if n
        }

    root_res = root.resolve()
    provenance: Dict[str, Tuple[str, str]] = {}
    for abs_path in tracked:
        try:
            rel = abs_path.relative_to(root_res).as_posix()
        except ValueError:
            continue
        if rel in modified or rel not in head_blobs:
            # Modified, or staged-but-never-committed: either way the content we
            # index is not the commit's, so it has no git identity.
            provenance[rel] = ("modified", "")
        else:
            provenance[rel] = ("committed", head_blobs[rel])

    return provenance


def _untracked_source_files(root: Path, extractors: List["LanguageExtractor"]) -> List[Path]:
    """
    Source files git does not track — i.e. files that exist but are NOT indexed.

    These are reported rather than silently ignored.  A brand-new module that has
    not been `git add`ed is invisible to the index, and an agent must be told that
    rather than concluding the code does not exist.  Respects .gitignore, so build
    output and vendored trees are not reported as missing.
    """
    try:
        out = subprocess.run(
            ["git", "-C", str(root), "ls-files", "-z",
             "--others", "--exclude-standard"],
            capture_output=True, timeout=60,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if out.returncode != 0:
        return []

    found: List[Path] = []
    for name in out.stdout.decode("utf-8", "replace").split("\0"):
        if not name:
            continue
        p = (root / name).resolve()
        if any(e.supports_path(p) for e in extractors):
            found.append(p)
    return sorted(found)


def _collect_files(root: Path, repo_root: Optional[Path] = None) -> List[Path]:
    """
    Collect the files to index under `root`.

    Prefers git's tracked-file list (see _git_tracked_files).  Falls back to a
    filesystem walk for non-git trees — which have no reproducibility story anyway
    (tree_state is 'unknown' for them) — and for anything git cannot answer.
    """
    tracked = _git_tracked_files(repo_root or root)
    if tracked is not None:
        prefix = root.resolve()
        if prefix.is_file():
            return [prefix] if prefix in tracked else []
        return [p for p in tracked if _is_within(p, prefix)]

    result: List[Path] = []
    _collect_files_inner(root, result)
    return sorted(result)


def _is_within(path: Path, prefix: Path) -> bool:
    """True if `path` is `prefix` or lies beneath it."""
    try:
        path.relative_to(prefix)
        return True
    except ValueError:
        return False


def _collect_files_inner(dir_path: Path, result: List[Path]) -> None:
    try:
        entries = sorted(dir_path.iterdir())
    except PermissionError:
        return
    for entry in entries:
        if entry.is_symlink():
            continue
        if entry.is_dir():
            if entry.name not in _IGNORE_DIRS:
                _collect_files_inner(entry, result)
        elif entry.is_file():
            result.append(entry)


# ---------------------------------------------------------------------------
# String / path helpers
# ---------------------------------------------------------------------------


def _like_escape(s: str) -> str:
    """Escape LIKE special characters so the pattern matches a literal string."""
    s = s.replace("\\", "\\\\")
    s = s.replace("%", "\\%")
    s = s.replace("_", "\\_")
    return s


def _repo_relative_path(path: Path, repo_root: Path) -> str:
    """
    Return a forward-slash repo-relative path string.
    Falls back to the absolute posix path if path is not under repo_root.
    """
    try:
        return path.resolve().relative_to(repo_root.resolve()).as_posix()
    except ValueError:
        return path.resolve().as_posix()


def _py_module_qname(path: Path, repo_root: Path) -> str:
    """
    Derive the dotted Python module qualified name from a .py file path
    relative to repo_root.

    Examples:
        a/utils.py      -> a.utils
        b/utils.py      -> b.utils
        pkg/__init__.py -> pkg
        src/pkg/mod.py  -> src.pkg.mod
    """
    try:
        rel = path.resolve().relative_to(repo_root.resolve())
    except ValueError:
        return path.stem
    parts = list(rel.parts)
    # Strip .py extension from the final part
    parts[-1] = parts[-1][:-3]
    # __init__ represents the package itself; drop it
    if parts[-1] == "__init__":
        parts = parts[:-1]
    if not parts:
        return path.stem
    return ".".join(parts)


def _sql_qname_prefix(path: Path, repo_root: Path) -> str:
    """
    Derive a dotted prefix from a .sql file path relative to repo_root, used
    to disambiguate SQL entity qualified names across files.

    Examples:
        schema.sql        -> schema
        other/schema.sql  -> other.schema
    """
    try:
        rel = path.resolve().relative_to(repo_root.resolve())
    except ValueError:
        return path.stem
    parts = list(rel.parts)
    if path.suffix:
        parts[-1] = parts[-1][: -len(path.suffix)]
    return ".".join(parts) if parts else path.stem


def _effective_start_line(node) -> int:
    """
    Return the 1-based line where an entity's source effectively begins:
    the first decorator line if the node is decorated, otherwise the
    def/class keyword line.
    """
    decorators = getattr(node, "decorator_list", None)
    if decorators:
        return min(d.lineno for d in decorators)
    return node.lineno


def _extract_py_header(node, lines: List[str]) -> str:
    """
    Extract the full def/class header text, including any decorator lines.
    The header runs from the first decorator line (or the def/class keyword
    line) up to (but not including) the first body statement line.
    """
    start = _effective_start_line(node) - 1  # convert to 0-indexed
    if node.body and node.body[0].lineno > node.lineno:
        end = node.body[0].lineno - 1  # 0-indexed exclusive
    else:
        # Body begins on the def/class line itself (inline body); include
        # the whole keyword line.
        end = node.lineno
    return "\n".join(lines[start:end]).strip()


# ---------------------------------------------------------------------------
# TextCallable signature eligibility helpers
# ---------------------------------------------------------------------------

_TEXTISH_SCALAR_NAMES: frozenset = frozenset({"str", "int", "float", "bool"})


def _annotation_textish(node: object) -> str:
    """
    Classify one AST annotation node.

    Returns
    -------
    'textish'     str / int / float / bool, or Optional[one of those]
    'not_textish' any other recognisable type expression
    'unknown'     absent (None) annotation
    """
    if node is None:
        return "unknown"

    # Simple name: str, int, float, bool → textish; anything else → not_textish
    if isinstance(node, ast.Name):
        return "textish" if node.id in _TEXTISH_SCALAR_NAMES else "not_textish"

    # Subscript: Optional[X] → recurse on the inner type.
    # typing.Optional[X] is also handled via the attr check.
    # Any other subscript (List[...], Dict[...], Tuple[...], etc.) → not_textish.
    if isinstance(node, ast.Subscript):
        outer = node.value
        is_optional = (
            (isinstance(outer, ast.Name) and outer.id == "Optional")
            or (isinstance(outer, ast.Attribute) and outer.attr == "Optional")
        )
        if is_optional:
            inner = node.slice
            # Python 3.8 wraps the slice in ast.Index; 3.9+ uses the node
            # directly.  Unwrap safely without importing ast.Index.
            inner = getattr(inner, "value", inner)
            return _annotation_textish(inner)
        return "not_textish"

    # Constant (e.g. None literal, forward-reference string) → unknown
    if isinstance(node, ast.Constant):
        return "unknown"

    # BinOp: Python 3.10+ union syntax (X | Y) — conservative unknown for now.
    if isinstance(node, ast.BinOp):
        return "unknown"

    # Anything else (Attribute, Tuple, etc.) → not_textish
    return "not_textish"


def _check_signature_textish(signature_text: str) -> Tuple[str, str]:
    """
    Parse the stored function signature text and classify its argument and
    return-type compatibility for text-only invocation.

    Returns
    -------
    (arg_textish_status, return_textish_status)
    Each is one of ``'textish'``, ``'not_textish'``, or ``'unknown'``.

    Rules
    -----
    arg_textish_status
        'textish'      every parameter is annotated with a scalar or Optional
                       thereof; no ``*args`` or ``**kwargs``
        'not_textish'  *args/**kwargs present, or any parameter has a type
                       annotation that is not a text-compatible scalar
        'unknown'      one or more parameters have no annotation (but none is
                       actively non-textish); no *args/**kwargs

    return_textish_status
        derived from the return annotation by the same annotation classifier;
        'unknown' when there is no return annotation

    Returns ``('unknown', 'unknown')`` when the text cannot be parsed.
    """
    text = (signature_text or "").strip()
    if not text:
        return "unknown", "unknown"

    try:
        stub = text + "\n    pass"
        tree = ast.parse(stub)
    except SyntaxError:
        return "unknown", "unknown"

    fn_nodes = [
        n for n in ast.walk(tree)
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]
    if not fn_nodes:
        return "unknown", "unknown"

    fn = fn_nodes[0]

    # Async TextCallables are deliberately unsupported until the execution
    # layer can await them safely.  The scanner stores async functions with
    # entity_type='python_function', so they appear in v_text_callable_candidate;
    # marking as not_textish here ensures they never reach v_text_callable_current
    # without requiring a schema change.
    if isinstance(fn, ast.AsyncFunctionDef):
        return "not_textish", "unknown"

    args = fn.args

    # *args / **kwargs → immediately not_textish for arguments
    if args.vararg is not None or args.kwarg is not None:
        return "not_textish", "unknown"

    all_params = (
        list(args.posonlyargs)
        + list(args.args)
        + list(args.kwonlyargs)
    )

    arg_status = "textish"
    for param in all_params:
        pstatus = _annotation_textish(param.annotation)
        if pstatus == "not_textish":
            # One non-textish parameter taints the whole function.
            return "not_textish", "unknown"
        if pstatus == "unknown":
            # Degrade from textish → unknown but keep checking.
            arg_status = "unknown"

    ret_status = _annotation_textish(fn.returns)
    return arg_status, ret_status


# ---------------------------------------------------------------------------
# CodeIndexDb — persistence layer
# ---------------------------------------------------------------------------


class CodeIndexDb:
    """
    Wraps a SQLite connection.  Owns schema application, meta seeding, and
    all upsert/insert helpers used by the scanner.
    """

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path

        # Populated by _migrate_schema / _detect_unknown_migrations.
        # migration_error: a migration failed or the ledger was rejected.  Held
        # rather than raised, so that `status` can still open the DB and report
        # what went wrong.  Write commands refuse (see _open_db).
        self.migration_error: Optional[str] = None
        # unknown_migrations: applied/pending/failed ledger rows this scanner has
        # never heard of — i.e. the DB was written by a NEWER CodeIntel.
        self.unknown_migrations: List[Dict[str, str]] = []

        db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(db_path))
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")

        self.unknown_migrations = self._detect_unknown_migrations()
        if self.unknown_migrations:
            # This database is from the future.  Do not touch it — not the
            # schema, not the migrations, not even the meta rows.  An older
            # scanner writing to a newer schema corrupts silently: it cannot
            # populate columns it does not know exist, so its rows look scanned
            # but are semantically blank.  Reads are allowed and degrade
            # visibly; writes are refused in _open_db.
            return

        self._apply_schema()
        self._migrate_schema()
        self._seed()

    # ------------------------------------------------------------------
    # Schema application

    def _apply_schema(self) -> None:
        # executescript issues an implicit COMMIT before running, which is
        # fine here — we only apply DDL during init.  Every statement in
        # SCHEMA_SQL is guarded with IF NOT EXISTS, so re-applying the base
        # schema over an already-migrated database is a no-op and can never
        # roll a migrated object back to its base definition.
        self._conn.executescript(SCHEMA_SQL)

    @staticmethod
    def _migrations_tsv_path() -> Path:
        """
        The migration TSV that ships beside this scanner.

        This file *is* the scanner's knowledge of the schema: a ledger row whose
        key is absent from it describes a migration this program has never heard
        of.  It travels with codeintel.py, so it is located relative to __file__
        and never relative to the cwd.
        """
        return Path(__file__).resolve().with_name("codeintel_migrations.tsv")

    def _known_migration_keys(self) -> Optional[set]:
        """
        Return the migration keys this scanner knows, or None if the TSV is
        absent (in which case we cannot judge what is or is not known).
        """
        tsv_path = self._migrations_tsv_path()
        if not tsv_path.exists():
            return None
        try:
            with tsv_path.open("r", encoding="utf-8", newline="") as fh:
                reader = csv.DictReader(fh, delimiter="\t")
                if reader.fieldnames is None or "key" not in reader.fieldnames:
                    return None
                return {
                    (row.get("key") or "").strip()
                    for row in reader
                    if (row.get("key") or "").strip()
                }
        except OSError:
            return None

    def _detect_unknown_migrations(self) -> List[Dict[str, str]]:
        """
        Return ledger rows whose key this scanner does not know.

        Any such row — applied, pending, or failed — is evidence that a newer
        CodeIntel has written to this database.  A pending or failed unknown row
        is if anything worse than a clean applied one: the schema may be halfway
        through a migration we cannot reason about.

        Returns [] for a fresh database (no ledger yet) and for the case where
        the TSV is missing, since neither tells us anything.
        """
        ledger_exists = self._conn.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type = 'table' AND name = 'schema_migration'"
        ).fetchone()
        if ledger_exists is None:
            return []

        known = self._known_migration_keys()
        if known is None:
            return []

        rows = self._conn.execute(
            "SELECT key, version, status FROM schema_migration "
            "ORDER BY sequence ASC, key ASC"
        ).fetchall()
        return [
            {
                "key": row["key"],
                "version": row["version"],
                "status": row["status"],
            }
            for row in rows
            if row["key"] not in known
        ]

    def _migrate_schema(self) -> None:
        tsv_path = self._migrations_tsv_path()
        if not tsv_path.exists():
            return
        migrator = SchemaMigrator(self._conn, applied_by=SCANNER_VERSION)
        try:
            migrator.migrate(tsv_path)
        except MigrationError as exc:
            # Hold, do not raise.  A failed or rejected migration must not make
            # the database unopenable — `status` is the only way a user finds
            # out what broke, so it has to be able to get in.  The failing row
            # is already recorded as 'failed' with its error_text by
            # SchemaMigrator._apply_one.
            self.migration_error = str(exc)

    # ------------------------------------------------------------------
    # Migration state — the single source of truth for "what schema is this?"

    def migration_state(self) -> Dict[str, Any]:
        """
        Describe this database's schema as the ledger actually records it.

        The effective schema version is the highest version among *applied*
        rows, so a pending or failed migration can never inflate it.  Unknown
        rows are counted toward the effective version deliberately: they are
        applied schema changes, and reporting a version lower than the database
        really has would be exactly the dishonesty this method exists to end.

        Falls back to SCHEMA_BASE_VERSION when nothing has been applied — a
        database with no ledger is, correctly, at the embedded base version.
        """
        state: Dict[str, Any] = {
            "scanner_version":   SCANNER_VERSION,
            "base_version":      SCHEMA_BASE_VERSION,
            "effective_version": SCHEMA_BASE_VERSION,
            "has_ledger":        False,
            "applied":           0,
            "pending":           [],
            "failed":            [],
            "unknown":           list(self.unknown_migrations),
            "migration_error":   self.migration_error,
        }

        ledger_exists = self._conn.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type = 'table' AND name = 'schema_migration'"
        ).fetchone()
        if ledger_exists is None:
            return state

        state["has_ledger"] = True
        rows = self._conn.execute(
            "SELECT key, version, status, error_text FROM schema_migration "
            "ORDER BY sequence ASC, key ASC"
        ).fetchall()

        applied_versions: List[str] = []
        for row in rows:
            if row["status"] == "applied":
                state["applied"] += 1
                applied_versions.append(row["version"])
            elif row["status"] == "pending":
                state["pending"].append({"key": row["key"], "version": row["version"]})
            elif row["status"] == "failed":
                state["failed"].append(
                    {
                        "key": row["key"],
                        "version": row["version"],
                        "error": row["error_text"] or "",
                    }
                )

        if applied_versions:
            state["effective_version"] = max(applied_versions, key=_version_tuple)

        return state

    def writable_refusal(self) -> Optional[str]:
        """
        Return why this database must not be written to, or None if it may be.

        Refuse when the DB is from the future (an older scanner cannot populate
        columns it does not know about, and would write silently-blank rows), or
        when its migrations are in a broken state (the schema is not what any
        code here expects).

        The database is a derived cache: it is gitignored and every fact in it
        can be rebuilt by rescanning.  So refusing costs the user a rescan, not
        their work — which is why this is a hard refusal with no override flag.
        """
        if self.unknown_migrations:
            highest = max(
                (m["version"] for m in self.unknown_migrations),
                key=_version_tuple,
                default="?",
            )
            keys = ", ".join(m["key"] for m in self.unknown_migrations[:3])
            more = (
                f" (+{len(self.unknown_migrations) - 3} more)"
                if len(self.unknown_migrations) > 3
                else ""
            )
            return (
                f"database was written by a newer CodeIntel and cannot be "
                f"written to safely.\n"
                f"  db            : {self.db_path}\n"
                f"  this scanner  : {SCANNER_VERSION}\n"
                f"  unknown migrations: {len(self.unknown_migrations)} "
                f"(highest version {highest})\n"
                f"    {keys}{more}\n"
                f"Upgrade codeintel.py, or delete {self.db_path} and rescan."
            )

        state = self.migration_state()
        if state["failed"] or state["migration_error"]:
            detail = state["migration_error"] or ""
            failed_keys = ", ".join(f["key"] for f in state["failed"])
            return (
                f"database has failed migrations and cannot be written to.\n"
                f"  db     : {self.db_path}\n"
                f"  failed : {failed_keys or '(see error)'}\n"
                f"  error  : {detail}\n"
                f"Run 'status' for detail.  Fix the migration, or delete "
                f"{self.db_path} and rescan."
            )

        return None

    # ------------------------------------------------------------------
    # Seed: meta rows + design-decision vocabulary

    def _seed(self) -> None:
        self._seed_meta()
        self._seed_design_decisions()
        self._conn.commit()

    def _seed_meta(self) -> None:
        # NOTE: no 'effective schema version' is seeded here, deliberately.  It
        # would be a fourth constant to keep in sync, and it would go stale the
        # moment a migration ran.  The migration ledger is the only source of
        # truth for what schema a database actually has; read it via
        # migration_state().
        rows = [
            ("schema_base_version",              SCHEMA_BASE_VERSION),
            ("scanner_version",                  SCANNER_VERSION),
            ("source_file.file_hash.algorithm",  "sha256"),
            ("scanner_version.format",           "codeintel <semver>"),
        ]
        for key, value in rows:
            self._conn.execute(
                "INSERT INTO meta(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )


    def _seed_design_decisions(self) -> None:
        """
        Every controlled-vocabulary value used by this implementation is
        documented here as a meta_design_bucket 'decision' row with rationale.
        """
        decisions = [
            # entity_type values
            (
                "entity_type:sql_table",
                "CREATE TABLE statements yield sql_table entities.",
            ),
            (
                "entity_type:sql_view",
                "CREATE VIEW statements yield sql_view entities.",
            ),
            (
                "entity_type:sql_index",
                "CREATE INDEX and CREATE UNIQUE INDEX statements yield "
                "sql_index entities.",
            ),
            (
                "entity_type:sql_column",
                "Column definitions inside CREATE TABLE yield sql_column "
                "entities with qualified_name = "
                "sql_file_prefix.table_name.column_name.",
            ),
            (
                "entity_type:python_module",
                "Each .py file yields one python_module entity spanning "
                "the whole file (line 1 to last line).",
            ),
            (
                "entity_type:python_class",
                "ast.ClassDef directly inside a module body yields "
                "python_class.",
            ),
            (
                "entity_type:python_function",
                "ast.FunctionDef or ast.AsyncFunctionDef directly inside "
                "a module body yields python_function.",
            ),
            (
                "entity_type:python_method",
                "ast.FunctionDef or ast.AsyncFunctionDef directly inside "
                "a class body yields python_method.",
            ),
            (
                "entity_type:python_nested_class",
                "ast.ClassDef nested inside a class or function body yields "
                "python_nested_class.",
            ),
            (
                "entity_type:python_nested_function",
                "ast.FunctionDef or ast.AsyncFunctionDef nested inside a "
                "function or method body yields python_nested_function.",
            ),
            # text_kind values
            (
                "text_kind:signature",
                "The full def/class header (possibly multi-line, from the "
                "keyword to the closing colon) stored as entity_text with "
                "text_kind='signature'.  When the entity is decorated, the "
                "decorator lines are included in the signature.",
            ),
            (
                "text_kind:docstring",
                "The docstring extracted via ast.get_docstring() stored "
                "as entity_text with text_kind='docstring'.",
            ),
            (
                "text_kind:ddl",
                "The full CREATE statement DDL for SQL entities stored "
                "as entity_text with text_kind='ddl'.",
            ),
            (
                "text_kind:source_snippet",
                "Not currently used.  Reserved for future full-body "
                "Python source capture.",
            ),
            # hash_kind values
            (
                "hash_kind:body_sha256",
                "SHA-256 of the entity body (DDL text for SQL; source "
                "lines from start_line to end_line for Python) used as the "
                "primary drift-detection hash.",
            ),
            (
                "hash_kind:signature_sha256",
                "SHA-256 of the entity signature text (the full def/class "
                "header including decorators).  Emitted for Python function-like "
                "entities.  Used alongside body_sha256 by v_text_callable_current "
                "to detect stale TextCallable reviews when the argument list, "
                "parameter types, or return annotation changes.",
            ),
            # detection_method values
            (
                "detection_method:sql_schema_regex",
                "SqlSchemaExtractor detects SQL entities using regex "
                "matching on CREATE TABLE / VIEW / INDEX statements.",
            ),
            (
                "detection_method:python_ast",
                "PythonAstExtractor detects Python entities using the "
                "built-in ast module.",
            ),
            # artifact_kind values
            (
                "artifact_kind:live_db",
                "The live SQLite database file maintained by the scanner "
                "for a branch.  Recorded in branch_artifact on every scan.",
            ),
            # drift_kind values
            (
                "drift_kind:added",
                "Entity was not present in any previous scan for this "
                "branch; this is its first observation.",
            ),
            (
                "drift_kind:changed",
                "Entity existed before but its body_sha256 hash changed "
                "since the previous scan run.",
            ),
            (
                "drift_kind:removed",
                "Entity was observed in a prior scan of the same source "
                "file but was not found during the current scan.",
            ),
            (
                "drift_kind:restored",
                "Entity had lifecycle_status='removed' but was observed "
                "again in a subsequent scan; lifecycle_status is restored "
                "to 'active'.",
            ),
            (
                "extraction_failure:freshness_policy",
                "Failed extraction does not refresh source_file.file_hash "
                "or last_scan_run_id; the file remains stale until "
                "successfully extracted.",
            ),
        ]
        now = _utcnow()
        # Promote any pre-existing 'open' decision rows left over from earlier
        # alpha databases to the current 'accepted' status.
        self._conn.execute(
            "UPDATE meta_design_bucket SET status = 'accepted' "
            "WHERE idea_kind = 'decision' AND status = 'open'"
        )
        for subject, rationale in decisions:
            exists = self._conn.execute(
                "SELECT id FROM meta_design_bucket "
                "WHERE subject = ? AND idea_kind = 'decision'",
                (subject,),
            ).fetchone()
            if exists is None:
                self._conn.execute(
                    "INSERT INTO meta_design_bucket"
                    "(subject, idea_kind, idea_text, status, created_at) "
                    "VALUES (?, 'decision', ?, 'accepted', ?)",
                    (subject, rationale, now),
                )

    # ------------------------------------------------------------------
    # Repo / branch

    def get_or_create_repo(
        self, repo_slug: str, root_path: str, remote_url: str = ""
    ) -> int:
        """
        Register a repository.

        `remote_url` is the repo's GLOBAL identity — the key that joins this index to
        versholn's compat.json, which keys repos by URL because URLs are globally
        unambiguous where short names are not.  `repo_slug` is a directory name and
        `root_path` is a local path; neither is stable across machines, and neither
        can be joined to anything.  They remain for local convenience only.
        """
        self._conn.execute(
            "INSERT OR IGNORE INTO git_repo(repo_slug, root_path, remote_url) "
            "VALUES (?, ?, ?)",
            (repo_slug, root_path, remote_url),
        )
        # A repo may be scanned before it has an origin, or its origin may change.
        # Keep the identity current, but never overwrite a known URL with a blank.
        if remote_url:
            self._conn.execute(
                "UPDATE git_repo SET remote_url = ? "
                "WHERE root_path = ? AND remote_url != ?",
                (remote_url, root_path, remote_url),
            )
        self._conn.commit()
        row = self._conn.execute(
            "SELECT id FROM git_repo WHERE root_path = ?", (root_path,)
        ).fetchone()
        return row["id"]

    def get_or_create_branch(self, repo_id: int, branch_name: str) -> int:
        self._conn.execute(
            "INSERT OR IGNORE INTO git_branch(repo_id, branch_name) "
            "VALUES (?, ?)",
            (repo_id, branch_name),
        )
        self._conn.commit()
        row = self._conn.execute(
            "SELECT id FROM git_branch "
            "WHERE repo_id = ? AND branch_name = ?",
            (repo_id, branch_name),
        ).fetchone()
        return row["id"]

    # ------------------------------------------------------------------
    # Branch artifact

    def upsert_branch_artifact(
        self, branch_id: int, artifact_kind: str, local_path: str
    ) -> int:
        row = self._conn.execute(
            "SELECT id FROM branch_artifact "
            "WHERE branch_id = ? AND artifact_kind = ?",
            (branch_id, artifact_kind),
        ).fetchone()
        if row is None:
            cur = self._conn.execute(
                "INSERT INTO branch_artifact"
                "(branch_id, artifact_kind, local_path) "
                "VALUES (?, ?, ?)",
                (branch_id, artifact_kind, local_path),
            )
            self._conn.commit()
            return cur.lastrowid
        self._conn.execute(
            "UPDATE branch_artifact SET local_path = ? WHERE id = ?",
            (local_path, row["id"]),
        )
        self._conn.commit()
        return row["id"]

    # ------------------------------------------------------------------
    # Scan run

    def create_scan_run(
        self,
        branch_id: int,
        commit_sha: str = "",
        tree_state: str = "unknown",
    ) -> int:
        """
        Open a scan run, recording the provenance of the facts it will produce.

        An index is a pure function of (source at a commit, extraction behaviour),
        so these three columns are the cache key that lets an index built
        elsewhere be reconstructed rather than rebuilt.  See
        subprojects/CODEINTEL_VERSHOLN.md §3.
        """
        cur = self._conn.execute(
            "INSERT INTO scan_run"
            "(branch_id, started_at, scanner_version, extractor_version, "
            " commit_sha, tree_state, status) "
            "VALUES (?, ?, ?, ?, ?, ?, 'running')",
            (
                branch_id,
                _utcnow(),
                SCANNER_VERSION,
                EXTRACTOR_VERSION,
                commit_sha,
                tree_state,
            ),
        )
        self._conn.commit()
        return cur.lastrowid

    def finish_scan_run(
        self,
        scan_run_id: int,
        files_scanned: int,
        entities_observed: int,
        drifts_detected: int,
    ) -> None:
        self._conn.execute(
            "UPDATE scan_run "
            "SET finished_at = ?, files_scanned = ?, "
            "    entities_observed = ?, drifts_detected = ?, "
            "    status = 'complete' "
            "WHERE id = ?",
            (
                _utcnow(),
                files_scanned,
                entities_observed,
                drifts_detected,
                scan_run_id,
            ),
        )
        self._conn.commit()

    def fail_scan_run(self, scan_run_id: int) -> None:
        """Mark a scan run as failed (e.g. an exception escaped scanning)."""
        self._conn.execute(
            "UPDATE scan_run "
            "SET finished_at = ?, status = 'failed' "
            "WHERE id = ?",
            (_utcnow(), scan_run_id),
        )
        self._conn.commit()

    # ------------------------------------------------------------------
    # Source file

    def upsert_source_file(
        self,
        branch_id: int,
        file_path: str,
        file_hash: str,
        language: str,
        scan_run_id: int,
        file_state: str = "unknown",
        blob_sha: str = "",
    ) -> int:
        """
        Record a scanned file.

        Two hashes, answering two different questions — do not confuse them:

          file_hash — sha256 of the WORKING-TREE content.  Answers "has this file
                      changed since I last scanned it?"  Drives `stale`.
          blob_sha  — git's blob id for the content we indexed, and only set when
                      that content matches HEAD.  Answers "is this file's index
                      reproducible from the commit?"  It is the content-addressed
                      cache key for a per-file fragment.
        """
        self._conn.execute(
            "INSERT INTO source_file"
            "(branch_id, file_path, file_hash, language, last_scan_run_id, "
            " file_state, blob_sha) "
            "VALUES (?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(branch_id, file_path) DO UPDATE SET "
            "  file_hash        = excluded.file_hash, "
            "  language         = excluded.language, "
            "  last_scan_run_id = excluded.last_scan_run_id, "
            "  file_state       = excluded.file_state, "
            "  blob_sha         = excluded.blob_sha",
            (branch_id, file_path, file_hash, language, scan_run_id,
             file_state, blob_sha),
        )
        row = self._conn.execute(
            "SELECT id FROM source_file "
            "WHERE branch_id = ? AND file_path = ?",
            (branch_id, file_path),
        ).fetchone()
        return row["id"]

    def get_source_file_id(
        self, branch_id: int, file_path: str
    ) -> Optional[int]:
        """Return the existing source_file ID without modifying any rows."""
        row = self._conn.execute(
            "SELECT id FROM source_file "
            "WHERE branch_id = ? AND file_path = ?",
            (branch_id, file_path),
        ).fetchone()
        return row["id"] if row else None

    # ------------------------------------------------------------------
    # Code entity

    def upsert_entity(
        self,
        branch_id: int,
        entity_type: str,
        name: str,
        qualified_name: str,
        parent_entity_id: Optional[int],
    ) -> Tuple[int, bool, bool]:
        """
        Return (entity_id, is_new, was_restored).
        is_new is True if the entity was just inserted for the first time.
        was_restored is True if the entity was previously 'removed' and is
        now observed again (lifecycle_status set back to 'active').
        """
        row = self._conn.execute(
            "SELECT id, lifecycle_status FROM code_entity "
            "WHERE branch_id = ? AND qualified_name = ?",
            (branch_id, qualified_name),
        ).fetchone()
        if row is None:
            cur = self._conn.execute(
                "INSERT INTO code_entity"
                "(branch_id, parent_entity_id, entity_type, name, "
                " qualified_name, lifecycle_status) "
                "VALUES (?, ?, ?, ?, ?, 'active')",
                (branch_id, parent_entity_id, entity_type, name, qualified_name),
            )
            return cur.lastrowid, True, False
        entity_id = row["id"]
        was_restored = row["lifecycle_status"] == "removed"
        # Refresh metadata on every observation: entity_type, name and parent
        # may all have changed (e.g. def -> class, moved under a new parent).
        # If the entity was previously removed, restore it to active too.
        if was_restored:
            self._conn.execute(
                "UPDATE code_entity "
                "SET entity_type = ?, name = ?, parent_entity_id = ?, "
                "    lifecycle_status = 'active' "
                "WHERE id = ?",
                (entity_type, name, parent_entity_id, entity_id),
            )
        else:
            self._conn.execute(
                "UPDATE code_entity "
                "SET entity_type = ?, name = ?, parent_entity_id = ? "
                "WHERE id = ?",
                (entity_type, name, parent_entity_id, entity_id),
            )
        return entity_id, False, was_restored

    def mark_entity_removed(self, entity_id: int) -> None:
        self._conn.execute(
            "UPDATE code_entity SET lifecycle_status = 'removed' WHERE id = ?",
            (entity_id,),
        )

    # ------------------------------------------------------------------
    # Entity location

    def insert_entity_location(
        self,
        entity_id: int,
        source_file_id: int,
        scan_run_id: int,
        start_line: int,
        end_line: int,
        detection_method: str,
    ) -> None:
        # The unique index ux_entity_location_entity_scan prevents duplicate
        # (entity_id, scan_run_id) pairs; INSERT OR IGNORE is safe here.
        self._conn.execute(
            "INSERT OR IGNORE INTO entity_location"
            "(entity_id, source_file_id, scan_run_id, "
            " start_line, end_line, detection_method) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                entity_id,
                source_file_id,
                scan_run_id,
                start_line,
                end_line,
                detection_method,
            ),
        )

    def get_active_entity_ids_for_file(
        self, source_file_id: int, before_scan_run_id: int
    ) -> List[int]:
        """
        Return IDs of entities that were located in this file in any scan
        run strictly before before_scan_run_id and are still marked active.
        Used to detect entities that disappeared from the file this scan.
        """
        rows = self._conn.execute(
            "SELECT DISTINCT el.entity_id "
            "FROM entity_location el "
            "JOIN code_entity ce ON ce.id = el.entity_id "
            "WHERE el.source_file_id = ? "
            "  AND el.scan_run_id < ? "
            "  AND ce.lifecycle_status = 'active'",
            (source_file_id, before_scan_run_id),
        ).fetchall()
        return [r["entity_id"] for r in rows]

    # ------------------------------------------------------------------
    # Entity text

    def upsert_entity_text(
        self, entity_id: int, text_kind: str, text_body: str
    ) -> None:
        row = self._conn.execute(
            "SELECT id FROM entity_text "
            "WHERE entity_id = ? AND text_kind = ?",
            (entity_id, text_kind),
        ).fetchone()
        if row is None:
            self._conn.execute(
                "INSERT INTO entity_text(entity_id, text_kind, text_body) "
                "VALUES (?, ?, ?)",
                (entity_id, text_kind, text_body),
            )
        else:
            self._conn.execute(
                "UPDATE entity_text SET text_body = ? WHERE id = ?",
                (text_body, row["id"]),
            )

    # ------------------------------------------------------------------
    # Entity hash

    def insert_entity_hash(
        self,
        entity_id: int,
        scan_run_id: int,
        hash_kind: str,
        hash_value: str,
    ) -> None:
        # The unique index ux_entity_hash_entity_scan_kind prevents duplicates.
        self._conn.execute(
            "INSERT OR IGNORE INTO entity_hash"
            "(entity_id, scan_run_id, hash_kind, hash_value) "
            "VALUES (?, ?, ?, ?)",
            (entity_id, scan_run_id, hash_kind, hash_value),
        )

    def get_latest_entity_hash(
        self, entity_id: int, hash_kind: str
    ) -> Optional[str]:
        row = self._conn.execute(
            "SELECT hash_value FROM entity_hash "
            "WHERE entity_id = ? AND hash_kind = ? "
            "ORDER BY scan_run_id DESC, id DESC "
            "LIMIT 1",
            (entity_id, hash_kind),
        ).fetchone()
        return row["hash_value"] if row else None

    # ------------------------------------------------------------------
    # Entity annotation — the semantic layer (system of record)

    def annotation_targets(self) -> List[Dict[str, Any]]:
        """Every active function that could carry a generated description.

        One dict per function with the raw material an annotator reads — signature,
        current body hash, ordered parameter names, and what it calls — plus the body
        hash its existing generated description was written from (None if none), so a
        caller can tell missing / stale / current apart.  Params and calls are scoped
        to the latest complete scan: the current picture of the code.
        """
        latest = self._conn.execute(
            "SELECT MAX(id) AS sid FROM scan_run WHERE status = 'complete'"
        ).fetchone()
        latest_scan = latest["sid"] if latest else None

        ents = self._conn.execute(
            "SELECT ce.id AS entity_id, ce.qualified_name, ce.name, "
            "       bh.hash_value AS body_sha256, "
            "       (SELECT text_body FROM entity_text "
            "        WHERE entity_id = ce.id AND text_kind = 'signature') AS signature "
            "FROM code_entity ce "
            "JOIN entity_hash bh ON bh.entity_id = ce.id AND bh.hash_kind = 'body_sha256' "
            "  AND bh.scan_run_id = (SELECT MAX(eh2.scan_run_id) FROM entity_hash eh2 "
            "    WHERE eh2.entity_id = ce.id AND eh2.hash_kind = 'body_sha256') "
            "WHERE ce.entity_type = 'python_function' AND ce.lifecycle_status = 'active' "
            "ORDER BY ce.qualified_name"
        ).fetchall()

        params: Dict[int, List[str]] = {}
        calls: Dict[int, List[str]] = {}
        if latest_scan is not None:
            for r in self._conn.execute(
                "SELECT owner_entity_id AS eid, symbol_name FROM symbol_observation "
                "WHERE access_kind = 'param' AND scan_run_id = ? ORDER BY id",
                (latest_scan,),
            ):
                seen = params.setdefault(r["eid"], [])
                if r["symbol_name"] not in seen:
                    seen.append(r["symbol_name"])
            for r in self._conn.execute(
                "SELECT caller_entity_id AS eid, call_text FROM call_observation "
                "WHERE scan_run_id = ? AND call_text IS NOT NULL AND call_text != '' "
                "ORDER BY id",
                (latest_scan,),
            ):
                calls.setdefault(r["eid"], []).append(r["call_text"])

        gen_src: Dict[int, str] = {}
        for r in self._conn.execute(
            "SELECT entity_id, source_body_sha256 FROM entity_annotation "
            "WHERE tier = 'generated' AND annotation_kind = 'function'"
        ):
            gen_src[r["entity_id"]] = r["source_body_sha256"]

        targets: List[Dict[str, Any]] = []
        for e in ents:
            eid = e["entity_id"]
            targets.append({
                "entity_id":        eid,
                "qualified_name":   e["qualified_name"],
                "name":             e["name"],
                "signature":        e["signature"] or "",
                "body_sha256":      e["body_sha256"],
                "params":           params.get(eid, []),
                "calls":            calls.get(eid, []),
                "generated_source": gen_src.get(eid),
            })
        return targets

    def upsert_generated_annotation(
        self, entity_id: int, annotation_kind: str, target: str, body: str,
        source_body_sha256: str, engine: str, engine_version: str, created_at: str,
    ) -> None:
        """Write one GENERATED annotation.

        Structurally cannot touch curated text: every statement here is scoped to
        tier = 'generated', so a human correction (tier = 'curated') is never seen,
        never updated, never deleted by a regeneration pass.
        """
        row = self._conn.execute(
            "SELECT id FROM entity_annotation "
            "WHERE entity_id = ? AND annotation_kind = ? AND target = ? "
            "AND tier = 'generated'",
            (entity_id, annotation_kind, target),
        ).fetchone()
        if row is None:
            self._conn.execute(
                "INSERT INTO entity_annotation"
                "(entity_id, annotation_kind, target, tier, body, "
                " source_body_sha256, engine, engine_version, created_at) "
                "VALUES (?, ?, ?, 'generated', ?, ?, ?, ?, ?)",
                (entity_id, annotation_kind, target, body,
                 source_body_sha256, engine, engine_version, created_at),
            )
        else:
            self._conn.execute(
                "UPDATE entity_annotation SET body = ?, source_body_sha256 = ?, "
                "engine = ?, engine_version = ?, created_at = ? WHERE id = ?",
                (body, source_body_sha256, engine, engine_version, created_at,
                 row["id"]),
            )

    def entity_source(self, entity_id: int) -> str:
        """The current source text of an entity, best-effort.

        Read from the repo root recorded at scan time (git_repo.root_path), so it does
        not depend on the caller's cwd or on --db_path.  Returns '' if the location or
        file cannot be read.  This is the raw material a model-backed annotator reads;
        the deterministic stub does not need it.

        Note: this reads the file as it is on disk NOW.  If the file was modified since
        the scan, the text may not correspond to the entity's stored body hash — annotate
        a clean tree (see `stale`) for reproducible descriptions.
        """
        row = self._conn.execute(
            "SELECT gr.root_path, sf.file_path, el.start_line, el.end_line "
            "FROM entity_location el "
            "JOIN source_file sf ON sf.id = el.source_file_id "
            "JOIN git_branch gb ON gb.id = sf.branch_id "
            "JOIN git_repo gr ON gr.id = gb.repo_id "
            "WHERE el.entity_id = ? "
            "ORDER BY el.scan_run_id DESC, el.id DESC LIMIT 1",
            (entity_id,),
        ).fetchone()
        if row is None:
            return ""
        try:
            lines = (Path(row["root_path"]) / row["file_path"]).read_text(
                encoding="utf-8", errors="replace"
            ).splitlines()
        except OSError:
            return ""
        start = max(1, row["start_line"] or 1)
        end = row["end_line"] or start
        return "\n".join(lines[start - 1:end])

    # ------------------------------------------------------------------
    # Drift event

    def insert_drift_event(
        self,
        entity_id: int,
        scan_run_id: int,
        drift_kind: str,
        old_hash: Optional[str],
        new_hash: Optional[str],
    ) -> None:
        self._conn.execute(
            "INSERT INTO drift_event"
            "(entity_id, scan_run_id, drift_kind, status, old_hash, new_hash) "
            "VALUES (?, ?, ?, 'open', ?, ?)",
            (entity_id, scan_run_id, drift_kind, old_hash, new_hash),
        )

    # ------------------------------------------------------------------
    # Call observations

    def insert_call_observation(
        self,
        caller_entity_id: int,
        source_file_id: int,
        scan_run_id: int,
        call_text: str,
        call_kind: str,
        start_line: int,
        end_line: int,
        confidence: str,
    ) -> None:
        self._conn.execute(
            "INSERT INTO call_observation"
            "(caller_entity_id, source_file_id, scan_run_id,"
            " call_text, call_kind, start_line, end_line, confidence)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                caller_entity_id,
                source_file_id,
                scan_run_id,
                call_text,
                call_kind,
                start_line,
                end_line,
                confidence,
            ),
        )

    def insert_symbol_observation(
        self,
        owner_entity_id: int,
        source_file_id: int,
        scan_run_id: int,
        symbol_name: str,
        access_kind: str,
        scope_hint: str,
        start_line: int,
        end_line: int,
        confidence: str,
    ) -> None:
        self._conn.execute(
            "INSERT INTO symbol_observation"
            "(owner_entity_id, source_file_id, scan_run_id,"
            " symbol_name, access_kind, scope_hint,"
            " start_line, end_line, confidence)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                owner_entity_id,
                source_file_id,
                scan_run_id,
                symbol_name,
                access_kind,
                scope_hint,
                start_line,
                end_line,
                confidence,
            ),
        )

    def insert_import_observation(
        self,
        entity_id: int,
        source_file_id: int,
        scan_run_id: int,
        module_root: str,
        module_full: str,
        bound_name: str,
        import_position: str,
        relative_level: int,
        start_line: int,
        end_line: int,
        confidence: str,
    ) -> None:
        self._conn.execute(
            "INSERT INTO import_observation"
            "(entity_id, source_file_id, scan_run_id,"
            " module_root, module_full, bound_name, import_position,"
            " relative_level, start_line, end_line, confidence)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                entity_id,
                source_file_id,
                scan_run_id,
                module_root,
                module_full,
                bound_name,
                import_position,
                relative_level,
                start_line,
                end_line,
                confidence,
            ),
        )

    def delete_generated_call_edges(self) -> None:
        """
        Drop the statically-derived call edges, ready for regeneration.

        **Scoped to provenance IN ('resolved', 'unresolved') and it must stay that
        way.**  `asserted` and `inferred` edges are curated data — a judgment made
        with the code in front of you, which no analyser can reproduce and which
        accumulates slowly.  Widening this DELETE to all rows would make a rescan
        silently destroy them, and the loss would be invisible until a reachability
        answer quietly shrank.  Same protection as curated annotations.
        """
        self._conn.execute(
            "DELETE FROM call_edge WHERE provenance IN ('resolved', 'unresolved')"
        )

    def insert_call_edge(
        self,
        caller_entity_id: int,
        callee_entity_id: Optional[int],
        callee_hint: str,
        provenance: str,
        resolution: str,
        scan_run_id: Optional[int],
        note: str = "",
    ) -> None:
        self._conn.execute(
            "INSERT INTO call_edge"
            "(caller_entity_id, callee_entity_id, callee_hint, provenance,"
            " resolution, scan_run_id, created_at, note)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                caller_entity_id,
                callee_entity_id,
                callee_hint,
                provenance,
                resolution,
                scan_run_id,
                _utcnow(),
                note,
            ),
        )

    def drift_event_exists(self, drift_event_id: int) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM drift_event WHERE id = ?",
            (drift_event_id,),
        ).fetchone()
        return row is not None

    def update_drift_resolution(
        self,
        drift_event_id: int,
        *,
        status: str,
        by: str,
        note: str,
        resolution_kind: str,
    ) -> None:
        self._conn.execute(
            "UPDATE drift_event "
            "SET status = ?, acknowledged_at = ?, acknowledged_by = ?, "
            "    acknowledgement_note = ?, resolution_kind = ? "
            "WHERE id = ?",
            (status, _utcnow(), by, note, resolution_kind, drift_event_id),
        )

    # ------------------------------------------------------------------
    # Source file queries for stale / vanished-file detection

    def get_source_files_for_stale(self) -> List[sqlite3.Row]:
        """Return source files joined with their repo root_path for stale checking."""
        return self._conn.execute(
            "SELECT sf.file_path, sf.file_hash, gr.root_path "
            "FROM source_file sf "
            "JOIN git_branch gb ON gb.id = sf.branch_id "
            "JOIN git_repo gr ON gr.id = gb.repo_id "
            "ORDER BY sf.file_path"
        ).fetchall()

    def get_source_file_ids_for_branch_under_prefix(
        self, branch_id: int, prefix: str
    ) -> List[int]:
        """
        Return source_file IDs for branch_id whose file_path starts with prefix.
        Use prefix='' to match all files in the branch.
        """
        if not prefix:
            rows = self._conn.execute(
                "SELECT id FROM source_file WHERE branch_id = ?",
                (branch_id,),
            ).fetchall()
        else:
            escaped = _like_escape(prefix)
            rows = self._conn.execute(
                "SELECT id FROM source_file "
                "WHERE branch_id = ? AND file_path LIKE ? ESCAPE '\\'",
                (branch_id, escaped + "%"),
            ).fetchall()
        return [r["id"] for r in rows]

    # ------------------------------------------------------------------
    # Transaction control

    def commit(self) -> None:
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    # ------------------------------------------------------------------
    # Generic read helper used by CLI commands

    def query(self, sql: str, params: tuple = ()) -> List[sqlite3.Row]:
        return self._conn.execute(sql, params).fetchall()

    # ------------------------------------------------------------------
    # TextCallable review operations

    # SQL fragment that fetches a candidate row with its latest hashes.
    _CANDIDATE_HASH_SQL = (
        "SELECT vtc.entity_id, vtc.qualified_name, vtc.name, "
        "       COALESCE(bh.hash_value, '') AS body_hash, "
        "       COALESCE(sh.hash_value, '') AS signature_hash, "
        "       CASE WHEN et_doc.text_body IS NOT NULL THEN 1 ELSE 0 END AS has_docstring "
        "FROM v_text_callable_candidate vtc "
        "LEFT JOIN entity_hash bh "
        "    ON bh.entity_id = vtc.entity_id AND bh.hash_kind = 'body_sha256' "
        "    AND bh.scan_run_id = ("
        "        SELECT MAX(eh2.scan_run_id) FROM entity_hash eh2 "
        "        WHERE eh2.entity_id = vtc.entity_id AND eh2.hash_kind = 'body_sha256'"
        "    ) "
        "LEFT JOIN entity_hash sh "
        "    ON sh.entity_id = vtc.entity_id AND sh.hash_kind = 'signature_sha256' "
        "    AND sh.scan_run_id = ("
        "        SELECT MAX(eh2.scan_run_id) FROM entity_hash eh2 "
        "        WHERE eh2.entity_id = vtc.entity_id AND eh2.hash_kind = 'signature_sha256'"
        "    ) "
        "LEFT JOIN entity_text et_doc "
        "    ON et_doc.entity_id = vtc.entity_id AND et_doc.text_kind = 'docstring' "
    )

    def list_text_callable_candidates(
        self, name_filter: str = ""
    ) -> List[sqlite3.Row]:
        """Return candidate rows with latest hashes and current review status."""
        base = (
            "SELECT vtc.entity_id, vtc.qualified_name, vtc.name, vtc.entity_type, "
            "       vtc.file_path, vtc.start_line, vtc.end_line, vtc.language, "
            "       COALESCE(bh.hash_value, '') AS body_hash, "
            "       COALESCE(sh.hash_value, '') AS signature_hash, "
            "       CASE WHEN et_doc.text_body IS NOT NULL THEN 1 ELSE 0 END "
            "           AS docstring_present, "
            "       tcr_latest.exposure_status AS current_review_status "
            "FROM v_text_callable_candidate vtc "
            "LEFT JOIN entity_hash bh "
            "    ON bh.entity_id = vtc.entity_id AND bh.hash_kind = 'body_sha256' "
            "    AND bh.scan_run_id = ("
            "        SELECT MAX(eh2.scan_run_id) FROM entity_hash eh2 "
            "        WHERE eh2.entity_id = vtc.entity_id AND eh2.hash_kind = 'body_sha256'"
            "    ) "
            "LEFT JOIN entity_hash sh "
            "    ON sh.entity_id = vtc.entity_id AND sh.hash_kind = 'signature_sha256' "
            "    AND sh.scan_run_id = ("
            "        SELECT MAX(eh2.scan_run_id) FROM entity_hash eh2 "
            "        WHERE eh2.entity_id = vtc.entity_id AND eh2.hash_kind = 'signature_sha256'"
            "    ) "
            "LEFT JOIN entity_text et_doc "
            "    ON et_doc.entity_id = vtc.entity_id AND et_doc.text_kind = 'docstring' "
            "LEFT JOIN text_callable_review tcr_latest "
            "    ON tcr_latest.id = ("
            "        SELECT MAX(tcr2.id) FROM text_callable_review tcr2 "
            "        WHERE tcr2.entity_id = vtc.entity_id"
            "    ) "
        )
        if name_filter:
            escaped = _like_escape(name_filter)
            return self.query(
                base + (
                    "WHERE (vtc.qualified_name LIKE ? ESCAPE '\\' "
                    "    OR vtc.name LIKE ? ESCAPE '\\') "
                    "ORDER BY vtc.qualified_name"
                ),
                (f"%{escaped}%", f"%{escaped}%"),
            )
        return self.query(base + "ORDER BY vtc.qualified_name")

    def list_current_text_callables(
        self, name_filter: str = ""
    ) -> List[sqlite3.Row]:
        """Return approved, hash-fresh TextCallable rows from v_text_callable_current."""
        base = (
            "SELECT vtc.review_id, vtc.entity_id, vtc.qualified_name, vtc.name, "
            "       vtc.entity_type, vtc.file_path, vtc.start_line, vtc.end_line, "
            "       vtc.language, vtc.docstring_status, vtc.arg_textish_status, "
            "       vtc.return_textish_status, vtc.exposure_status, "
            "       vtc.review_note, vtc.reviewed_by, vtc.reviewed_at "
            "FROM v_text_callable_current vtc "
        )
        if name_filter:
            escaped = _like_escape(name_filter)
            return self.query(
                base + (
                    "WHERE (vtc.qualified_name LIKE ? ESCAPE '\\' "
                    "    OR vtc.name LIKE ? ESCAPE '\\') "
                    "ORDER BY vtc.qualified_name"
                ),
                (f"%{escaped}%", f"%{escaped}%"),
            )
        return self.query(base + "ORDER BY vtc.qualified_name")

    def _find_candidate_with_hashes(
        self, qualified_name: str
    ) -> Optional[sqlite3.Row]:
        """
        Return the candidate row (with latest hashes) for qualified_name, or None.
        Raises CommandError if multiple candidates match (cross-branch edge case).
        """
        rows = self.query(
            self._CANDIDATE_HASH_SQL + "WHERE vtc.qualified_name = ?",
            (qualified_name,),
        )
        if not rows:
            return None
        if len(rows) > 1:
            raise CommandError(
                f"multiple candidates found for {qualified_name!r} "
                "(cross-branch conflict — specify db_path explicitly)"
            )
        return rows[0]

    def _get_signature_text(self, entity_id: int) -> str:
        """Return the stored signature text for entity_id, or empty string."""
        row = self._conn.execute(
            "SELECT text_body FROM entity_text "
            "WHERE entity_id = ? AND text_kind = 'signature' LIMIT 1",
            (entity_id,),
        ).fetchone()
        return row["text_body"] if row else ""

    def _upsert_text_callable_review(
        self,
        entity_id: int,
        sig_hash: str,
        body_hash: str,
        docstring_status: str,
        exposure_status: str,
        reviewer: str,
        note: str,
    ) -> None:
        """
        Insert or update the latest text_callable_review row for entity_id.

        Updates the most-recent row (highest id) if one exists; inserts if not.
        This keeps one authoritative review row per entity while allowing
        approve/reject to override a prior decision.

        arg_textish_status and return_textish_status are derived mechanically
        from the stored signature text via _check_signature_textish rather
        than being assumed 'textish'.
        """
        sig_text = self._get_signature_text(entity_id)
        arg_textish, ret_textish = _check_signature_textish(sig_text)

        existing = self._conn.execute(
            "SELECT id FROM text_callable_review "
            "WHERE entity_id = ? ORDER BY id DESC LIMIT 1",
            (entity_id,),
        ).fetchone()
        if existing is None:
            self._conn.execute(
                "INSERT INTO text_callable_review "
                "(entity_id, signature_hash, body_hash, docstring_status, "
                " arg_textish_status, return_textish_status, exposure_status, "
                " review_note, reviewed_by, reviewed_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    entity_id, sig_hash, body_hash, docstring_status,
                    arg_textish, ret_textish,
                    exposure_status, note or None, reviewer or None, _utcnow(),
                ),
            )
        else:
            self._conn.execute(
                "UPDATE text_callable_review "
                "SET signature_hash = ?, body_hash = ?, "
                "    docstring_status = ?, "
                "    arg_textish_status = ?, "
                "    return_textish_status = ?, "
                "    exposure_status = ?, "
                "    review_note = ?, reviewed_by = ?, reviewed_at = ? "
                "WHERE id = ?",
                (
                    sig_hash, body_hash, docstring_status,
                    arg_textish, ret_textish,
                    exposure_status, note or None, reviewer or None, _utcnow(),
                    existing["id"],
                ),
            )

    def approve_text_callable(
        self,
        qualified_name: str,
        reviewer: str = "",
        note: str = "",
    ) -> str:
        """Approve a TextCallable candidate.  Returns a short confirmation string."""
        row = self._find_candidate_with_hashes(qualified_name)
        if row is None:
            raise CommandError(
                f"no TextCallable candidate found: {qualified_name!r}  "
                "(run 'scan' first, or check the qualified name)"
            )
        body_hash = row["body_hash"]
        sig_hash = row["signature_hash"]
        if not body_hash:
            raise CommandError(
                f"candidate has no body hash: {qualified_name!r}  "
                "(re-run 'scan' to populate hashes)"
            )
        if not sig_hash:
            raise CommandError(
                f"candidate has no signature hash: {qualified_name!r}  "
                "(re-run 'scan' to populate hashes)"
            )
        docstring_status = "reviewed" if row["has_docstring"] else "missing"
        self._upsert_text_callable_review(
            entity_id=row["entity_id"],
            sig_hash=sig_hash,
            body_hash=body_hash,
            docstring_status=docstring_status,
            exposure_status="approved",
            reviewer=reviewer,
            note=note,
        )
        self._conn.commit()
        return f"approved: {qualified_name}"

    def reject_text_callable(
        self,
        qualified_name: str,
        reviewer: str = "",
        note: str = "",
    ) -> str:
        """Reject a TextCallable candidate.  Returns a short confirmation string."""
        row = self._find_candidate_with_hashes(qualified_name)
        if row is None:
            raise CommandError(
                f"no TextCallable candidate found: {qualified_name!r}  "
                "(run 'scan' first, or check the qualified name)"
            )
        body_hash = row["body_hash"]
        sig_hash = row["signature_hash"]
        if not body_hash:
            raise CommandError(
                f"candidate has no body hash: {qualified_name!r}"
            )
        if not sig_hash:
            raise CommandError(
                f"candidate has no signature hash: {qualified_name!r}"
            )
        docstring_status = "reviewed" if row["has_docstring"] else "missing"
        self._upsert_text_callable_review(
            entity_id=row["entity_id"],
            sig_hash=sig_hash,
            body_hash=body_hash,
            docstring_status=docstring_status,
            exposure_status="rejected",
            reviewer=reviewer,
            note=note,
        )
        self._conn.commit()
        return f"rejected: {qualified_name}"

    def bootstrap_text_callables(
        self, qnames: frozenset
    ) -> Tuple[List[str], List[str]]:
        """
        Seed approval rows for each qualified name in qnames.

        Only inserts a row when no existing text_callable_review row exists
        for that entity_id.  Does NOT overwrite approved, rejected, or stale
        rows.  Returns (approved_list, skipped_list).
        """
        approved: List[str] = []
        skipped: List[str] = []

        for qname in sorted(qnames):
            row = self._find_candidate_with_hashes(qname)
            if row is None:
                skipped.append(f"{qname} (not found in candidates — scan first)")
                continue

            body_hash = row["body_hash"]
            sig_hash = row["signature_hash"]
            if not body_hash or not sig_hash:
                skipped.append(f"{qname} (missing hashes — re-run scan)")
                continue

            existing = self._conn.execute(
                "SELECT id, exposure_status FROM text_callable_review "
                "WHERE entity_id = ? ORDER BY id DESC LIMIT 1",
                (row["entity_id"],),
            ).fetchone()
            if existing is not None:
                skipped.append(
                    f"{qname} (review exists: {existing['exposure_status']})"
                )
                continue

            docstring_status = "reviewed" if row["has_docstring"] else "missing"
            sig_text = self._get_signature_text(row["entity_id"])
            arg_textish, ret_textish = _check_signature_textish(sig_text)
            self._conn.execute(
                "INSERT INTO text_callable_review "
                "(entity_id, signature_hash, body_hash, docstring_status, "
                " arg_textish_status, return_textish_status, exposure_status, "
                " review_note, reviewed_by, reviewed_at) "
                "VALUES (?, ?, ?, ?, ?, ?, 'approved', "
                " 'bootstrap seed', 'bootstrap', ?)",
                (
                    row["entity_id"], sig_hash, body_hash, docstring_status,
                    arg_textish, ret_textish, _utcnow(),
                ),
            )
            approved.append(qname)

        return approved, skipped


# ---------------------------------------------------------------------------
# LanguageExtractor — plug-in seam
# ---------------------------------------------------------------------------


class LanguageExtractor:
    """
    Base class for language-specific extractors.

    Subclasses must set class attributes language_name and detection_method,
    and implement supports_path() and extract_file().

    extract_file() returns a list of EntityRecord dicts with keys:
        entity_type           str
        name                  str
        qualified_name        str
        parent_qualified_name Optional[str]
        start_line            int
        end_line              int
        detection_method      str
        body_text             str   — hashed to produce body_sha256
        texts                 list of (text_kind: str, text_body: str)

    A return value of [] means extraction succeeded but found no entities.
    A return value of None means extraction FAILED (e.g. read error or
    syntax error); the scanner must not infer removals for that file.
    """

    language_name: str = ""
    detection_method: str = ""

    def supports_path(self, path: Path) -> bool:
        raise NotImplementedError

    def extract_file(self, path: Path, repo_root: Path) -> Optional[List[Dict]]:
        raise NotImplementedError


# ---------------------------------------------------------------------------
# SqlSchemaExtractor
# ---------------------------------------------------------------------------


class SqlSchemaExtractor(LanguageExtractor):
    """
    Lightweight SQLite DDL orientation extractor, not a general SQL parser.

    Extracts sql_table, sql_view, sql_index, and sql_column entities from
    .sql files using a line-by-line state machine with regex matching on
    CREATE TABLE / VIEW / INDEX statements.

    Supported constructs:
        CREATE TABLE <name> (...)  → sql_table + sql_column entities
        CREATE VIEW <name> AS ...  → sql_view entity
        CREATE [UNIQUE] INDEX <name> ON <table> (...) → sql_index entity

    Unsupported constructs (silently ignored, not modelled):
        triggers, stored procedures, DML, complex generated columns,
        vendor-specific dialects.

    Agents must read SQL source directly before editing or reasoning about
    complete SQL semantics.

    detection_method = 'sql_schema_regex'
    """

    language_name = "sql"
    detection_method = "sql_schema_regex"

    def supports_path(self, path: Path) -> bool:
        return path.suffix.lower() == ".sql"

    def extract_file(self, path: Path, repo_root: Path) -> Optional[List[Dict]]:
        try:
            content = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None

        lines = content.splitlines()
        records: List[Dict] = []
        # File-path-aware prefix disambiguates same-named objects across files
        # (e.g. schema.sql:code_entity -> schema.code_entity).
        prefix = _sql_qname_prefix(path, repo_root)

        # State machine state
        state = "idle"            # 'idle' | 'table' | 'semi'
        obj_kind: Optional[str] = None
        obj_name: Optional[str] = None
        obj_parent: Optional[str] = None   # table name for indexes/columns
        obj_start: int = 0
        obj_lines: List[str] = []
        paren_depth: int = 0

        def _finalize(end_lineno: int) -> None:
            nonlocal state, obj_kind, obj_name, obj_parent
            nonlocal obj_start, obj_lines, paren_depth

            ddl = "\n".join(obj_lines).strip()

            # For indexes where ON table_name appeared on a continuation line,
            # scan the collected DDL now.
            if obj_kind == "sql_index" and obj_parent is None:
                m = re.search(r"\bON\s+(\w+)", ddl, re.IGNORECASE)
                if m:
                    obj_parent = m.group(1)

            qualified_name = f"{prefix}.{obj_name}"
            parent_qname = f"{prefix}.{obj_parent}" if obj_parent else None

            rec: Dict = {
                "entity_type": obj_kind,
                "name": obj_name,
                "qualified_name": qualified_name,
                "parent_qualified_name": parent_qname,
                "start_line": obj_start,
                "end_line": end_lineno,
                "detection_method": "sql_schema_regex",
                "body_text": ddl,
                "texts": [("ddl", ddl)],
            }
            records.append(rec)

            # For tables: extract column definitions from the body lines.
            # Skip line 0 (the CREATE TABLE line itself).
            if obj_kind == "sql_table":
                for i, col_line in enumerate(obj_lines[1:], start=1):
                    col_name = _is_column_def(col_line)
                    if col_name:
                        col_ddl = col_line.strip()
                        records.append(
                            {
                                "entity_type": "sql_column",
                                "name": col_name,
                                "qualified_name": f"{qualified_name}.{col_name}",
                                "parent_qualified_name": qualified_name,
                                "start_line": obj_start + i,
                                "end_line": obj_start + i,
                                "detection_method": "sql_schema_regex",
                                "body_text": col_ddl,
                                "texts": [],
                            }
                        )

            # Reset state
            state = "idle"
            obj_kind = obj_name = obj_parent = None
            obj_start = 0
            obj_lines = []
            paren_depth = 0

        for lineno, raw_line in enumerate(lines, start=1):
            stripped = raw_line.strip()

            if state == "idle":
                if not stripped or stripped.startswith("--"):
                    continue

                # CREATE TABLE
                m = re.match(
                    r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(\w+)",
                    stripped,
                    re.IGNORECASE,
                )
                if m:
                    state = "table"
                    obj_kind = "sql_table"
                    obj_name = m.group(1)
                    obj_parent = None
                    obj_start = lineno
                    obj_lines = [raw_line]
                    paren_depth = raw_line.count("(") - raw_line.count(")")
                    continue

                # CREATE VIEW
                m = re.match(
                    r"CREATE\s+VIEW\s+(?:IF\s+NOT\s+EXISTS\s+)?(\w+)",
                    stripped,
                    re.IGNORECASE,
                )
                if m:
                    state = "semi"
                    obj_kind = "sql_view"
                    obj_name = m.group(1)
                    obj_parent = None
                    obj_start = lineno
                    obj_lines = [raw_line]
                    if ";" in raw_line:
                        _finalize(lineno)
                    continue

                # CREATE [UNIQUE] INDEX
                m = re.match(
                    r"CREATE\s+(?:UNIQUE\s+)?INDEX\s+(?:IF\s+NOT\s+EXISTS\s+)?(\w+)",
                    stripped,
                    re.IGNORECASE,
                )
                if m:
                    on_m = re.search(r"\bON\s+(\w+)", stripped, re.IGNORECASE)
                    state = "semi"
                    obj_kind = "sql_index"
                    obj_name = m.group(1)
                    obj_parent = on_m.group(1) if on_m else None
                    obj_start = lineno
                    obj_lines = [raw_line]
                    if ";" in raw_line:
                        _finalize(lineno)
                    continue

            elif state == "table":
                obj_lines.append(raw_line)
                paren_depth += raw_line.count("(") - raw_line.count(")")
                if paren_depth <= 0:
                    _finalize(lineno)

            elif state == "semi":
                obj_lines.append(raw_line)
                # Resolve ON table for multi-line index definitions
                if obj_kind == "sql_index" and obj_parent is None:
                    on_m = re.search(r"\bON\s+(\w+)", stripped, re.IGNORECASE)
                    if on_m:
                        obj_parent = on_m.group(1)
                if ";" in raw_line:
                    _finalize(lineno)

        return records


# ---------------------------------------------------------------------------
# PythonAstExtractor
# ---------------------------------------------------------------------------


class PythonAstExtractor(LanguageExtractor):
    """
    Extract python_module, python_class, python_function, python_method,
    python_nested_class, and python_nested_function entities from .py files
    using the built-in ast module.

    detection_method = 'python_ast'

    Entity-type assignment rules:
        ClassDef  at module scope           → python_class
        ClassDef  inside class or function  → python_nested_class
        FunctionDef at module scope         → python_function
        FunctionDef inside class            → python_method
        FunctionDef inside function/method  → python_nested_function
    """

    language_name = "python"
    detection_method = "python_ast"

    def supports_path(self, path: Path) -> bool:
        return path.suffix.lower() == ".py"

    def extract_file(self, path: Path, repo_root: Path) -> Optional[List[Dict]]:
        try:
            content = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None

        lines = content.splitlines()
        try:
            tree = ast.parse(content, filename=str(path))
        except SyntaxError:
            return None

        records: List[Dict] = []
        module_qname = _py_module_qname(path, repo_root)
        module_name = module_qname.rsplit(".", 1)[-1] if module_qname else path.stem

        # Module entity — spans the entire file
        module_texts: List[Tuple[str, str]] = []
        module_doc = ast.get_docstring(tree)
        if module_doc:
            module_texts.append(("docstring", module_doc))

        records.append(
            {
                "entity_type": "python_module",
                "name": module_name,
                "qualified_name": module_qname,
                "parent_qualified_name": None,
                "start_line": 1,
                "end_line": len(lines) or 1,
                "detection_method": "python_ast",
                # LOAD-BEARING: `content` is the raw read, so this is the ONE body
                # text whose line endings are not normalised by splitlines() +
                # "\n".join() the way every nested entity's is.  Its hash is kept
                # platform-independent solely by read_text()'s default newline=None,
                # which translates CRLF to LF on the way in.
                #
                # That matters because git's core.autocrlf checks the SAME COMMIT out
                # as CRLF on Windows and LF on Linux.  Read the bytes directly here
                # and two machines would compute different body_sha256 values for one
                # commit — silently falsifying the (repo, commit_sha,
                # extractor_version) join key and the "reproducible from the commit"
                # claim, with no symptom on either machine alone.  Harness DD covers
                # it; a mutation to read_bytes() fails on this entity and no other.
                "body_text": content,
                "texts": module_texts,
                "imports": self._import_observations(tree.body, "module"),
            }
        )

        self._walk(tree.body, module_qname, module_qname, "module", lines, records)
        return records

    @staticmethod
    def _child_stmts(node: ast.AST) -> List[list]:
        """
        Return all direct child statement-lists reachable from a transparent
        container node (if, for, while, with, try, except, finally, else,
        match/case, etc.).

        ClassDef and FunctionDef bodies are handled by the visitor methods;
        this helper is only called for everything else.
        """
        result: List[list] = []
        for _name, value in ast.iter_fields(node):
            if not isinstance(value, list) or not value:
                continue
            first = value[0]
            if isinstance(first, ast.stmt):
                # Direct statement list: if.body, for.body, try.body,
                # try.orelse, try.finalbody, while.body, with.body, etc.
                result.append(value)
            elif isinstance(first, ast.AST) and hasattr(first, "body"):
                # Handler/case lists whose elements carry their own body:
                # try.handlers (ExceptHandler), match.cases (match_case).
                for item in value:
                    body = getattr(item, "body", None)
                    if body:
                        result.append(body)
        return result

    @staticmethod
    def _calls_in_body(stmts: list) -> List[Tuple[str, str, int, int]]:
        """
        Collect all call expressions in stmts as (call_text, call_kind,
        start_line, end_line) tuples.

        Traverses transparent containers (if, for, while, with, try, etc.)
        but stops at nested ClassDef/FunctionDef/AsyncFunctionDef boundaries
        so calls inside nested entities are not double-counted under the
        enclosing entity.
        """
        result: List[Tuple[str, str, int, int]] = []
        worklist: list = list(stmts)
        while worklist:
            node = worklist.pop()
            if isinstance(
                node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
            ):
                continue
            if isinstance(node, ast.Call):
                func = node.func
                is_super_call = False
                if isinstance(func, ast.Name):
                    text, kind = func.id, "name_call"
                elif isinstance(func, ast.Attribute):
                    attr = func.attr
                    val = func.value
                    if (
                        isinstance(val, ast.Call)
                        and isinstance(val.func, ast.Name)
                        and val.func.id == "super"
                    ):
                        text, kind = f"super.{attr}", "super_call"
                        is_super_call = True
                    elif isinstance(val, ast.Name) and val.id == "self":
                        text, kind = f"self.{attr}", "self_call"
                    elif isinstance(val, ast.Name):
                        text, kind = f"{val.id}.{attr}", "attribute_call"
                    else:
                        text, kind = f"<expr>.{attr}", "attribute_call"
                else:
                    text, kind = "<unknown>", "unknown_call"
                result.append((
                    text,
                    kind,
                    node.lineno,
                    getattr(node, "end_lineno", node.lineno),
                ))
                if is_super_call:
                    # Traverse call arguments but skip func.value (the inner
                    # super() sub-call) to avoid emitting a redundant bare
                    # name_call for 'super' alongside the super_call.
                    worklist.extend(node.args)
                    for kw in node.keywords:
                        worklist.append(kw.value)
                else:
                    worklist.extend(ast.iter_child_nodes(node))
            else:
                worklist.extend(ast.iter_child_nodes(node))
        return result

    def _walk(
        self,
        body: list,
        module_qname: str,
        parent_qname: str,
        context: str,
        lines: List[str],
        records: List[Dict],
    ) -> None:
        for node in body:
            if isinstance(node, ast.ClassDef):
                self._visit_class(
                    node, module_qname, parent_qname, context, lines, records
                )
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                self._visit_function(
                    node, module_qname, parent_qname, context, lines, records
                )
            else:
                # Transparent container (if, for, while, with, try, match,
                # etc.) — descend with the same parent_qname and context so
                # any definitions found inside are attributed to the correct
                # enclosing entity, not to the control-flow construct itself.
                for child_body in self._child_stmts(node):
                    self._walk(
                        child_body,
                        module_qname,
                        parent_qname,
                        context,
                        lines,
                        records,
                    )

    def _visit_class(
        self,
        node: ast.ClassDef,
        module_qname: str,
        parent_qname: str,
        context: str,
        lines: List[str],
        records: List[Dict],
    ) -> None:
        qname = f"{parent_qname}.{node.name}"
        entity_type = (
            "python_class" if context == "module" else "python_nested_class"
        )
        start_line = _effective_start_line(node)
        end_line = getattr(node, "end_lineno", node.lineno)
        body_text = "\n".join(lines[start_line - 1 : end_line])
        signature = _extract_py_header(node, lines)

        texts: List[Tuple[str, str]] = [("signature", signature)]
        docstring = ast.get_docstring(node)
        if docstring:
            texts.append(("docstring", docstring))

        records.append(
            {
                "entity_type": entity_type,
                "name": node.name,
                "qualified_name": qname,
                "parent_qualified_name": parent_qname,
                "start_line": start_line,
                "end_line": end_line,
                "detection_method": "python_ast",
                "body_text": body_text,
                "texts": texts,
                "imports": self._import_observations(node.body, "class"),
            }
        )

        # Recurse into the class body; members of a class have context='class'
        self._walk(node.body, module_qname, qname, "class", lines, records)

    def _visit_function(
        self,
        node,  # ast.FunctionDef or ast.AsyncFunctionDef
        module_qname: str,
        parent_qname: str,
        context: str,
        lines: List[str],
        records: List[Dict],
    ) -> None:
        qname = f"{parent_qname}.{node.name}"
        if context == "class":
            entity_type = "python_method"
        elif context == "function":
            entity_type = "python_nested_function"
        else:
            entity_type = "python_function"

        start_line = _effective_start_line(node)
        end_line = getattr(node, "end_lineno", node.lineno)
        body_text = "\n".join(lines[start_line - 1 : end_line])
        signature = _extract_py_header(node, lines)

        texts: List[Tuple[str, str]] = [("signature", signature)]
        docstring = ast.get_docstring(node)
        if docstring:
            texts.append(("docstring", docstring))

        calls = [
            {
                "call_text": ct,
                "call_kind": ck,
                "start_line": sl,
                "end_line": el,
                "confidence": "observed",
            }
            for ct, ck, sl, el in self._calls_in_body(node.body)
        ]

        symbols = [
            {
                "symbol_name": sn,
                "access_kind": ak,
                "scope_hint": sh,
                "start_line": sl,
                "end_line": el,
                "confidence": "observed",
            }
            for sn, ak, sh, sl, el in self._collect_symbol_observations(node)
        ]

        records.append(
            {
                "entity_type": entity_type,
                "name": node.name,
                "qualified_name": qname,
                "parent_qualified_name": parent_qname,
                "start_line": start_line,
                "end_line": end_line,
                "detection_method": "python_ast",
                "body_text": body_text,
                "texts": texts,
                "calls": calls,
                "symbols": symbols,
                "imports": self._import_observations(node.body, "function"),
            }
        )

        # Recurse into the function body; nested items have context='function'
        self._walk(node.body, module_qname, qname, "function", lines, records)

    @staticmethod
    def _import_observations(body: list, import_position: str) -> List[Dict[str, Any]]:
        """
        Every import statement directly owned by this entity, and where it sits.

        Records the MODULE being imported, not merely the name it binds.
        `symbol_observation` stores the binding — so `from pathlib import Path`
        recorded `Path` and lost `pathlib` entirely, which is the wrong half for
        dependency analysis: you pin `pathlib`, not `Path`.

        `import_position` is the datum versholn's `check_imports` rule is enforced
        from.  Note that **'module' and 'class' both execute at import time** — a
        third-party import in a class body is exactly as eager as one at the top of
        the file, and treating only top-level imports as eager would let the rule be
        evaded by indentation.  Only 'function' defers.

        Descends through transparent containers (if/try/with/...) because
        `try: import ujson except ImportError: import json` at the top of a file is
        still module-level.  Stops at a nested def or class, which collects its own.
        """
        out: List[Dict[str, Any]] = []
        stack: list = list(body)
        while stack:
            n = stack.pop(0)

            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue                      # a nested entity owns its own imports

            if isinstance(n, ast.Import):
                for alias in n.names:
                    full = alias.name
                    root = full.split(".")[0]
                    out.append({
                        "module_root":     root,
                        "module_full":     full,
                        "bound_name":      alias.asname or root,
                        "import_position": import_position,
                        "relative_level":  0,
                        "start_line":      n.lineno,
                        "end_line":        getattr(n, "end_lineno", n.lineno),
                        "confidence":      "observed",
                    })
                continue

            if isinstance(n, ast.ImportFrom):
                level = n.level or 0
                module_full = n.module or ""
                # A relative import (`from . import x`) names no distributable
                # package, so it has no root: it can never be a third-party
                # dependency, and recording one would create a false violation.
                root = "" if level else module_full.split(".")[0]
                for alias in n.names:
                    out.append({
                        "module_root":     root,
                        "module_full":     module_full,
                        "bound_name":      alias.asname or alias.name,
                        "import_position": import_position,
                        "relative_level":  level,
                        "start_line":      n.lineno,
                        "end_line":        getattr(n, "end_lineno", n.lineno),
                        "confidence":      "observed",
                    })
                continue

            stack.extend(ast.iter_child_nodes(n))

        return out

    @staticmethod
    def _collect_symbol_observations(
        node,  # ast.FunctionDef or ast.AsyncFunctionDef
    ) -> List[Tuple[str, str, str, int, int]]:
        """
        Collect external/interface symbol observations for a single
        function-like AST node.  Returns a list of
        (symbol_name, access_kind, scope_hint, start_line, end_line).

        Only function-like entities are scoped here; class/module bodies are
        not processed.  Nested function/class definitions are skipped so each
        nested entity collects its own observations without double-counting.

        Persists: params, global/nonlocal decls, import bindings, reads of
        externally-unbound names, writes/deletes to declared global/nonlocal.
        Does NOT persist: ordinary local assignments, loop targets, with-as
        locals, except-handler locals, or their reads.
        """
        result: List[Tuple[str, str, str, int, int]] = []

        # --- Pass 1: collect local binders (used only for noise suppression)
        # These are names that are purely local to this function body and
        # should NOT be persisted as external_read observations.
        local_binders: set = set()
        # Parameters — also persisted; added separately
        global_decls: set = set()
        nonlocal_decls: set = set()
        import_bindings: set = set()

        # Helper: extract simple Name targets from an assignment target tree
        def _names_in_target(t) -> List[str]:
            if isinstance(t, ast.Name):
                return [t.id]
            if isinstance(t, (ast.Tuple, ast.List)):
                names: List[str] = []
                for elt in t.elts:
                    names.extend(_names_in_target(elt))
                return names
            return []

        # Parameters
        params = node.args
        for arg in (
            list(params.args)
            + list(params.posonlyargs)
            + list(params.kwonlyargs)
            + ([params.vararg] if params.vararg else [])
            + ([params.kwarg] if params.kwarg else [])
        ):
            local_binders.add(arg.arg)

        # Walk the direct body (not descending into nested funcs/classes)
        worklist_pass1: list = list(node.body)
        while worklist_pass1:
            n = worklist_pass1.pop()
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue  # nested entity boundary
            if isinstance(n, ast.Global):
                global_decls.update(n.names)
            elif isinstance(n, ast.Nonlocal):
                nonlocal_decls.update(n.names)
            elif isinstance(n, (ast.Import, ast.ImportFrom)):
                for alias in n.names:
                    bound_name = alias.asname if alias.asname else (
                        alias.name.split(".")[0]
                    )
                    import_bindings.add(bound_name)
            elif isinstance(n, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
                # Collect assignment targets for noise suppression.
                # Only add to local_binders when NOT global/nonlocal —
                # those are checked after both passes.
                if isinstance(n, ast.Assign):
                    for tgt in n.targets:
                        for name in _names_in_target(tgt):
                            local_binders.add(name)
                elif isinstance(n, ast.AnnAssign):
                    for name in _names_in_target(n.target):
                        local_binders.add(name)
                elif isinstance(n, ast.AugAssign):
                    for name in _names_in_target(n.target):
                        local_binders.add(name)
            elif isinstance(n, ast.For):
                for name in _names_in_target(n.target):
                    local_binders.add(name)
                worklist_pass1.extend(n.body)
                worklist_pass1.extend(n.orelse)
                continue
            elif isinstance(n, ast.With):
                for item in n.items:
                    if item.optional_vars is not None:
                        for name in _names_in_target(item.optional_vars):
                            local_binders.add(name)
                worklist_pass1.extend(n.body)
                continue
            elif isinstance(n, ast.ExceptHandler):
                if n.name:
                    local_binders.add(n.name)
            # Comprehension targets
            elif isinstance(n, (ast.ListComp, ast.SetComp, ast.GeneratorExp,
                                 ast.DictComp)):
                continue  # skip comprehension internals entirely
            worklist_pass1.extend(ast.iter_child_nodes(n))

        # global/nonlocal names are never treated as pure locals
        local_binders -= global_decls
        local_binders -= nonlocal_decls
        # import bindings are local but handled separately
        local_binders -= import_bindings

        # --- Pass 2: emit observations
        # Parameters → param
        for arg in (
            list(params.args)
            + list(params.posonlyargs)
            + list(params.kwonlyargs)
            + ([params.vararg] if params.vararg else [])
            + ([params.kwarg] if params.kwarg else [])
        ):
            result.append((
                arg.arg, "param", "param",
                arg.lineno, getattr(arg, "end_lineno", arg.lineno),
            ))

        # Body walk for declarations, imports, reads, and global/nonlocal
        # writes/deletes
        worklist_pass2: list = list(node.body)
        while worklist_pass2:
            n = worklist_pass2.pop()
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue  # nested entity boundary

            if isinstance(n, ast.Global):
                for name in n.names:
                    result.append((
                        name, "global_decl", "global",
                        n.lineno, getattr(n, "end_lineno", n.lineno),
                    ))
                # don't recurse — no child nodes of interest on Global
                continue

            if isinstance(n, ast.Nonlocal):
                for name in n.names:
                    result.append((
                        name, "nonlocal_decl", "nonlocal",
                        n.lineno, getattr(n, "end_lineno", n.lineno),
                    ))
                continue

            if isinstance(n, (ast.Import, ast.ImportFrom)):
                for alias in n.names:
                    bound_name = alias.asname if alias.asname else (
                        alias.name.split(".")[0]
                    )
                    result.append((
                        bound_name, "import_write", "import",
                        n.lineno, getattr(n, "end_lineno", n.lineno),
                    ))
                continue  # don't walk into import sub-nodes

            if isinstance(n, (ast.Assign, ast.AugAssign)):
                # Only persist writes to global/nonlocal targets
                targets = n.targets if isinstance(n, ast.Assign) else [n.target]
                for tgt in targets:
                    if isinstance(tgt, ast.Name):
                        nm = tgt.id
                        if nm in global_decls:
                            result.append((
                                nm, "global_write", "global",
                                n.lineno, getattr(n, "end_lineno", n.lineno),
                            ))
                        elif nm in nonlocal_decls:
                            result.append((
                                nm, "nonlocal_write", "nonlocal",
                                n.lineno, getattr(n, "end_lineno", n.lineno),
                            ))
                # Fall through to recurse on the value expression

            if isinstance(n, ast.Delete):
                for tgt in n.targets:
                    if isinstance(tgt, ast.Name):
                        nm = tgt.id
                        if nm in global_decls:
                            result.append((
                                nm, "global_delete", "global",
                                n.lineno, getattr(n, "end_lineno", n.lineno),
                            ))
                        elif nm in nonlocal_decls:
                            result.append((
                                nm, "nonlocal_delete", "nonlocal",
                                n.lineno, getattr(n, "end_lineno", n.lineno),
                            ))

            if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load):
                nm = n.id
                # Skip names that are purely local binders or import bindings
                if nm in local_binders or nm in import_bindings:
                    pass  # local — suppress
                elif nm in global_decls:
                    result.append((
                        nm, "external_read", "global",
                        n.lineno, getattr(n, "end_lineno", n.lineno),
                    ))
                elif nm in nonlocal_decls:
                    result.append((
                        nm, "external_read", "nonlocal",
                        n.lineno, getattr(n, "end_lineno", n.lineno),
                    ))
                else:
                    result.append((
                        nm, "external_read", "external_or_unknown",
                        n.lineno, getattr(n, "end_lineno", n.lineno),
                    ))
                continue  # Name has no child nodes worth visiting

            worklist_pass2.extend(ast.iter_child_nodes(n))

        return result


def _default_extractors() -> List[LanguageExtractor]:
    """The extractors, in priority order.  One definition, used everywhere."""
    return [
        SqlSchemaExtractor(),
        PythonAstExtractor(),
    ]


class CodeScanner:
    """
    Walks a path, dispatches each file to the first matching LanguageExtractor,
    and persists all observations (locations, hashes, texts, drift events) to
    CodeIndexDb.
    """

    def __init__(
        self,
        db: CodeIndexDb,
        branch_id: int,
        extractors: List[LanguageExtractor],
        repo_root: Path,
    ) -> None:
        self.db = db
        self.branch_id = branch_id
        self.extractors = extractors
        self.repo_root = repo_root
        # Per-file git provenance, computed once per scan (see _git_file_provenance).
        self.file_provenance: Dict[str, Tuple[str, str]] = {}
        self.provenance_known: bool = False

    def _find_extractor(self, path: Path) -> Optional[LanguageExtractor]:
        for ext in self.extractors:
            if ext.supports_path(path):
                return ext
        return None

    def scan(self, path: Path) -> Tuple[int, int, int, int]:
        """
        Scan path (file or directory tree).
        Returns (scan_run_id, files_scanned, entities_observed, drifts_detected).
        If an exception escapes mid-scan, the scan_run is marked 'failed'
        rather than being left 'running'.
        """
        commit_sha, _repo_tree_state = _get_git_provenance(self.repo_root)

        self.file_provenance = _git_file_provenance(self.repo_root) or {}
        self.provenance_known = _git_tracked_files(self.repo_root) is not None
        file_provenance = self.file_provenance
        provenance_known = self.provenance_known

        # tree_state is DERIVED from the files this run actually indexes, not asked
        # of git separately.  The question it answers is "is what I indexed
        # reproducible from commit_sha?", so only the indexed files can answer it:
        # a modification to a file this scan never touched is irrelevant to the
        # facts this scan produced.
        candidates = (
            [path] if path.is_file()
            else _collect_files(path, self.repo_root)
        )
        sources = [p for p in candidates if self._find_extractor(p) is not None]

        if not provenance_known:
            tree_state = "unknown"
        else:
            states = []
            for p in sources:
                rel = _repo_relative_path(p, self.repo_root)
                states.append(file_provenance.get(rel, ("untracked", ""))[0])

            if any(s == "untracked" for s in states):
                # Only an explicit single-file scan can reach here: a directory scan
                # never indexes untracked files.  Honour the instruction — but be
                # honest, because the index now holds a file that is not in the
                # commit at all.
                tree_state = "dirty"
                for p, s in zip(sources, states):
                    if s == "untracked":
                        print(
                            f"warning: {p} is not tracked by git; indexing it makes "
                            f"this index unreproducible from "
                            f"{commit_sha[:12] or 'HEAD'}",
                            file=sys.stderr,
                        )
            elif any(s == "modified" for s in states):
                tree_state = "dirty"
            else:
                tree_state = "clean"

        scan_run_id = self.db.create_scan_run(
            self.branch_id, commit_sha=commit_sha, tree_state=tree_state
        )
        try:
            return self._scan_body(path, scan_run_id)
        except Exception:
            self.db.fail_scan_run(scan_run_id)
            raise

    def _scan_body(
        self, path: Path, scan_run_id: int
    ) -> Tuple[int, int, int, int]:
        db = self.db
        branch_id = self.branch_id

        # Record this DB as the live branch artifact on every scan.
        db.upsert_branch_artifact(
            branch_id, "live_db", self.db.db_path.as_posix()
        )

        files_scanned = 0
        entities_observed = 0
        drifts_detected = 0

        # The tracked-file list is a property of the REPO, not of the subdirectory
        # being scanned, so it must be asked for at the repo root and then filtered
        # to the scan prefix.
        candidates = (
            [path] if path.is_file()
            else _collect_files(path, self.repo_root)
        )

        # Track source_file IDs touched this run (for vanished-file detection).
        scanned_file_ids: set = set()

        for file_path in candidates:
            extractor = self._find_extractor(file_path)
            if extractor is None:
                continue

            files_scanned += 1
            rel_path = _repo_relative_path(file_path, self.repo_root)
            file_hash = _hash_file(file_path)

            # Extract first.  Only update source_file freshness metadata when
            # extraction succeeds.  A failed extraction (returns None) must not
            # refresh file_hash or last_scan_run_id — the file should stay
            # stale so a future scan attempt is not silently skipped.
            records = extractor.extract_file(file_path, self.repo_root)
            if records is None:
                print(
                    f"warning: extraction failed, skipping freshness update: "
                    f"{rel_path}",
                    file=sys.stderr,
                )
                # If a previous successful scan created a source_file row,
                # preserve its ID so the vanished-file detector below does not
                # mistake this file for one that was deleted from disk.
                existing_sf_id = db.get_source_file_id(branch_id, rel_path)
                if existing_sf_id is not None:
                    scanned_file_ids.add(existing_sf_id)
                continue

            file_state, blob_sha = self.file_provenance.get(
                rel_path,
                ("untracked" if self.provenance_known else "unknown", ""),
            )
            source_file_id = db.upsert_source_file(
                branch_id,
                rel_path,
                file_hash,
                extractor.language_name,
                scan_run_id,
                file_state=file_state,
                blob_sha=blob_sha,
            )
            scanned_file_ids.add(source_file_id)

            # Map qualified_name → entity_id so child records can resolve
            # their parent_entity_id in a single forward pass.
            qname_to_id: Dict[str, int] = {}
            seen_ids: set = set()

            for rec in records:
                pqname = rec.get("parent_qualified_name")
                parent_entity_id = qname_to_id.get(pqname) if pqname else None

                entity_id, is_new, was_restored = db.upsert_entity(
                    branch_id,
                    rec["entity_type"],
                    rec["name"],
                    rec["qualified_name"],
                    parent_entity_id,
                )
                qname_to_id[rec["qualified_name"]] = entity_id
                seen_ids.add(entity_id)
                entities_observed += 1

                db.insert_entity_location(
                    entity_id,
                    source_file_id,
                    scan_run_id,
                    rec["start_line"],
                    rec["end_line"],
                    rec["detection_method"],
                )

                for call in rec.get("calls", []):
                    db.insert_call_observation(
                        entity_id,
                        source_file_id,
                        scan_run_id,
                        call["call_text"],
                        call["call_kind"],
                        call["start_line"],
                        call["end_line"],
                        call["confidence"],
                    )

                for sym in rec.get("symbols", []):
                    db.insert_symbol_observation(
                        entity_id,
                        source_file_id,
                        scan_run_id,
                        sym["symbol_name"],
                        sym["access_kind"],
                        sym["scope_hint"],
                        sym["start_line"],
                        sym["end_line"],
                        sym["confidence"],
                    )

                for imp in rec.get("imports", []):
                    db.insert_import_observation(
                        entity_id,
                        source_file_id,
                        scan_run_id,
                        imp["module_root"],
                        imp["module_full"],
                        imp["bound_name"],
                        imp["import_position"],
                        imp["relative_level"],
                        imp["start_line"],
                        imp["end_line"],
                        imp["confidence"],
                    )

                for text_kind, text_body in rec.get("texts", []):
                    if text_body:
                        db.upsert_entity_text(entity_id, text_kind, text_body)

                new_hash = _hash_text(rec["body_text"])
                prev_hash = db.get_latest_entity_hash(entity_id, "body_sha256")
                db.insert_entity_hash(entity_id, scan_run_id, "body_sha256", new_hash)

                # Emit signature_sha256 when the entity has a signature text.
                # Used by v_text_callable_current to detect that an approval
                # is stale when the argument list or return type has changed.
                sig_text = ""
                for _tk, _tb in rec.get("texts", []):
                    if _tk == "signature":
                        sig_text = _tb or ""
                        break
                if sig_text:
                    db.insert_entity_hash(
                        entity_id, scan_run_id, "signature_sha256",
                        _hash_text(sig_text)
                    )

                if prev_hash is None:
                    # First observation — always 'added'
                    db.insert_drift_event(
                        entity_id, scan_run_id, "added", None, new_hash
                    )
                    drifts_detected += 1
                elif was_restored:
                    # Entity was removed in a prior scan and is observed again.
                    db.insert_drift_event(
                        entity_id, scan_run_id, "restored", prev_hash, new_hash
                    )
                    drifts_detected += 1
                elif prev_hash != new_hash:
                    db.insert_drift_event(
                        entity_id, scan_run_id, "changed", prev_hash, new_hash
                    )
                    drifts_detected += 1

            # Detect entities that vanished from this file since the last scan.
            prev_ids = db.get_active_entity_ids_for_file(source_file_id, scan_run_id)
            for entity_id in prev_ids:
                if entity_id not in seen_ids:
                    prev_hash = db.get_latest_entity_hash(entity_id, "body_sha256")
                    db.mark_entity_removed(entity_id)
                    db.insert_drift_event(
                        entity_id, scan_run_id, "removed", prev_hash, None
                    )
                    drifts_detected += 1

            db.commit()

        # For directory scans: detect previously scanned files that no longer
        # exist on disk under the scan path.
        if path.is_dir():
            if path.resolve() == self.repo_root.resolve():
                prefix = ""
            else:
                prefix = _repo_relative_path(path, self.repo_root).rstrip("/") + "/"
            prev_file_ids = db.get_source_file_ids_for_branch_under_prefix(
                branch_id, prefix
            )
            for sf_id in prev_file_ids:
                if sf_id not in scanned_file_ids:
                    prev_active_ids = db.get_active_entity_ids_for_file(
                        sf_id, scan_run_id
                    )
                    for entity_id in prev_active_ids:
                        prev_hash = db.get_latest_entity_hash(
                            entity_id, "body_sha256"
                        )
                        db.mark_entity_removed(entity_id)
                        db.insert_drift_event(
                            entity_id, scan_run_id, "removed", prev_hash, None
                        )
                        drifts_detected += 1
            db.commit()

        self._rebuild_call_edges(db, scan_run_id)

        db.finish_scan_run(scan_run_id, files_scanned, entities_observed, drifts_detected)
        return scan_run_id, files_scanned, entities_observed, drifts_detected

    # ------------------------------------------------------------------
    # The call graph (roadmap step 7)
    #
    # Turns raw call SITES (call_observation: "a call to `foo` appears here") into
    # call EDGES (call_edge: "this entity calls that entity, and here is how we
    # know").  The distinction matters: a site is a fact about text, an edge is a
    # claim about behaviour, and the second needs provenance the first does not.
    #
    # The resolver is deliberately TIMID.  Per FACTORY.md §5 the reachable set must
    # be an OVER-approximation: where the analysis is unsure it must widen, never
    # narrow.  So anything it cannot bind with confidence is recorded as
    # `unresolved` — which a reachability query must treat as "could reach anything
    # in the target module" — rather than being dropped or guessed at.  Dropping an
    # edge is the one unrecoverable error: it silently shrinks the reachable set,
    # and the failure has no symptom until production.
    # ------------------------------------------------------------------

    @staticmethod
    def _rebuild_call_edges(db: "CodeIndexDb", scan_run_id: int) -> None:
        """
        Regenerate the statically-derived call edges for this repo.

        **Scoped to provenance IN ('resolved', 'unresolved').**  Edges a human
        asserted or an AI inferred are curated data — a judgment made with the code
        in front of you that no analyser can reproduce — and this pass is
        structurally incapable of destroying them, exactly as a regeneration pass
        cannot overwrite a curated annotation.
        """
        import builtins as _builtins

        db.delete_generated_call_edges()

        entities = db.query(
            "SELECT entity_id, qualified_name, entity_type FROM v_entity_current"
        )
        by_qname: Dict[str, Dict[str, Any]] = {}
        module_qnames: List[str] = []
        for row in entities:
            by_qname[row["qualified_name"]] = {
                "entity_id":   row["entity_id"],
                "entity_type": row["entity_type"],
            }
            if row["entity_type"] == "python_module":
                module_qnames.append(row["qualified_name"])
        # Longest first: for `pkg` and `pkg.mod`, a caller in `pkg.mod.f` belongs to
        # `pkg.mod`, not `pkg`.
        module_qnames.sort(key=len, reverse=True)
        builtin_names = frozenset(dir(_builtins))

        def enclosing_module(qname: str) -> str:
            for m in module_qnames:
                if qname == m or qname.startswith(m + "."):
                    return m
            return ""

        sites = db.query(
            "SELECT co.id AS site_id, co.caller_entity_id, co.call_text, co.call_kind, "
            "       ce.qualified_name AS caller_qualified_name, "
            "       ce.entity_type AS caller_entity_type "
            "FROM call_observation co "
            "JOIN code_entity ce ON ce.id = co.caller_entity_id "
            "WHERE ce.lifecycle_status = 'active' AND co.scan_run_id = ?",
            (scan_run_id,),
        )

        seen: set = set()
        for site in sites:
            caller_id = site["caller_entity_id"]
            caller_qname = site["caller_qualified_name"]
            text = site["call_text"] or ""
            kind = site["call_kind"]

            callee_id: Optional[int] = None
            resolution = ""

            if kind == "self_call" and text.startswith("self."):
                # `self.X` inside a method binds to X on the enclosing class.  Only
                # the class the method is defined in is consulted: following an
                # inheritance chain needs base-class resolution this pass does not
                # do, and guessing would risk binding to the WRONG method, which
                # narrows wrongly.  A miss stays `unresolved`, which is safe.
                attr = text.split(".", 1)[1]
                if site["caller_entity_type"] == "python_method":
                    enclosing_class = caller_qname.rsplit(".", 1)[0]
                    target = by_qname.get(f"{enclosing_class}.{attr}")
                    if target is not None:
                        callee_id = target["entity_id"]
                        resolution = "self_method"

            elif kind == "name_call" and text and text.isidentifier():
                # A nested function shadows a module-level name of the same spelling,
                # so look inside the caller first.
                nested = by_qname.get(f"{caller_qname}.{text}")
                if nested is not None:
                    callee_id = nested["entity_id"]
                    resolution = "nested"
                else:
                    module = enclosing_module(caller_qname)
                    target = by_qname.get(f"{module}.{text}") if module else None
                    if target is not None:
                        callee_id = target["entity_id"]
                        resolution = "same_module"
                    elif text in builtin_names:
                        # Fully known, and deliberately NOT an edge into this repo:
                        # `len` reaches no code here.  Recorded as resolved with no
                        # callee so it is visibly accounted for rather than looking
                        # like something the resolver failed on.
                        resolution = "builtin"

            provenance = "resolved" if resolution else "unresolved"

            # One edge per (caller, callee-or-hint): a function calling `helper()`
            # eleven times is one edge in the graph, not eleven.
            key = (caller_id, callee_id, "" if callee_id else text, provenance)
            if key in seen:
                continue
            seen.add(key)

            db.insert_call_edge(
                caller_id, callee_id, text, provenance, resolution, scan_run_id
            )

        db.commit()


# ---------------------------------------------------------------------------
# CodeIntelDbUnionConnection
# ---------------------------------------------------------------------------


class CodeIntelDbUnionConnection:
    """
    A read-only, multi-repo union connection over one or more codeintel
    SQLite databases.

    Public API resembles a database connection::

        conn = CodeIntelDbUnionConnection(repos)
        conn.execute(sql, params)   # returns self
        conn.fetchall()             # returns list[dict]
        conn.query(sql, params)     # execute + fetchall
        conn.close()                # lifecycle hook
        conn.diagnose()             # repo/db status information
        conn.cursor()               # raises NotImplementedError

    Each element of ``repos`` is a dict with string keys:

        name     — human-readable repo name
        root     — repo root path (str or Path)
        db_path  — path to the repo's SQLite database file

    Repo metadata is automatically injected as named parameters into every
    query.  User SQL may reference them as ``:__repo_name``,
    ``:__repo_root``, ``:__repo_db_path``, and ``:__repo_key``.  Params
    must be a dict (not a positional tuple) to reference these names.

    SQL support
    -----------
    SELECT and WITH are accepted.  The following are rejected:

        INSERT, UPDATE, DELETE, REPLACE, CREATE, DROP, ALTER,
        VACUUM, PRAGMA, ATTACH, DETACH, multiple statements.

    This is a limitation of the current execution engine, not necessarily
    a limitation of the future API.

    Current implementation
    ----------------------
    - Read-only (URI ``mode=ro`` + readonly authorizer).
    - One repo DB opened per query; rows merged in Python.

    Future implementations may support ATTACH batching, materialised
    unions, caches, and richer SQL.
    """

    _REJECT_KW_RE = re.compile(
        r"^\s*(?:INSERT|UPDATE|DELETE|REPLACE|CREATE|DROP|ALTER"
        r"|VACUUM|PRAGMA|ATTACH|DETACH)\b",
        re.IGNORECASE,
    )
    # A semicolon followed by any non-whitespace signals a second statement.
    _MULTI_STMT_RE = re.compile(r";\s*\S")

    def __init__(self, repos: List[Dict[str, Any]]) -> None:
        self._repos: List[Dict[str, Any]] = list(repos)
        self._last_rows: List[Dict] = []

    # ------------------------------------------------------------------
    # Public API

    def execute(self, sql: str, params=None) -> "CodeIntelDbUnionConnection":
        """Execute sql against all repos; store merged rows; return self."""
        self._assert_supported_sql(sql)
        self._last_rows = self._execute_map_reduce_select(sql, params)
        return self

    def fetchall(self) -> List[Dict]:
        """Return rows from the last execute() call."""
        return self._last_rows

    def query(self, sql: str, params=None) -> List[Dict]:
        """Execute sql and return rows (execute + fetchall)."""
        return self.execute(sql, params).fetchall()

    def close(self) -> None:
        """Lifecycle hook; releases no resources in the current implementation."""

    def diagnose(self) -> Dict[str, Any]:
        """Return per-repo status information (name, root, db_path, repo_key, db_exists, db_size)."""
        entries: List[Dict[str, Any]] = []
        for repo in self._repos:
            db_path = self._repo_value(repo, "db_path")
            p = Path(db_path) if db_path else None
            db_exists = bool(p and p.exists())
            entries.append(
                {
                    "name":     self._repo_value(repo, "name"),
                    "root":     self._repo_value(repo, "root"),
                    "db_path":  db_path,
                    "repo_key": self._repo_key(repo),
                    "db_exists": db_exists,
                    "db_size":  p.stat().st_size if db_exists and p else None,
                }
            )
        return {"repos": entries}

    def cursor(self):
        """Not supported; use execute(), fetchall(), or query() instead."""
        raise NotImplementedError(
            "CodeIntelDbUnionConnection does not expose a raw cursor. "
            "Use execute(), fetchall(), or query() instead."
        )

    # ------------------------------------------------------------------
    # Private: SQL safety

    @classmethod
    def _assert_supported_sql(cls, sql: str) -> None:
        """Raise ValueError for disallowed SQL or multiple statements.

        Note: this guard is a limitation of the current execution engine,
        not necessarily the future API.
        """
        stripped = sql.strip()
        if not stripped:
            raise ValueError("SQL statement is empty")

        # Reject multiple statements (semicolon followed by non-whitespace)
        if cls._MULTI_STMT_RE.search(stripped):
            raise ValueError(
                "Multiple SQL statements are not supported in this execution engine"
            )

        # Allow only SELECT and WITH
        first_kw_m = re.match(r"^\s*(\w+)", stripped, re.IGNORECASE)
        if first_kw_m:
            kw = first_kw_m.group(1).upper()
            if kw not in ("SELECT", "WITH"):
                raise ValueError(
                    f"SQL keyword {kw!r} is not supported. "
                    "Only SELECT and WITH are accepted in this execution engine."
                )

    # ------------------------------------------------------------------
    # Private: execution

    def _execute_map_reduce_select(self, sql: str, params) -> List[Dict]:
        """Query each repo independently and merge the resulting rows."""
        rows: List[Dict] = []
        for repo in self._repos:
            rows.extend(self._query_one_repo(repo, sql, params))
        return rows

    def _query_one_repo(
        self, repo: Dict[str, Any], sql: str, params
    ) -> List[Dict]:
        """Open repo's DB read-only, execute sql, return list[dict]."""
        db_path = self._repo_value(repo, "db_path")
        uri = self._readonly_sqlite_uri(db_path)
        conn = sqlite3.connect(uri, uri=True)
        conn.row_factory = sqlite3.Row
        self._install_readonly_authorizer(conn)
        try:
            merged = self._prepare_repo_params(repo, params)
            cur = conn.execute(sql, merged)
            return [dict(row) for row in cur.fetchall()]
        finally:
            conn.close()

    def _prepare_repo_params(
        self, repo: Dict[str, Any], user_params
    ) -> object:
        """
        Return a params object suitable for sqlite3.execute().

        If user_params is None or a dict, inject repo metadata named params
        (__repo_name, __repo_root, __repo_db_path) into a new dict and return
        it.  If user_params is a positional sequence, return it unchanged
        (repo metadata is not available as named params in that case).
        """
        meta: Dict[str, str] = {
            "__repo_name":    self._repo_value(repo, "name"),
            "__repo_root":    self._repo_value(repo, "root"),
            "__repo_db_path": self._repo_value(repo, "db_path"),
            "__repo_key":     self._repo_key(repo),
        }
        if user_params is None:
            return meta
        if isinstance(user_params, dict):
            merged = dict(user_params)
            merged.update(meta)
            return merged
        # Positional params (tuple/list) — pass through unchanged.
        return user_params

    @staticmethod
    def _repo_key(repo: object) -> str:
        """Return a compact, stable identifier for *repo*.

        Priority:
        1. ``repo.repo_key`` (attribute access)
        2. ``repo["repo_key"]`` (dict access)
        3. SHA-256 of normalised ``repo_root`` path — first 16 hex chars
        4. SHA-256 of normalised ``repo_db_path`` — first 16 hex chars
        5. Empty string if nothing is available

        The derivation is deterministic: the same path always yields the
        same key within a Python process and across runs.
        """
        import hashlib as _hashlib

        # 1 & 2 — explicit key
        if isinstance(repo, dict):
            explicit = repo.get("repo_key")
        else:
            explicit = getattr(repo, "repo_key", None)
        if explicit is not None and explicit != "":
            return str(explicit)

        # 3 & 4 — derive from root, then db_path
        for attr in ("root", "db_path", "codeintel_db_path"):
            if isinstance(repo, dict):
                raw = repo.get(attr)
            else:
                raw = getattr(repo, attr, None)
            if raw:
                norm = str(Path(raw).resolve())
                return _hashlib.sha256(norm.encode()).hexdigest()[:16]
        return ""

    @staticmethod
    def _repo_value(repo: object, key: str) -> str:
        """Return the value for ``key`` from a repo dict or repo object.

        Supports both dict-style (``repo["key"]``) and attribute-style
        (``repo.key``) access so that plain dicts and gateway repo objects
        work interchangeably.

        Special case: when ``key`` is ``"db_path"`` and the repo has no
        ``db_path`` field, ``codeintel_db_path`` is tried as a fallback.
        This lets gateway objects that expose ``codeintel_db_path`` be used
        without renaming.
        """
        keys_to_try = [key]
        if key == "db_path":
            keys_to_try.append("codeintel_db_path")

        for k in keys_to_try:
            # Dict-style access
            if isinstance(repo, dict):
                v = repo.get(k)
            else:
                v = getattr(repo, k, None)
            if v is not None and v != "":
                return str(v)
        return ""

    @staticmethod
    def _readonly_sqlite_uri(db_path: str) -> str:
        """Return a read-only SQLite URI for db_path."""
        p = Path(db_path).resolve().as_posix()
        # as_posix() on Windows yields 'C:/...' (no leading slash);
        # SQLite URI requires three slashes for absolute paths on all platforms.
        if not p.startswith("/"):
            p = "/" + p
        return f"file://{p}?mode=ro"

    @staticmethod
    def _install_readonly_authorizer(conn: sqlite3.Connection) -> None:
        """
        Install a SQLite authorizer that permits only read-related actions.

        Provides defence-in-depth on top of the URI mode=ro flag.
        """
        _ALLOWED = frozenset({
            sqlite3.SQLITE_SELECT,
            sqlite3.SQLITE_READ,
            sqlite3.SQLITE_FUNCTION,
        })

        def _authorizer(action, arg1, arg2, db_name, trigger_name):
            return sqlite3.SQLITE_OK if action in _ALLOWED else sqlite3.SQLITE_DENY

        conn.set_authorizer(_authorizer)


# ---------------------------------------------------------------------------
# CLI helpers
# ---------------------------------------------------------------------------


def _open_db(
    require_existing: bool = False,
    *,
    db_path: str = "",
    target: Optional[Path] = None,
    for_write: bool = False,
) -> CodeIndexDb:
    """
    Open the database a command should act on.

    db_path  — explicit override, used exactly as given.
    target   — the scan/source path, for commands that have one.  Commands with
               no repository target omit it and anchor on the cwd.
    for_write — refuse to open databases that must not be written to (see
               CodeIndexDb.writable_refusal).
    """
    resolved = _resolve_db_path(db_path, target)
    if require_existing and not resolved.exists():
        raise CommandError(
            f"no database found at {resolved}.  "
            f"Run:  python codeintel.py scan <path>"
        )

    db = CodeIndexDb(resolved)

    if for_write:
        refusal = db.writable_refusal()
        if refusal is not None:
            db.close()
            raise CommandError(refusal)

    return db


# ---------------------------------------------------------------------------
# Published command registry
#
# Published commands are ordinary named-argument callables.  CLI, MCP, chat,
# and REPL are all transports/adapters over the same callable.
#
# The registry is built from an explicit PUBLISHED_COMMANDS mapping; the first
# key for each unique callable becomes the canonical command name, and any
# subsequent keys for the same callable are registered as aliases.
#
# CLI parsing rules (no eval is used):
#   str / int / float / bool  — one positional token each
#   list / dict               — parsed with json.loads
#   Optional[X]               — "none"/"null"/"" → None, else converts as X
#   --name value              — keyword override for any parameter
#   --flag                    — bare flag treated as boolean true
# ---------------------------------------------------------------------------

_NONE_TYPE = type(None)


class CommandError(Exception):
    """Raised when command-line arguments cannot be bound to a command."""


def _parse_bool(raw: str) -> bool:
    low = raw.strip().lower()
    if low in ("1", "true", "yes", "y", "on"):
        return True
    if low in ("0", "false", "no", "n", "off"):
        return False
    raise CommandError(f"invalid boolean value: {raw!r}")


def _convert_scalar(raw: str, scalar_type: object) -> object:
    if scalar_type is str:
        return raw
    if scalar_type is int:
        try:
            return int(raw)
        except ValueError:
            raise CommandError(f"invalid integer value: {raw!r}")
    if scalar_type is float:
        try:
            return float(raw)
        except ValueError:
            raise CommandError(f"invalid float value: {raw!r}")
    if scalar_type is bool:
        return _parse_bool(raw)
    # Unknown scalar — pass the raw string through unchanged.
    return raw


def _convert_value(raw: str, annotation: object) -> object:
    if annotation is inspect.Parameter.empty or annotation is str:
        return raw

    origin = typing.get_origin(annotation)
    args = typing.get_args(annotation)

    # Optional[X] / Union[X, None]
    if origin is typing.Union:
        non_none = [a for a in args if a is not _NONE_TYPE]
        if len(args) == 2 and len(non_none) == 1:
            if raw.strip().lower() in ("none", "null", ""):
                return None
            return _convert_scalar(raw, non_none[0])
        raise CommandError(f"unsupported Union annotation: {annotation!r}")

    # list via JSON
    if annotation is list or origin is list:
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise CommandError(f"invalid JSON list: {exc}")
        if not isinstance(parsed, list):
            raise CommandError("expected a JSON list value")
        return parsed

    # dict via JSON
    if annotation is dict or origin is dict:
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise CommandError(f"invalid JSON object: {exc}")
        if not isinstance(parsed, dict):
            raise CommandError("expected a JSON object value")
        return parsed

    return _convert_scalar(raw, annotation)


def _annotation_name(annotation: object) -> str:
    if annotation is inspect.Parameter.empty:
        return "str"

    origin = typing.get_origin(annotation)
    if origin is typing.Union:
        args = typing.get_args(annotation)
        non_none = [a for a in args if a is not _NONE_TYPE]
        if len(args) == 2 and len(non_none) == 1:
            return f"Optional[{_annotation_name(non_none[0])}]"
        return " | ".join(_annotation_name(a) for a in args)
    if origin is list:
        sub = typing.get_args(annotation)
        return f"List[{_annotation_name(sub[0])}]" if sub else "list"
    if origin is dict:
        return "dict"
    if hasattr(annotation, "__name__"):
        return annotation.__name__
    return str(annotation).replace("typing.", "")


def _parse_docstring(func: Callable) -> Tuple[str, str]:
    """Return (summary, long_description) from a function's docstring."""
    doc = inspect.getdoc(func) or ""
    lines = doc.splitlines()
    summary = ""
    summary_idx = -1
    for i, line in enumerate(lines):
        if line.strip():
            summary = line.strip()
            summary_idx = i
            break
    if summary_idx < 0:
        return "", ""
    remaining = lines[summary_idx + 1:]
    while remaining and not remaining[0].strip():
        remaining.pop(0)
    long_description = "\n".join(remaining).strip()
    return summary, long_description


class _CommandSpec:
    """Introspected metadata for a single published command."""

    def __init__(
        self,
        name: str,
        func: Callable,
        aliases: Tuple[str, ...] = (),
    ) -> None:
        self.name = name
        self.func = func
        self.aliases = aliases
        self.summary, self.long_description = _parse_docstring(func)
        self.params = [
            p
            for p in inspect.signature(func).parameters.values()
            if p.kind
            in (
                inspect.Parameter.POSITIONAL_ONLY,
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                inspect.Parameter.KEYWORD_ONLY,
            )
        ]

    def describe(self) -> Dict[str, Any]:
        parameters = []
        for p in self.params:
            has_default = p.default is not inspect.Parameter.empty
            parameters.append(
                {
                    "name": p.name,
                    "type": _annotation_name(p.annotation),
                    "required": not has_default,
                    "default": p.default if has_default else None,
                    "kind": p.kind.name.lower(),
                }
            )
        return {
            "command": self.name,
            "aliases": list(self.aliases),
            "parameters": parameters,
            "summary": self.summary,
            "long_description": self.long_description,
        }


class PublishedCommandRegistry:
    """
    Lightweight registry that publishes named commands and runs them from
    sys.argv-style argument lists.

    Built from an explicit PUBLISHED_COMMANDS mapping; the first key for each
    unique callable becomes the canonical command name, and subsequent keys
    for the same callable are registered as aliases.
    """

    def __init__(self) -> None:
        self._specs: Dict[str, _CommandSpec] = {}
        self._aliases: Dict[str, str] = {}

    @classmethod
    def from_mapping(
        cls, mapping: Dict[str, Callable]
    ) -> "PublishedCommandRegistry":
        """
        Build a registry from an explicit name→callable mapping.

        The first key for each unique callable becomes the canonical command
        name; subsequent keys for the same callable are registered as aliases.
        """
        registry = cls()

        # First pass: collect canonical name and aliases per function.
        func_to_canonical: Dict[int, str] = {}
        func_to_aliases: Dict[int, List[str]] = {}
        for name, func in mapping.items():
            fid = id(func)
            if fid not in func_to_canonical:
                func_to_canonical[fid] = name
                func_to_aliases[fid] = []
            else:
                func_to_aliases[fid].append(name)

        # Second pass: register in first-occurrence order.
        seen: set = set()
        for name, func in mapping.items():
            fid = id(func)
            if fid in seen:
                continue
            seen.add(fid)
            canonical = func_to_canonical[fid]
            aliases = tuple(func_to_aliases[fid])
            spec = _CommandSpec(canonical, func, aliases)
            registry._specs[canonical] = spec
            for alias in aliases:
                registry._aliases[alias] = canonical

        return registry

    def resolve(self, token: str) -> Optional[_CommandSpec]:
        if token in self._specs:
            return self._specs[token]
        canonical = self._aliases.get(token)
        return self._specs[canonical] if canonical is not None else None

    def names(self) -> List[str]:
        return list(self._specs)

    def specs(self) -> List[_CommandSpec]:
        return [self._specs[n] for n in self.names()]

    @staticmethod
    def _parse_argv(
        rest: List[str],
    ) -> Tuple[List[str], Dict[str, str]]:
        """Split argv into positional tokens and --key value kwargs."""
        positional: List[str] = []
        kwargs: Dict[str, str] = {}
        i = 0
        while i < len(rest):
            token = rest[i]
            if token.startswith("--"):
                key = token[2:]
                if i + 1 < len(rest) and not rest[i + 1].startswith("--"):
                    kwargs[key] = rest[i + 1]
                    i += 2
                else:
                    # Bare --flag → boolean true
                    kwargs[key] = "true"
                    i += 1
            else:
                positional.append(token)
                i += 1
        return positional, kwargs

    def _bind(
        self, spec: _CommandSpec, rest: List[str]
    ) -> Dict[str, object]:
        """Bind argv tokens to the function's named parameters.

        POSITIONAL_ONLY and POSITIONAL_OR_KEYWORD params may consume
        positional CLI tokens (in signature order) or be supplied as
        --name value.  KEYWORD_ONLY params (defined after * in the
        signature) must be supplied as --name value; they never consume
        a bare positional token.
        """
        positional, kwargs = self._parse_argv(rest)
        bound: Dict[str, object] = {}
        pos_idx = 0
        for p in spec.params:
            is_kw_only = p.kind is inspect.Parameter.KEYWORD_ONLY
            if p.name in kwargs:
                bound[p.name] = _convert_value(kwargs[p.name], p.annotation)
            elif not is_kw_only and pos_idx < len(positional):
                # Positional-or-keyword: consume the next bare token.
                bound[p.name] = _convert_value(
                    positional[pos_idx], p.annotation
                )
                pos_idx += 1
            elif p.default is not inspect.Parameter.empty:
                bound[p.name] = p.default
            elif is_kw_only:
                raise CommandError(
                    f"missing required keyword argument: --{p.name}"
                )
            else:
                raise CommandError(f"missing required argument: {p.name}")

        if pos_idx < len(positional):
            extra = " ".join(positional[pos_idx:])
            raise CommandError(f"unexpected extra argument(s): {extra}")

        unknown_kwargs = set(kwargs) - {p.name for p in spec.params}
        if unknown_kwargs:
            names = ", ".join(sorted(unknown_kwargs))
            raise CommandError(f"unknown option(s): {names}")
                            
        return bound

    def print_usage(self, unknown: Optional[str] = None) -> None:
        if unknown is not None:
            print(f"Unknown command: {unknown}", file=sys.stderr)
        print("Usage: codeintel.py <command> [args]")
        print()
        for spec in self.specs():
            print(f"  {spec.name:<11} {spec.summary}")

    def run(self, argv: List[str]) -> int:
        if not argv:
            self.print_usage()
            return 0

        spec = self.resolve(argv[0])
        if spec is None:
            self.print_usage(unknown=argv[0])
            return 1

        try:
            bound = self._bind(spec, argv[1:])
        except CommandError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1

        try:
            result = spec.func(**bound)
        except CommandError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1

        if isinstance(result, str):
            if result:
                print(result)
        elif isinstance(result, (dict, list)):
            print(json.dumps(result, indent=2, default=str))
        # None → print nothing
        return 0


REGISTRY: Optional[PublishedCommandRegistry] = None


def _registry() -> PublishedCommandRegistry:
    global REGISTRY
    if REGISTRY is None:
        REGISTRY = PublishedCommandRegistry.from_mapping(PUBLISHED_COMMANDS)
    return REGISTRY


# ---------------------------------------------------------------------------
# Published commands
# ---------------------------------------------------------------------------


def scan(path: str, *, db_path: str = "") -> str:
    """Scan a file or directory tree."""
    scan_path = Path(path).resolve()
    if not scan_path.exists():
        raise CommandError(f"path does not exist: {scan_path}")

    # The database belongs to the repository being scanned, not to wherever the
    # caller happens to be standing.
    db = _open_db(db_path=db_path, target=scan_path, for_write=True)
    repo_slug, root_path, branch_name = _get_repo_info(scan_path)
    remote_url = _get_remote_url(Path(root_path))
    repo_id = db.get_or_create_repo(repo_slug, root_path, remote_url)
    branch_id = db.get_or_create_branch(repo_id, branch_name)

    extractors: List[LanguageExtractor] = _default_extractors()
    scanner = CodeScanner(db, branch_id, extractors, Path(root_path))
    scan_run_id, files_scanned, entities_observed, drifts_detected = scanner.scan(
        scan_path
    )
    db.close()

    return (
        f"Scan complete  "
        f"run={scan_run_id}  "
        f"files={files_scanned}  "
        f"entities={entities_observed}  "
        f"drifts={drifts_detected}"
    )


def map_repo(*, db_path: str = "") -> str:
    """Show current entity map."""
    db = _open_db(require_existing=True, db_path=db_path)
    rows = db.query(
        "SELECT entity_type, qualified_name, file_path, start_line "
        "FROM v_entity_current "
        "ORDER BY file_path, start_line, qualified_name"
    )
    db.close()

    if not rows:
        return "No active entities found."

    out: List[str] = []
    current_file: object = object()  # sentinel — intentionally unequal to any str
    for row in rows:
        fp = row["file_path"] or "(no file)"
        if fp != current_file:
            current_file = fp
            out.append(f"\n{fp}")
        line_tag = f":{row['start_line']}" if row["start_line"] is not None else ""
        out.append(f"  [{row['entity_type']}] {row['qualified_name']}{line_tag}")

    return "\n".join(out)


def find(name: str, *, db_path: str = "") -> str:
    """Find active entities by name (substring match)."""
    db = _open_db(require_existing=True, db_path=db_path)
    escaped = _like_escape(name)
    rows = db.query(
        "SELECT entity_type, qualified_name, file_path, start_line, end_line "
        "FROM v_entity_current "
        "WHERE qualified_name LIKE ? ESCAPE '\\' OR name LIKE ? ESCAPE '\\' "
        "ORDER BY file_path, start_line",
        (f"%{escaped}%", f"%{escaped}%"),
    )
    db.close()

    if not rows:
        return f"No active entities matching '{name}'."

    out: List[str] = []
    for row in rows:
        fp = row["file_path"] or ""
        loc = f"  {fp}:{row['start_line']}-{row['end_line']}" if fp else ""
        out.append(f"[{row['entity_type']}] {row['qualified_name']}{loc}")

    return "\n".join(out)


def calls(
    name: str, *, direction: str = "out", db_path: str = "", format: str = "text"
) -> str:
    """Show the call edges into or out of an entity, and how each was known.

    direction:
      out   what this entity calls
      in    what calls this entity

    Every edge carries its PROVENANCE, and the answer is only as good as that:

      resolved     statically bound with confidence
      unresolved   a call was seen but could not be bound.  For an OUT query this
                   means the callee is unknown; for an IN query it means the caller
                   list you are reading is INCOMPLETE.
      inferred     an AI suspects this edge
      observed     the edge was seen to fire at run time
      asserted     a human supplied it

    **Never treat an `in` result as exhaustive.**  Only `resolved` edges can be
    enumerated exactly; a dispatch table, a `getattr`, or a decorator produces a real
    caller this analysis cannot see.  The reported `unresolved_sites` count is a lower
    bound on how much is missing.  Reachability may be *widened* from this answer for
    free; it may never be *narrowed* on the strength of it.
    """
    if direction not in ("out", "in"):
        raise CommandError("direction must be out or in")
    if format not in ("text", "json"):
        raise CommandError("format must be text or json")

    db = _open_db(require_existing=True, db_path=db_path)
    escaped = _like_escape(name)
    try:
        targets = db.query(
            "SELECT entity_id, qualified_name, entity_type FROM v_entity_current "
            "WHERE qualified_name LIKE ? ESCAPE '\\' OR name LIKE ? ESCAPE '\\' "
            "ORDER BY qualified_name",
            (f"%{escaped}%", f"%{escaped}%"),
        )
        if not targets:
            return f"No active entities matching '{name}'."

        results: List[Dict[str, Any]] = []
        for t in targets:
            if direction == "out":
                rows = db.query(
                    "SELECT callee_qualified_name, callee_entity_type, callee_hint, "
                    "provenance, resolution, widens FROM v_call_edge_current "
                    "WHERE caller_qualified_name = ? "
                    "ORDER BY provenance, callee_qualified_name, callee_hint",
                    (t["qualified_name"],),
                )
                edges = [
                    {
                        "other":      r["callee_qualified_name"] or r["callee_hint"],
                        "in_repo":    r["callee_qualified_name"] is not None,
                        "provenance": r["provenance"],
                        "resolution": r["resolution"],
                        "widens":     bool(r["widens"]),
                    }
                    for r in rows
                ]
                unresolved = sum(1 for e in edges if e["provenance"] == "unresolved")
            else:
                rows = db.query(
                    "SELECT caller_qualified_name, caller_entity_type, "
                    "provenance, resolution, widens FROM v_call_edge_current "
                    "WHERE callee_qualified_name = ? "
                    "ORDER BY provenance, caller_qualified_name",
                    (t["qualified_name"],),
                )
                edges = [
                    {
                        "other":      r["caller_qualified_name"],
                        "in_repo":    True,
                        "provenance": r["provenance"],
                        "resolution": r["resolution"],
                        "widens":     bool(r["widens"]),
                    }
                    for r in rows
                ]
                # An unresolved site whose hint spells this entity's bare name is a
                # POSSIBLE caller.  Including it widens, which is always safe; leaving
                # it out would let an `in` answer read as exhaustive when it is not.
                bare = t["qualified_name"].rsplit(".", 1)[-1]
                maybe = db.query(
                    "SELECT DISTINCT caller_qualified_name FROM v_call_edge_current "
                    "WHERE provenance = 'unresolved' AND callee_hint LIKE ? "
                    "ORDER BY caller_qualified_name",
                    (f"%{_like_escape(bare)}",),
                )
                known = {e["other"] for e in edges}
                for m in maybe:
                    if m["caller_qualified_name"] in known:
                        continue
                    edges.append({
                        "other":      m["caller_qualified_name"],
                        "in_repo":    True,
                        "provenance": "unresolved",
                        "resolution": "hint_match",
                        "widens":     True,
                    })
                unresolved = sum(1 for e in edges if e["provenance"] == "unresolved")

            results.append({
                "entity":            t["qualified_name"],
                "entity_type":       t["entity_type"],
                "direction":         direction,
                "edges":             edges,
                "unresolved_sites":  unresolved,
            })
    finally:
        db.close()

    report = {
        "query":     name,
        "direction": direction,
        "results":   results,
        "contract": (
            "resolved edges are exact; unresolved ones are not. An `in` answer is a "
            "LOWER BOUND on callers -- dispatch tables, getattr and decorators produce "
            "real callers this analysis cannot see. Widen from this freely; never "
            "narrow on it."
        ),
    }
    if format == "json":
        return json.dumps(report, indent=2, default=str)

    out: List[str] = []
    for res in results:
        arrow = "calls" if direction == "out" else "is called by"
        out.append(f"[{res['entity_type']}] {res['entity']}  —  {arrow}:")
        if not res["edges"]:
            # "None found" is the most dangerous line this command can print, and it
            # is exactly what a dispatch table produces: PUBLISHED_COMMANDS maps a
            # command by REFERENCE, so no call site names it and a purely static walk
            # reports it as uncalled.  A tree-shaker believing that would delete every
            # command in this CLI.  Never let the empty answer read as proof.
            if direction == "in":
                out.append("    (no caller edges found — this is a LOWER BOUND, NOT")
                out.append("     evidence that nothing calls it.  A dispatch table,")
                out.append("     getattr, or decorator produces callers no static")
                out.append("     analysis can see.  Do not prune on this.)")
            else:
                out.append("    (none found)")
        for e in res["edges"]:
            mark = "" if e["provenance"] == "resolved" else "  ?"
            how = e["resolution"] or e["provenance"]
            # Only a RESOLVED edge licenses a claim about where the callee lives.
            # For an unresolved one the target is simply unknown -- saying "outside
            # this repo" would assert something the resolver never established.
            if e["provenance"] == "resolved":
                scope = "" if e["in_repo"] else "  [outside this repo]"
            else:
                scope = "  [target unknown]"
            out.append(f"    {e['other']:<52} {how}{scope}{mark}")
        if res["unresolved_sites"]:
            out.append(
                f"    ...and {res['unresolved_sites']} unresolved edge(s): this list "
                f"is a LOWER BOUND, not the whole truth."
            )
        out.append("")
    return "\n".join(out).rstrip()


# ---------------------------------------------------------------------------
# check-imports — the enabling constraint, enforced from the index
#
# versholn bans module-level third-party imports.  That rule is not a startup-cost
# optimisation: it is what makes the reachable subgraph determine the true dependency
# set, because a dependency is not real unless you call the function that imports it
# (`CODEINTEL_FACTORY.md` §5).  It is the enabling constraint for the whole factory.
#
# Roadmap step 6 relocates ENFORCEMENT of that rule from versholn's `ast` re-walk to a
# query over data CodeIntel already collects.  It deletes the *lint*, never the *rule*.
#
# The ordering is load-bearing, and there is a trap in it worth naming.  The roadmap
# says: first this query runs green in CI, then versholn's copy is deleted.  But until
# `import_observation` existed, CodeIntel recorded *only function-local* imports — so
# an enforcing query would have run green **vacuously**, over a table that structurally
# could not contain a violation, and versholn's real lint would have been deleted on the
# strength of it.  A check that cannot go red is not a check; it is a false guarantee.
# Hence the harness mutation-tests this command by planting a violation.
# ---------------------------------------------------------------------------


def _stdlib_module_names() -> frozenset:
    """
    The standard library's top-level module names.

    Refuses to guess.  Without this set every third-party import would be
    indistinguishable from `os`, and the lint would have to choose between silently
    passing everything (fatal) and failing everything (useless).  Saying "cannot
    tell" is the same ethos as `Workspace.read_index_head`.
    """
    names = getattr(sys, "stdlib_module_names", None)
    if not names:
        raise CommandError(
            "cannot identify the standard library on this interpreter "
            f"(Python {sys.version_info.major}.{sys.version_info.minor}; "
            "sys.stdlib_module_names needs 3.10+).  Refusing to guess, because a "
            "wrong answer here makes the lint pass imports it should refuse."
        )
    return frozenset(names)


def _importable_names_at(root: Path) -> set:
    """
    The top-level names a directory would contribute if it sat on `sys.path`.

    A `.py` file contributes its stem; a directory contributes its own name, but
    only if it actually holds Python — otherwise `docs/` and `assets/` would be
    offered as importable modules and would exempt anything sharing their name.
    """
    names: set = set()
    try:
        children = list(root.iterdir())
    except OSError:
        return names
    for child in child_list_sorted(children):
        if child.name.startswith("."):
            continue
        if child.is_file() and child.suffix == ".py":
            names.add(child.stem)
        elif child.is_dir():
            try:
                if any(child.glob("*.py")):
                    names.add(child.name)
            except OSError:
                continue
    return names


def child_list_sorted(children: List[Path]) -> List[Path]:
    """Stable iteration order, so two runs report the same thing."""
    return sorted(children, key=lambda p: p.name)


def _first_party_names(
    repo_root: Optional[Path], own_files: List[str], scope: str
) -> Dict[str, set]:
    """
    What counts as first-party, under each candidate definition.

    Returned per source so a report can show WHICH rule exempted a name — the
    difference between an auditable lint and one that just returns fewer answers.

      repo-root      top-level entries at the repo root.  What versholn's flat
                     sys.path sees when it prepends a repo root, and nothing more.
      repo           any name any directory IN the repo could contribute if that
                     directory landed on sys.path.  Catches a sub-package like
                     `roof_overlay_prototype/app/`, which is the repo's own code but
                     is not a repo-root entry.
      constellation  repo-root names of every OTHER checkout in the workspace.
                     Catches `versholn`, which is first-party to the constellation
                     though not to the repo importing it.

    Widening this set NARROWS the violation set, which is the dangerous direction —
    so each scope is opt-in and reported separately rather than quietly merged.
    """
    sources: Dict[str, set] = {"repo-root": set(), "repo": set(), "constellation": set()}

    sources["repo-root"] = set(_top_level_names(own_files))

    if scope in ("repo", "all"):
        # Any path component could be the sys.path root under versholn's flat model,
        # so every directory on the way down, plus the module stem, is a candidate.
        wide: set = set()
        for path in own_files:
            parts = path.split("/")
            for part in parts[:-1]:
                wide.add(part)
            if parts[-1].endswith(".py"):
                wide.add(parts[-1][:-3])
        sources["repo"] = wide - sources["repo-root"]

    if scope in ("constellation", "all") and repo_root is not None:
        ws_root = Workspace.resolve_root(target=repo_root)
        peers: set = set()
        for peer in Workspace.local_checkouts(ws_root):
            if peer.resolve() == repo_root.resolve():
                continue
            peers |= _importable_names_at(peer)
        sources["constellation"] = peers - sources["repo-root"] - sources["repo"]

    return sources


def check_imports(
    *, db_path: str = "", first_party: str = "repo-root", format: str = "text"
) -> str:
    """Find third-party imports that execute at import time — the check_imports rule.

    versholn bans module-level third-party imports.  A dependency is only real if you
    call the function that imports it, and that is what lets a repo's true dependency
    footprint be computed from the paths actually reached rather than from its declared
    requirements.  A module-level third-party import breaks that: the cost is paid the
    moment anything in the file is touched.

    Reports every import that executes at import time and names a distributable
    package.  **Class-body imports count** — a class body runs at import time exactly
    as the module level does, so exempting it would let the rule be evaded by
    indentation.

    Exempt, and why:
      relative imports   `from . import x` names no distributable package
      the standard library   always present; nothing to pin
      the repo's own top-level modules   first-party, not a dependency

    Exits non-zero when violations exist, so CI can gate on it.
    """
    if format not in ("text", "json"):
        raise CommandError("format must be text or json")
    if first_party not in ("repo-root", "repo", "constellation", "all"):
        raise CommandError(
            "first_party must be repo-root, repo, constellation, or all"
        )

    stdlib = _stdlib_module_names()
    resolved_db = _resolve_db_path(db_path)
    # <root>/.codeintel/codeintel.sqlite -> <root>.  Only used to locate peer
    # checkouts; a db_path pointing somewhere else simply yields no constellation.
    repo_root: Optional[Path] = None
    if resolved_db.parent.name == DB_DIR_NAME:
        repo_root = resolved_db.parent.parent
    db = _open_db(require_existing=True, db_path=db_path)
    try:
        # Scope to the branch the head scan indexed.  An unscoped query would pick up
        # top-level module names from every branch the database has ever seen, and
        # those names EXEMPT imports as first-party — so a stale branch could silence
        # a real violation.  Widening the first-party set narrows the violation set,
        # which is the dangerous direction.
        head = (
            "(SELECT branch_id FROM scan_run WHERE status = 'complete' "
            " ORDER BY id DESC LIMIT 1)"
        )
        own_files = [
            r["file_path"]
            for r in db.query(
                f"SELECT file_path FROM source_file "
                f"WHERE branch_id = {head} AND language = 'python'"
            )
        ]
        fp_sources = _first_party_names(repo_root, own_files, first_party)
        first_party_names = set().union(*fp_sources.values())

        rows = db.query(
            "SELECT owner_qualified_name, owner_entity_type, file_path, module_root, "
            "module_full, bound_name, import_position, relative_level, start_line "
            "FROM v_import_observation_current "
            "WHERE executes_at_import = 1 "
            "ORDER BY file_path, start_line"
        )
    finally:
        db.close()

    violations: List[Dict[str, Any]] = []
    exempt = {"relative": 0, "stdlib": 0, "first_party": 0}
    by_source: Dict[str, int] = {}
    for row in rows:
        if row["relative_level"]:
            exempt["relative"] += 1
            continue
        root = row["module_root"]
        if not root or root in stdlib:
            exempt["stdlib"] += 1
            continue
        if root in first_party_names:
            exempt["first_party"] += 1
            # Record WHICH rule exempted it: a lint that just returns fewer
            # answers is not auditable.
            for src, names in fp_sources.items():
                if root in names:
                    by_source[src] = by_source.get(src, 0) + 1
                    break
            continue
        violations.append(
            {
                "module":          root,
                "module_full":     row["module_full"],
                "bound_name":      row["bound_name"],
                "file_path":       row["file_path"],
                "start_line":      row["start_line"],
                "owner":           row["owner_qualified_name"],
                "import_position": row["import_position"],
            }
        )

    report: Dict[str, Any] = {
        "rule":       "no third-party imports that execute at import time",
        "violations": violations,
        "summary": {
            "checked":     len(rows),
            "violations":  len(violations),
            "exempt":         exempt,
            "first_party_scope": first_party,
            "exempt_by_source":  by_source,
            "first_party":    sorted(first_party_names),
        },
    }

    if not violations:
        if format == "json":
            return json.dumps(report, indent=2, default=str)
        return (
            f"check-imports: PASS\n"
            f"  {len(rows)} import(s) execute at import time, none third-party\n"
            f"  exempt: {exempt['stdlib']} stdlib, {exempt['first_party']} first-party, "
            f"{exempt['relative']} relative"
        )

    # A violation is a failure, not a report: exit non-zero so CI gates on it.
    if format == "json":
        raise CommandError(json.dumps(report, indent=2, default=str))

    lines = [
        f"check-imports: FAIL — {len(violations)} third-party import(s) run at "
        f"import time",
        "",
        "  A dependency is only real if you call the function that imports it.",
        "  These are paid the moment anything in the file is touched.",
        "",
    ]
    for v in violations:
        where = "class body" if v["import_position"] == "class" else "module level"
        lines.append(
            f"  {v['file_path']}:{v['start_line']}  {v['module']}  "
            f"({where}, in {v['owner']})"
        )
    lines.append("")
    lines.append("  Move each into the function that needs it.")
    raise CommandError("\n".join(lines))


# ---------------------------------------------------------------------------
# The workspace — what CodeIntel knows about OTHER repositories
#
# Everything CodeIntel understands about a repo that is not the one it is standing
# in lives in this section, and almost all of it lives on two classes: PeerRepo
# (the facts about one repo) and Workspace (the set of them, and the queries over
# it).  Before this, the same knowledge had three incompatible shapes — an untyped
# dict with an optional 'error' key, a (repos, skipped) tuple, and a dict mutated
# in place with a 'status' string — so the answer to "what do we know about a
# repo?" depended on which function you asked.  Each new cross-repo query had to
# re-derive it.  There is one answer now, and it is PeerRepo's field list.
#
# Three hard rules, each paid for in a real bug:
#   1. NO NETWORK I/O.  Fetching the compat record is versholn's job (bootstrap()
#      does it over HTTP).  CodeIntel runs offline and reads it as a LOCAL file.
#   2. NEVER migrate another repo's database.  Opening a peer index with CodeIndexDb
#      would apply migrations to it as a side effect of *looking* at it.  Peers are
#      opened strictly read-only.
#   3. EVERY cross-repo query is scoped to ONE branch per database.  v_entity_current
#      is not branch-scoped, so a database that has seen two branches holds both, and
#      an unscoped query reports a repo colliding with ITSELF — or drags in a name
#      that lives only on a stale branch nobody can import.  This is the same bug
#      validate-source had.  Use Workspace.HEAD_BRANCH_CTE.
#
# A repo that cannot take part in a query is REPORTED, never silently dropped: a
# cross-repo report that quietly omits half the workspace is worse than no report,
# because absence of a result reads as proof there is nothing to find.
# ---------------------------------------------------------------------------

# compat.json schemas whose `repos` section this reader understands.
COMPAT_SCHEMA_KNOWN = 2

COMPAT_ENV_VAR = "CODEINTEL_COMPAT"
COMPAT_SIBLING_REPO = "versholn_db"
COMPAT_FILE_NAME = "compat.json"

WORKSPACE_ENV_VAR = "CODEINTEL_WORKSPACE"


# --- The compat record, as a FILE ------------------------------------------
#
# These four are about reading and sanity-checking versholn's JSON file.  They
# are deliberately NOT on Workspace: the class owns what the pins *mean* for each
# repo, not how the file is parsed.  The test for membership of Workspace is "is
# this about a repo?", and a JSON schema check is not.


def _resolve_compat_path(compat_path: str = "", target: Optional[Path] = None) -> Path:
    """
    Locate the compat record, without touching the network.

    Order:
      1. an explicit path;
      2. $CODEINTEL_COMPAT;
      3. the conventional sibling checkout — <parent-of-repo-root>/versholn_db/compat.json
         — which is versholn's own sibling-directory convention (see importx).
    """
    if compat_path:
        return Path(compat_path).expanduser().resolve()

    env = os.environ.get(COMPAT_ENV_VAR, "").strip()
    if env:
        return Path(env).expanduser().resolve()

    anchor = Path.cwd() if target is None else target
    anchor = (anchor if anchor.is_dir() else anchor.parent).resolve()
    root = _find_git_root(anchor) or anchor
    return root.parent / COMPAT_SIBLING_REPO / COMPAT_FILE_NAME


def _load_compat(compat_file: Path) -> Dict[str, Any]:
    """Read and sanity-check a compat record.  Never fetches."""
    if not compat_file.exists():
        raise CommandError(
            f"no compat record found at {compat_file}.\n"
            f"  CodeIntel does not fetch it — that is versholn's job.\n"
            f"  Point at one with --compat_path, or set ${COMPAT_ENV_VAR}, or clone "
            f"{COMPAT_SIBLING_REPO} beside this repo."
        )
    try:
        compat = json.loads(compat_file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise CommandError(f"cannot read compat record {compat_file}: {exc}") from exc

    if not isinstance(compat, dict):
        raise CommandError(f"compat record is not a JSON object: {compat_file}")
    return compat


def _compat_warnings(compat: Dict[str, Any]) -> List[str]:
    """
    Warn — but do not refuse — on a compat record newer than this reader.

    Deliberately softer than versholn's guard.  versholn *boots an environment* from
    this record, so a misread there means running code nobody promoted: it must
    refuse.  CodeIntel only *reports*, so a misread produces a wrong report, not a
    wrong environment.  It must still say so loudly rather than quietly showing a
    partial picture.
    """
    warnings: List[str] = []
    schema = compat.get("schema")
    if schema is None:
        warnings.append("compat record has no 'schema' field")
    elif isinstance(schema, int) and schema > COMPAT_SCHEMA_KNOWN:
        warnings.append(
            f"compat record is schema {schema}; this CodeIntel understands "
            f"schema {COMPAT_SCHEMA_KNOWN}.  Written by a newer versholn — this "
            f"report may be incomplete."
        )
    if "$extends" in compat:
        warnings.append(
            "compat record uses '$extends' (inheritance), which is not resolved "
            "here.  Inherited repos are NOT shown."
        )
    return warnings


def _repo_name_from_url(url: str) -> str:
    """Repo name from a canonical remote URL: .../owner/name.git -> name."""
    tail = url.rstrip("/").rsplit("/", 1)[-1]
    return tail[:-4] if tail.endswith(".git") else tail


def _top_level_names(files: List[str]) -> Dict[str, str]:
    """
    Map each importable top-level name a repo contributes to sys.path, to how it
    behaves when another repo contributes the same name.

    versholn puts every repo root on sys.path (`_prepend_path`), so the top-level
    names are the entries AT the repo root:

        utils.py          -> module     'utils'      first on the path WINS
        pkg/__init__.py   -> package    'pkg'        first on the path WINS
        pkg/thing.py      -> namespace  'pkg'        both repos MERGE

    The module/package/namespace distinction is not pedantry — it is the
    difference between one repo's code being unreachable and two repos' code
    being interleaved.  Reporting both as "collision" without saying which would
    tell an agent that something is wrong but not what would happen.

    Module-level because it is about Python's import semantics, not about any
    particular repo.
    """
    names: Dict[str, str] = {}
    for path in files:
        parts = path.split("/")
        if len(parts) == 1:
            if path.endswith(".py"):
                names[path[:-3]] = "module"
            continue
        head = parts[0]
        if len(parts) == 2 and parts[1] == "__init__.py":
            names[head] = "package"
        elif names.get(head) != "package":
            names[head] = "namespace"
    return names


class PeerRepo:
    """
    Everything CodeIntel knows about ONE repository in the workspace.

    The attributes set in __init__ are FACTS: each is read from exactly one place
    and stored raw.  Everything a caller wants to *conclude* — is it queryable, is
    it reproducible, what should the registry table say — is a derived property
    computed from those facts, never a second stored copy that can drift out of
    step with them.

    That split is the whole point.  `status` in particular used to be a stored
    string assembled by a function that mutated a dict in place; it is now a pure
    function of six facts, so a new caller can ask a *different* question of the
    same facts without inventing a parallel vocabulary.

    Two shapes must both be representable, because the two universes differ:

        root is None    a repo the compat record pins but nobody has cloned
        url is ""       a local checkout with no origin.  Invisible to compat —
                        identity-by-URL is what joins an index to the pin record —
                        but still on sys.path, so it still shadows its neighbours.
                        Cross-repo *shadowing* queries must include it; anything
                        that reasons about pins cannot.
    """

    def __init__(
        self,
        name: str,
        root: Optional[Path] = None,
        url: str = "",
        *,
        compat_consulted: bool = False,
    ) -> None:
        # Identity and location
        self.name = name
        self.root = root
        self.url = url

        # The pin record.  `in_compat` is not the same question as "is pinned_sha
        # non-empty" — a repo can be listed with no sha — and neither is
        # meaningful unless compat was actually read, which is what
        # compat_consulted records.  Collapsing these three into one field is how
        # the predecessor ended up overloading the empty string.
        self.compat_consulted = compat_consulted
        self.in_compat = False
        self.pinned_sha = ""
        self.private = False

        # The index, as read strictly read-only from the peer's own database.
        self.indexed = False
        self.indexed_sha = ""
        self.tree_state = ""
        self.extractor_version = ""
        self.scanned_at = ""
        self.index_error = ""

        # Why this repo cannot take part in a cross-repo query, if it cannot.
        # `skip_reason` is always a sentence a human can act on; `skip_kind` is the
        # coarse category, so a report can say "33 not indexed" on one line instead
        # of thirty-three near-identical warnings that bury the actual results.
        # Reporting every excluded repo is non-negotiable; reporting each on its own
        # line is not.
        self.skip_reason = ""
        self.skip_kind = ""

    # --- Derived: what the facts add up to ---------------------------------

    @property
    def cloned(self) -> bool:
        """Is there a checkout on disk at all?"""
        return self.root is not None

    @property
    def db_path(self) -> Optional[Path]:
        """Where this repo's index lives, if the repo is cloned."""
        return None if self.root is None else _db_path_for_root(self.root)

    @property
    def is_queryable(self) -> bool:
        """
        May a cross-repo query read this repo's index?

        The floor, and deliberately low: cloned, indexed, and readable.  Being a
        member of the queryable constellation is opt-in and the opt-in marker is
        the index itself — a repo is queryable once it has been scanned.  No extra
        marker file, and no second registry.

        Note what is NOT required.  A repo with no remote, absent from compat, or
        scanned from a dirty tree is still queryable.  Widening a result set is
        free; narrowing it is a claim that needs a reason, and none of those three
        facts stops the code being *there*.  Callers that need more ask for more —
        `is_reproducible` for anything that must be re-derivable from a commit.
        """
        return self.cloned and self.indexed and not self.index_error

    @property
    def is_reproducible(self) -> bool:
        """
        Can this index be reproduced from a commit anyone else can fetch?

        Requires a clean tree AND a known commit: an index scanned from a modified
        working tree describes code that exists on one machine only.
        """
        return self.is_queryable and self.tree_state == "clean" and bool(self.indexed_sha)

    @property
    def is_pinned(self) -> bool:
        """Does the compat record pin this repo to a commit?"""
        return self.compat_consulted and self.in_compat and bool(self.pinned_sha)

    @property
    def status(self) -> str:
        """
        One line naming the least advanced rung this repo failed to reach.

        Precedence: cloned -> indexed -> usable -> has commit -> clean ->
        has remote -> pinned -> in sync.  Each stage is a precondition for asking
        the next question, so the FIRST failure is the informative one; reporting a
        repo as 'off-pin' when it was never cloned would be true and useless.

        Note where 'no remote' sits.  Having an origin is NOT a precondition for
        being indexed — a local-only repo indexes perfectly well, and its code is
        as real as anyone's.  The URL is a precondition only for the PIN questions,
        because identity-by-URL is what joins an index to the compat record.  Order
        it any earlier and a dirty local-only index reports as 'no remote', hiding
        the thing the operator can actually act on.
        """
        if not self.cloned:
            return "not cloned"
        if not self.indexed:
            return "not indexed"
        if self.index_error:
            return "index unusable"
        if not self.indexed_sha:
            return "index has no commit"
        if self.tree_state != "clean":
            return "index is dirty"
        if not self.url:
            return "no remote"
        if not self.compat_consulted:
            return "indexed"
        if not self.in_compat or not self.pinned_sha:
            return "not pinned"
        if self.indexed_sha == self.pinned_sha:
            return "in sync"
        return "index is off-pin"

    @property
    def detail(self) -> str:
        """The remedy or explanation for `status`, or '' when it speaks for itself."""
        status = self.status
        if status == "no remote":
            return "local only; cannot be joined to the compat record"
        if status == "index unusable":
            return self.index_error
        if status == "index is dirty":
            return "scanned from a modified tree; not reproducible"
        if status == "not pinned":
            return "indexed, but absent from the compat record"
        if status == "index is off-pin":
            return (
                f"indexed {self.indexed_sha[:12]}, compat pins {self.pinned_sha[:12]}"
            )
        return ""

    # --- Serialisation ------------------------------------------------------

    def as_dict(self) -> Dict[str, Any]:
        """
        The agent-facing record: raw facts first, conclusions alongside them.

        Both are published deliberately.  An agent that trusts our precedence
        chain reads `status`; one that wants to apply its own policy reads the
        facts and ignores it.  Publishing only the verdict would force every
        consumer to accept our judgement.
        """
        return {
            "name":              self.name,
            "url":               self.url,
            "local_path":        str(self.root) if self.root else "",
            "cloned":            self.cloned,
            "in_compat":         self.in_compat,
            "pinned_sha":        self.pinned_sha,
            "private":           self.private,
            "indexed":           self.indexed,
            "indexed_sha":       self.indexed_sha,
            "tree_state":        self.tree_state,
            "extractor_version": self.extractor_version,
            "scanned_at":        self.scanned_at,
            "queryable":         self.is_queryable,
            "reproducible":      self.is_reproducible,
            "pinned":            self.is_pinned,
            "status":            self.status,
            "detail":            self.detail,
        }

    def union_entry(self) -> Dict[str, Any]:
        """This repo in the shape CodeIntelDbUnionConnection expects."""
        return {
            "name":    self.name,
            "root":    str(self.root) if self.root else "",
            "db_path": str(self.db_path) if self.db_path else "",
        }

    def __repr__(self) -> str:  # pragma: no cover - diagnostic only
        return f"<PeerRepo {self.name} {self.status}>"


class Workspace:
    """
    The sibling repo checkouts, and what may be trusted about each.

    This is the single place that answers "what other repositories are there, what
    do we know about them, and may we query them?".  Cross-repo commands are thin
    staticmethods on this class rather than free functions, so that the answer and
    the questions asked of it cannot drift apart into separate corners of the file.

    Published commands are @staticmethod, not @classmethod, for a concrete reason:
    PublishedCommandRegistry.from_mapping dedupes callables by id() to pair a
    command with its aliases, and every access to a classmethod builds a fresh
    bound-method object with a different id.  A classmethod in PUBLISHED_COMMANDS
    would silently register each alias as a separate command.  staticmethod
    attribute access returns the same underlying function every time, so aliasing
    works unchanged.  `discover` is a real classmethod because it is never in the
    mapping.
    """

    # Scope a peer database to the branch its most recent completed scan indexed.
    # Prepended to every cross-repo query — see rule 3 in the section header.  The
    # branch scoped to is the one the head scan indexed, which is the same branch
    # the registry reports on, so two cross-repo commands can never disagree about
    # what a peer contains.
    HEAD_BRANCH_CTE = """
WITH head AS (
    SELECT branch_id FROM scan_run
    WHERE status = 'complete'
    ORDER BY id DESC LIMIT 1
)
"""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.repos: List[PeerRepo] = []
        self.warnings: List[str] = []
        self.compat_path: Optional[Path] = None
        self.compat_schema: Any = None
        self.compat_promoted_at: Any = None

    # --- Discovery ----------------------------------------------------------

    @staticmethod
    def resolve_root(workspace: str = "", target: Optional[Path] = None) -> Path:
        """
        The directory holding the sibling repo checkouts.

        Order: an explicit path; then $CODEINTEL_WORKSPACE; then the parent of the
        enclosing repo root — versholn's own sibling-directory convention (importx
        resolves own-repo symbols the same way).
        """
        if workspace:
            return Path(workspace).expanduser().resolve()

        env = os.environ.get(WORKSPACE_ENV_VAR, "").strip()
        if env:
            return Path(env).expanduser().resolve()

        anchor = Path.cwd() if target is None else target
        anchor = (anchor if anchor.is_dir() else anchor.parent).resolve()
        root = _find_git_root(anchor) or anchor
        return root.parent

    @staticmethod
    def local_checkouts(root: Path) -> List[Path]:
        """
        The git repositories in the workspace, sorted.

        Membership is deliberately narrow and explicit:

          * a DIRECT child of the workspace root — no recursive crawl, so a vendored
            or nested checkout is not mistaken for a constellation member;
          * containing a .git/ — non-repo directories (zips, scratch folders, build
            output) are excluded silently and by construction.

        This is DISCOVERY, not authorisation.  It answers "which repos are here",
        never "which repos may I modify".  CodeIntel opens peers read-only, so it
        has no need of the second question — that belongs to tools that mutate repos.
        """
        if not root.is_dir():
            return []
        try:
            children = list(root.iterdir())
        except OSError:
            return []
        return sorted(p for p in children if p.is_dir() and (p / ".git").exists())

    @staticmethod
    def read_index_head(db_file: Optional[Path]) -> Optional[Dict[str, Any]]:
        """
        Read the head of another repository's index, strictly READ-ONLY.

        Never opens a peer with CodeIndexDb: that would apply migrations to someone
        else's database as a side effect of merely looking at it.

        Returns None when there is no index.  Returns a dict with 'error' when the
        index exists but is too old to answer — an honest "cannot tell", never a guess.
        """
        if db_file is None or not db_file.exists():
            return None

        uri = f"file:{db_file.resolve().as_posix()}?mode=ro"
        try:
            conn = sqlite3.connect(uri, uri=True)
        except sqlite3.Error as exc:
            return {"error": f"cannot open index: {exc}"}

        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute(
                "SELECT commit_sha, tree_state, extractor_version, started_at "
                "FROM scan_run WHERE status = 'complete' "
                "ORDER BY id DESC LIMIT 1"
            ).fetchone()
        except sqlite3.Error:
            # An index predating scan-provenance (schema < 1.6.0) cannot say which
            # commit it indexed.  Say so; do not pretend.
            return {"error": "index predates scan provenance — rescan to record the commit"}
        finally:
            conn.close()

        if row is None:
            return {"error": "index has no completed scan"}

        return {
            "commit_sha":        row["commit_sha"] or "",
            "tree_state":        row["tree_state"],
            "extractor_version": row["extractor_version"],
            "scanned_at":        row["started_at"],
        }

    @classmethod
    def discover(
        cls,
        workspace: str = "",
        compat_path: Optional[str] = None,
    ) -> "Workspace":
        """
        Enumerate the workspace and read what can be read about each repo.

        `compat_path` is tri-state on purpose:

            None    do not consult the compat record at all.  Queries about what
                    code EXISTS (shadowing, search) must not fail merely because
                    versholn's pin record is missing — it has no bearing on them.
            ""      resolve the record from the conventional location and read it.
            "path"  read that record.

        Two checkouts sharing one remote URL are ONE repo: the second is skipped
        with a reason, never silently merged, and never allowed to collide with
        the first.  Repos with no remote are kept — identity-by-URL is what joins
        an index to the pin record, but a repo nobody has published still sits on
        sys.path next to its neighbours.
        """
        ws_root = cls.resolve_root(workspace)
        ws = cls(ws_root)
        consulted = compat_path is not None

        by_url: Dict[str, PeerRepo] = {}

        for path in cls.local_checkouts(ws_root):
            url = _get_remote_url(path)
            if url and url in by_url:
                ws.warnings.append(
                    f"two local checkouts share one identity: {url} -> "
                    f"{by_url[url].name}, {path.name}"
                )
                skipped = PeerRepo(path.name, path, url, compat_consulted=consulted)
                skipped.skip_kind = "duplicate identity"
                skipped.skip_reason = (
                    f"{path.name}: same identity as {by_url[url].name} ({url}) — "
                    f"two checkouts of one repo cannot collide with each other"
                )
                ws.repos.append(skipped)
                continue

            repo = PeerRepo(path.name, path, url, compat_consulted=consulted)
            head = cls.read_index_head(repo.db_path)
            if head is None:
                repo.skip_kind = "not indexed"
                repo.skip_reason = (
                    f"{path.name}: not indexed — run `codeintel scan {path}`"
                )
            elif "error" in head:
                repo.index_error = head["error"]
                repo.skip_kind = "index unusable"
                repo.skip_reason = f"{path.name}: {head['error']}"
            else:
                repo.indexed = True
                repo.indexed_sha = head["commit_sha"]
                repo.tree_state = head["tree_state"]
                repo.extractor_version = head["extractor_version"]
                repo.scanned_at = head["scanned_at"]

            if url:
                by_url[url] = repo
            ws.repos.append(repo)

        if consulted:
            ws._apply_compat(compat_path or "", by_url)

        ws.repos.sort(key=lambda r: (r.name.lower(), r.url))
        return ws

    def _apply_compat(self, compat_path: str, by_url: Dict[str, PeerRepo]) -> None:
        """
        Join the discovered checkouts to versholn's pin record, by URL.

        The URL is the identity, never the directory name: a repo cloned under a
        different name would otherwise be invisible, and a local repo absent from
        compat would never be seen at all.  Repos pinned but not cloned are added
        as PeerRepos with no root — they are part of the constellation even though
        nothing local represents them.
        """
        compat_file = _resolve_compat_path(compat_path)
        compat = _load_compat(compat_file)

        self.compat_path = compat_file
        self.compat_schema = compat.get("schema")
        self.compat_promoted_at = compat.get("promoted_at")
        self.warnings.extend(_compat_warnings(compat))

        for raw_url, meta in (compat.get("repos") or {}).items():
            url = _normalise_remote_url(raw_url) or raw_url
            meta = meta if isinstance(meta, dict) else {}

            repo = by_url.get(url)
            if repo is None:
                repo = PeerRepo(_repo_name_from_url(url), None, url,
                                compat_consulted=True)
                repo.skip_reason = f"{repo.name}: not cloned"
                self.repos.append(repo)

            repo.in_compat = True
            repo.pinned_sha = meta.get("sha", "") or ""
            repo.private = bool(meta.get("private"))

        no_remote = [r.name for r in self.repos if r.cloned and not r.url]
        if no_remote:
            self.warnings.append(
                f"{len(no_remote)} local repo(s) have no remote and cannot be joined "
                f"to compat: {', '.join(sorted(no_remote))}"
            )

    # --- Views over the discovered repos ------------------------------------

    def queryable(self) -> List[PeerRepo]:
        """The repos a cross-repo query may read.  See PeerRepo.is_queryable."""
        return [r for r in self.repos if r.is_queryable and not r.skip_reason]

    def skipped(self) -> List[PeerRepo]:
        """The repos that cannot be queried, each carrying why."""
        return [r for r in self.repos if r.skip_reason]

    def skip_reasons(self) -> List[str]:
        """Why each excluded repo was excluded — reported, never silently dropped."""
        return [r.skip_reason for r in self.skipped()]

    def skip_summary(self) -> List[str]:
        """
        The same exclusions, one line per KIND rather than one per repo.

        For human output only.  A workspace with 33 unindexed repos produced 33
        near-identical warnings that pushed the actual results off the screen — and
        a report nobody reads to the end is no better at surfacing an omission than
        one that never mentioned it.  Every excluded repo is still named; the JSON
        form keeps the full per-repo sentences.
        """
        by_kind: Dict[str, List[str]] = {}
        for repo in self.skipped():
            by_kind.setdefault(repo.skip_kind or "skipped", []).append(repo.name)
        return [
            f"{len(names)} repo(s) {kind}: {', '.join(sorted(names))}"
            for kind, names in sorted(by_kind.items())
        ]

    def dirty_warnings(self, repos: Optional[List[PeerRepo]] = None) -> List[str]:
        """
        Repos whose index came from a modified tree.

        Included in results but flagged: their names may not match their committed
        code, so an agent acting on them cannot assume anyone else sees the same thing.

        Takes the repo list the caller actually searched, so a command that narrowed
        the set does not warn about a repo it already excluded.
        """
        return [
            f"{r.name}: indexed from a modified tree — its names may not match "
            f"its committed code"
            for r in (self.queryable() if repos is None else repos)
            if r.tree_state and r.tree_state != "clean"
        ]

    def connect(self, repos: Optional[List[PeerRepo]] = None) -> CodeIntelDbUnionConnection:
        """
        A read-only union connection over the given repos, or all queryable ones.

        Pass the narrowed list explicitly.  Re-deriving it here would silently
        ignore a caller's filter — which is how `--trust reproducible` came to
        report one repo searched while still returning hits from the other.
        """
        chosen = self.queryable() if repos is None else repos
        return CodeIntelDbUnionConnection([r.union_entry() for r in chosen])

    # --- Published commands -------------------------------------------------
    #
    # Thin by design: resolve the workspace, ask it a question, format the answer.
    # Anything that is genuinely about a repo belongs on PeerRepo or Workspace;
    # anything about how a particular report reads belongs here.

    @staticmethod
    def registry(
        *, compat_path: str = "", workspace: str = "", format: str = "text"
    ) -> str:
        """Show the repo constellation from versholn's compat.json, and its index state.

        Enumerates the git repos in the workspace, identifies each by its CANONICAL
        REMOTE URL, and joins them to the compat record — which keys repos by URL for
        exactly this reason.  For each repo: is it cloned, is it indexed, and does that
        index sit at the PINNED commit?

        This is the join between the two tools: versholn owns WHICH code, CodeIntel owns
        WHAT IS IN IT, and compat.json is the key.

        Repos present locally but absent from the compat record are shown too, as
        'not pinned'.  Cross-repo queries must see the whole workspace, not only what
        a deployment happens to pin.

        A local repo with NO remote is reported in the warnings rather than the table.
        This is not the same as dropping it: the table's columns are the URL join, so
        a row with no URL has nothing to say in them.  Queries about what code EXISTS
        — `collisions`, `catalogue` — do include it, because a repo nobody published
        still sits on sys.path.  Workspace holds every repo; each command picks the
        universe its question is about.

        Reads the compat record as a local file and never fetches it.
        """
        if format not in ("text", "json"):
            raise CommandError("format must be text or json")

        ws = Workspace.discover(workspace, compat_path)
        entries = [r.as_dict() for r in ws.repos if r.url]
        statuses = [e["status"] for e in entries]

        report: Dict[str, Any] = {
            "compat_path": str(ws.compat_path) if ws.compat_path else "",
            "workspace":   str(ws.root),
            "schema":      ws.compat_schema,
            "promoted_at": ws.compat_promoted_at,
            "warnings":    ws.warnings,
            "repos":       entries,
            "summary": {
                "total":       len(entries),
                "in_sync":     statuses.count("in sync"),
                "off_pin":     statuses.count("index is off-pin"),
                "not_indexed": statuses.count("not indexed"),
                "not_cloned":  statuses.count("not cloned"),
                "not_pinned":  statuses.count("not pinned"),
                "no_remote":   statuses.count("no remote"),
            },
        }

        if format == "json":
            return json.dumps(report, indent=2, default=str)

        out: List[str] = [
            f"compat    : {report['compat_path']}",
            f"workspace : {ws.root}",
            f"schema    : {report['schema']}   promoted: {report['promoted_at'] or '-'}",
            f"repos     : {len(entries)}",
        ]
        for w in ws.warnings:
            out.append(f"WARNING   : {w}")
        out.append("")
        out.append(f"  {'REPO':<24} {'PINNED':<10} {'INDEXED':<10} STATUS")
        for e in entries:
            pinned = e["pinned_sha"][:8] if e["pinned_sha"] else "-"
            indexed = e["indexed_sha"][:8] if e["indexed_sha"] else "-"
            out.append(f"  {e['name']:<24} {pinned:<10} {indexed:<10} {e['status']}")
            if e["detail"]:
                out.append(f"  {'':<24} {'':<10} {'':<10}   {e['detail']}")

        s = report["summary"]
        out.append("")
        out.append(
            f"  {s['in_sync']} in sync, {s['off_pin']} off-pin, "
            f"{s['not_indexed']} not indexed, {s['not_cloned']} not cloned, "
            f"{s['not_pinned']} not pinned"
        )
        return "\n".join(out)

    @staticmethod
    def collisions(
        *, workspace: str = "", kind: str = "all", format: str = "text"
    ) -> str:
        """Show names defined in more than one repo — what shadows what on a flat sys.path.

        versholn prepends every repo root to sys.path, so the repos share ONE top-level
        namespace.  Two repos with a top-level `utils.py` do not conflict loudly; the
        first on the path silently wins and the second's code is never imported.  This
        command is the only way to see that before it bites.

        Two kinds of collision, which answer different questions:

          module     a top-level importable name (module, package, or namespace package)
                     claimed by more than one repo.  This is the one that SHADOWS.
          qualified  the same qualified_name defined in more than one repo.  Usually a
                     consequence of a module collision; on its own it means an agent
                     asking `find` for a bare name gets more than one true answer.

        Scans the whole workspace, not only what compat.json pins: a repo that is merely
        present still sits on sys.path.  The compat record is not read at all — a missing
        pin record has no bearing on what shadows what.  Unindexed repos are listed as
        skipped, never silently ignored.
        """
        if kind not in ("all", "module", "qualified"):
            raise CommandError("kind must be all, module, or qualified")
        if format not in ("text", "json"):
            raise CommandError("format must be text or json")

        ws = Workspace.discover(workspace)
        repos = ws.queryable()
        skipped = ws.skip_reasons()
        warnings = skipped + ws.dirty_warnings()

        report: Dict[str, Any] = {
            "workspace":  str(ws.root),
            "repos":      [r.name for r in repos],
            "skipped":    skipped,
            "warnings":   warnings,
            "module":     [],
            "qualified":  [],
            "summary":    {"repos": len(repos), "skipped": len(skipped),
                           "module": 0, "shadowing": 0, "qualified": 0},
        }

        if len(repos) < 2:
            report["summary"]["note"] = (
                "fewer than two indexed repos — nothing to compare"
            )
            if format == "json":
                return json.dumps(report, indent=2, default=str)
            lines = [f"workspace : {ws.root}", ""]
            lines.append(
                f"Only {len(repos)} indexed repo(s) in the workspace — nothing to compare."
            )
            for s in skipped:
                lines.append(f"  skipped : {s}")
            return "\n".join(lines)

        conn = ws.connect()
        try:
            if kind in ("all", "module"):
                rows = conn.query(
                    Workspace.HEAD_BRANCH_CTE
                    + "SELECT :__repo_name AS repo, sf.file_path AS file_path "
                      "FROM source_file sf "
                      "WHERE sf.branch_id = (SELECT branch_id FROM head) "
                      "AND sf.language = 'python'"
                )
                files_by_repo: Dict[str, List[str]] = {}
                for row in rows:
                    files_by_repo.setdefault(row["repo"], []).append(row["file_path"])

                claims: Dict[str, Dict[str, str]] = {}
                for repo_name, files in files_by_repo.items():
                    for nm, how in _top_level_names(files).items():
                        claims.setdefault(nm, {})[repo_name] = how

                for nm in sorted(claims):
                    by_repo = claims[nm]
                    if len(by_repo) < 2:
                        continue
                    # A name shadows unless EVERY claimant contributes it as a
                    # namespace package; those merge rather than displace one another.
                    shadows = any(how != "namespace" for how in by_repo.values())
                    report["module"].append(
                        {
                            "name":    nm,
                            "shadows": shadows,
                            "repos":   [
                                {"repo": r, "kind": by_repo[r]} for r in sorted(by_repo)
                            ],
                        }
                    )

            if kind in ("all", "qualified"):
                rows = conn.query(
                    Workspace.HEAD_BRANCH_CTE
                    + "SELECT :__repo_name AS repo, v.qualified_name, v.entity_type, "
                      "v.file_path, v.start_line "
                      "FROM v_entity_current v "
                      "WHERE v.branch_id = (SELECT branch_id FROM head) "
                      "AND v.file_path IS NOT NULL"
                )
                by_qname: Dict[str, List[Dict[str, Any]]] = {}
                for row in rows:
                    by_qname.setdefault(row["qualified_name"], []).append(row)

                for qname in sorted(by_qname):
                    sites = by_qname[qname]
                    if len({s["repo"] for s in sites}) < 2:
                        continue
                    report["qualified"].append(
                        {
                            "qualified_name": qname,
                            "sites": [
                                {
                                    "repo":        s["repo"],
                                    "entity_type": s["entity_type"],
                                    "file_path":   s["file_path"],
                                    "start_line":  s["start_line"],
                                }
                                for s in sorted(
                                    sites,
                                    key=lambda s: (s["repo"], s["file_path"],
                                                   s["start_line"] or 0),
                                )
                            ],
                        }
                    )
        finally:
            conn.close()

        report["summary"].update(
            {
                "module":    len(report["module"]),
                "shadowing": sum(1 for c in report["module"] if c["shadows"]),
                "qualified": len(report["qualified"]),
            }
        )

        if format == "json":
            return json.dumps(report, indent=2, default=str)

        out: List[str] = [
            f"workspace : {ws.root}",
            f"repos     : {len(repos)} indexed ({', '.join(r.name for r in repos)})",
        ]
        for w in ws.skip_summary():
            out.append(f"not compared : {w}")
        for w in ws.dirty_warnings():
            out.append(f"WARNING   : {w}")

        if kind in ("all", "module"):
            out.append("")
            out.append("TOP-LEVEL NAMES CLAIMED BY MORE THAN ONE REPO")
            out.append("  (every repo root is on sys.path — for a module or package,")
            out.append("   the first repo on the path wins and the rest are unreachable)")
            out.append("")
            if not report["module"]:
                out.append("  none")
            else:
                for c in report["module"]:
                    effect = "SHADOWS" if c["shadows"] else "merges"
                    kinds = ", ".join(f"{r['repo']} ({r['kind']})" for r in c["repos"])
                    out.append(f"  {c['name']:<24} {effect:<8} {kinds}")

        if kind in ("all", "qualified"):
            out.append("")
            out.append("QUALIFIED NAMES DEFINED IN MORE THAN ONE REPO")
            out.append("")
            if not report["qualified"]:
                out.append("  none")
            else:
                for c in report["qualified"]:
                    out.append(f"  {c['qualified_name']}")
                    for s in c["sites"]:
                        line = f":{s['start_line']}" if s["start_line"] is not None else ""
                        out.append(
                            f"      [{s['entity_type']}] {s['repo']}/{s['file_path']}{line}"
                        )

        s = report["summary"]
        out.append("")
        out.append(
            f"  {s['module']} top-level collision(s), {s['shadowing']} shadowing; "
            f"{s['qualified']} qualified-name collision(s)"
        )
        return "\n".join(out)

    # --- The catalogue ------------------------------------------------------
    #
    # Roadmap step 10a: cross-repo discovery search, the THIN version.  It reads
    # only what the extractor already records — names, signatures, and docstrings
    # the author wrote — so it costs nothing to run and works today.
    #
    # Its honest limit is worth stating plainly, because it is exactly where the
    # mission is hardest: a buried gem is buried BECAUSE nobody knows its name, and
    # a function that is badly named and undocumented is invisible here no matter
    # how good it is.  Step 10b fixes that by searching generated descriptions
    # (the entity_annotation layer, schema 1.9.0), which slot in as one more text
    # source with no change to this interface.  The point of shipping thin first is
    # to settle that interface — and the trust contract an agent reads — before any
    # generation money is spent.

    # How a hit is scored.  Deliberately a small, published table rather than a
    # tuned formula: an agent that can see WHY something ranked where it did can
    # decide whether to believe the ranking.  Scores sum across distinct fields, so
    # a function matching its name AND its docstring outranks one matching only a
    # docstring.
    # What `--kind` means, spelled out.  A nested function is still a function:
    # excluding it would hide a genuine definition on a technicality.
    KIND_TYPES = {
        "function": ("python_function", "python_nested_function"),
        "method":   ("python_method",),
        "class":    ("python_class",),
    }

    MATCH_WEIGHTS = {
        "name_exact":      100,
        "name_prefix":      70,
        "name_substring":   50,
        "qualified_name":   40,
        "signature":        25,
        "docstring":        20,
    }

    @staticmethod
    def _summarise(text: str, width: int = 200) -> str:
        """First meaningful line of a docstring, clipped.  Agents pay by the token."""
        for line in (text or "").splitlines():
            line = line.strip()
            if line:
                return line if len(line) <= width else line[: width - 1] + "…"
        return ""

    @staticmethod
    def _signature_line(text: str, width: int = 200) -> str:
        """
        The declaring line of a signature, skipping decorators.

        Stored signatures deliberately include decorators — that is what makes a
        decorator-only edit register as drift — but '@staticmethod' tells a reader
        looking for reusable code nothing about what they would be calling.
        """
        lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
        for line in lines:
            if line.startswith(("def ", "async def ", "class ")):
                return line if len(line) <= width else line[: width - 1] + "…"
        return Workspace._summarise(text, width)

    @staticmethod
    def catalogue(
        query: str,
        *,
        workspace: str = "",
        kind: str = "any",
        trust: str = "any",
        limit: int = 20,
        format: str = "text",
    ) -> str:
        """Search every indexed repo for code you could reuse.

        The cross-repo discovery query: one search over the whole constellation's
        names, signatures and docstrings, ranked, with each result labelled by how
        far its repo can be trusted.

        Arguments:
          query   substring to look for (case-insensitive)
          kind    any | function | method | class  — filter by entity type
          trust   any | reproducible — 'reproducible' narrows to repos whose index
                  came from a clean tree at a known commit, i.e. results anyone else
                  can fetch and see too.  Narrowing is opt-in on purpose: widening a
                  result set is free, narrowing is a claim.
          limit   maximum results (0 = no limit)

        WHAT MAY BE TRUSTED.  Every hit is a definition that existed in that repo's
        index at the commit named in `repo_indexed_sha`.  It is NOT a claim that the
        code works, is tested, is reachable, or is safe to call — CodeIntel does not
        know any of those.  A hit from a repo with reproducible=false was indexed
        from a modified working tree and may exist on one machine only.  Read the
        source before depending on anything found here.

        WHAT THIS CANNOT FIND.  Only names, signatures and author-written docstrings
        are searched.  Well-named code is found well; the buried gem whose whole
        problem is that nobody knows what to call it is not found at all.  That is
        roadmap step 10b's job, not a bug in this one.
        """
        if kind not in ("any", "function", "method", "class"):
            raise CommandError("kind must be any, function, method, or class")
        if trust not in ("any", "reproducible"):
            raise CommandError("trust must be any or reproducible")
        if format not in ("text", "json"):
            raise CommandError("format must be text or json")
        if not (query or "").strip():
            raise CommandError("a search term is required")

        ws = Workspace.discover(workspace)
        repos = ws.queryable()
        if trust == "reproducible":
            repos = [r for r in repos if r.is_reproducible]

        by_name = {r.name: r for r in repos}
        needle = query.strip()
        # A catalogue is searched in words, not as one literal blob.  Every term
        # must appear SOMEWHERE in the entity (AND), but they may land in different
        # fields — "read config" matches a function named `read_settings` whose
        # docstring mentions the config file.  A single-term query scores exactly
        # as it did before tokenising.
        terms = [t.lower() for t in needle.split()]

        report: Dict[str, Any] = {
            "query":     needle,
            "terms":     terms,
            "workspace": str(ws.root),
            "kind":      kind,
            "trust":     trust,
            "repos":     [r.name for r in repos],
            "skipped":   ws.skip_reasons(),
            "warnings":  ws.skip_reasons() + ws.dirty_warnings(repos),
            "weights":   dict(Workspace.MATCH_WEIGHTS),
            "results":   [],
            "limits": [
                "searches names, signatures and author-written docstrings only — "
                "code that is badly named and undocumented will not be found "
                "(roadmap step 10b searches generated descriptions)",
                "a hit is a definition, not a claim that the code works, is tested, "
                "is reachable, or is safe to call",
            ],
            "summary": {"repos": len(repos), "skipped": len(ws.skipped()),
                        "matched": 0, "returned": 0},
        }

        if not repos:
            report["summary"]["note"] = (
                "no queryable repos — scan at least one with `codeintel scan <path>`"
            )
            if format == "json":
                return json.dumps(report, indent=2, default=str)
            lines = [f"workspace : {ws.root}", "",
                     "No queryable repos in the workspace."]
            for s in report["skipped"]:
                lines.append(f"  skipped : {s}")
            return "\n".join(lines)

        # Pull only rows that match somewhere, then score in Python where the
        # reasons can be recorded.  The head-branch scoping is not optional — see
        # rule 3 in the section header.
        # SQL narrows to rows matching ANY term; the ALL-terms rule is enforced in
        # Python, where the reason for each match can be recorded per field.
        term_params = {f"q{i}": f"%{_like_escape(t)}%" for i, t in enumerate(terms)}
        # ONE backslash: this string is the SQL text itself, not a Python literal
        # the interpreter will unescape, and SQL's ESCAPE takes a single character.
        esc = chr(92)
        any_term_clause = " OR ".join(
            f"v2.name LIKE :q{i} ESCAPE '{esc}' "
            f"OR v2.qualified_name LIKE :q{i} ESCAPE '{esc}' "
            f"OR t2.text_body LIKE :q{i} ESCAPE '{esc}'"
            for i in range(len(terms))
        )
        # An explicit list, not a LIKE pattern: '_' is a single-character wildcard
        # in LIKE, so 'python_%function' would quietly match more than it names.
        type_clause = ""
        if kind != "any":
            types = Workspace.KIND_TYPES[kind]
            type_clause = (
                " AND v.entity_type IN (" + ", ".join(f"'{t}'" for t in types) + ")"
            )

        conn = ws.connect(repos)
        try:
            rows = conn.query(
                Workspace.HEAD_BRANCH_CTE
                + "SELECT :__repo_name AS repo, v.qualified_name, v.name, "
                  "v.entity_type, v.file_path, v.start_line, v.end_line, "
                  "MAX(CASE WHEN t.text_kind = 'signature' THEN t.text_body END) "
                  "AS signature, "
                  "MAX(CASE WHEN t.text_kind = 'docstring' THEN t.text_body END) "
                  "AS docstring "
                  "FROM v_entity_current v "
                  "LEFT JOIN entity_text t ON t.entity_id = v.entity_id "
                  "WHERE v.branch_id = (SELECT branch_id FROM head) "
                  "AND v.file_path IS NOT NULL"
                + type_clause
                + " AND v.entity_id IN ("
                  "  SELECT v2.entity_id FROM v_entity_current v2 "
                  "  LEFT JOIN entity_text t2 ON t2.entity_id = v2.entity_id "
                  "  WHERE v2.branch_id = (SELECT branch_id FROM head) "
                  "  AND (" + any_term_clause + ")"
                  ") "
                  "GROUP BY v.entity_id",
                term_params,
            )
        finally:
            conn.close()

        scored: List[Dict[str, Any]] = []
        for row in rows:
            name = row["name"] or ""
            qname = row["qualified_name"] or ""
            signature = row["signature"] or ""
            docstring = row["docstring"] or ""

            low_name, low_qname = name.lower(), qname.lower()
            low_sig, low_doc = signature.lower(), docstring.lower()

            # Every term must appear somewhere in this entity, though not
            # necessarily all in the same field.
            haystack = " ".join((low_name, low_qname, low_sig, low_doc))
            if not all(t in haystack for t in terms):
                continue

            matched: List[str] = []
            if any(low_name == t for t in terms):
                matched.append("name_exact")
            elif any(low_name.startswith(t) for t in terms):
                matched.append("name_prefix")
            elif any(t in low_name for t in terms):
                matched.append("name_substring")
            if not matched and any(t in low_qname for t in terms):
                matched.append("qualified_name")
            if any(t in low_sig for t in terms):
                matched.append("signature")
            if any(t in low_doc for t in terms):
                matched.append("docstring")
            if not matched:
                continue

            repo = by_name.get(row["repo"])
            scored.append(
                {
                    "score":             sum(Workspace.MATCH_WEIGHTS[m] for m in matched),
                    "matched_on":        matched,
                    "repo":              row["repo"],
                    "qualified_name":    qname,
                    "name":              name,
                    "entity_type":       row["entity_type"],
                    "file_path":         row["file_path"],
                    "start_line":        row["start_line"],
                    "end_line":          row["end_line"],
                    "signature":         signature,
                    "summary":           Workspace._summarise(docstring),
                    "has_docstring":     bool(docstring),
                    "repo_indexed_sha":  repo.indexed_sha if repo else "",
                    "repo_tree_state":   repo.tree_state if repo else "",
                    "reproducible":      bool(repo and repo.is_reproducible),
                }
            )

        scored.sort(
            key=lambda h: (-h["score"], h["repo"], h["qualified_name"])
        )
        report["summary"]["matched"] = len(scored)
        results = scored if limit <= 0 else scored[:limit]
        report["results"] = results
        report["summary"]["returned"] = len(results)
        if len(results) < len(scored):
            report["summary"]["truncated"] = len(scored) - len(results)

        if format == "json":
            return json.dumps(report, indent=2, default=str)

        out: List[str] = [
            f"query     : {needle}",
            f"workspace : {ws.root}",
            f"repos     : {len(repos)} searched ({', '.join(r.name for r in repos)})",
        ]
        for w in ws.skip_summary():
            out.append(f"not found : {w}")
        for w in ws.dirty_warnings(repos):
            out.append(f"WARNING   : {w}")
        out.append("")

        if not results:
            out.append(f"No matches for '{needle}'.")
            out.append("")
            out.append("  Only names, signatures and docstrings are searched — code that")
            out.append("  is badly named and undocumented will not be found here.")
            return "\n".join(out)

        for hit in results:
            flag = "" if hit["reproducible"] else "  [not reproducible]"
            out.append(
                f"  [{hit['score']:>3}] {hit['repo']}/{hit['qualified_name']}{flag}"
            )
            out.append(
                f"        {hit['entity_type']}  "
                f"{hit['file_path']}:{hit['start_line']}-{hit['end_line']}"
            )
            if hit["signature"]:
                out.append(f"        {Workspace._signature_line(hit['signature'])}")
            if hit["summary"]:
                out.append(f"        {hit['summary']}")
            out.append(f"        matched on: {', '.join(hit['matched_on'])}")
            out.append("")

        s = report["summary"]
        tail = f"  {s['matched']} match(es)"
        if s.get("truncated"):
            tail += f", showing {s['returned']} (--limit 0 for all)"
        out.append(tail)
        out.append("  A hit is a definition, not a promise: read the source before "
                   "depending on it.")
        return "\n".join(out)


# ---------------------------------------------------------------------------
# Annotation engine
#
# The MECHANISM below (enumeration, dedup, staleness, non-destructive storage) is
# deterministic and CodeIntel's job.  The ENGINE — what actually writes a
# description — is pluggable and lives behind this interface.  The default engine
# is a deterministic STUB that calls no model and spends no tokens, so the whole
# pipeline is exercisable offline and asserted on exactly; a real model-backed
# engine plugs in here later without the mechanism changing.
#
# Descriptions are deliberately IDENTITY-INDEPENDENT — they describe what the code
# does, never its name or location.  That is what lets an identical function body,
# vendored into many repos, be described once and the result shared.  Note the
# sharing is CROSS-repo: within one database every function has a unique name, so
# the dedup key (which includes the body hash, and thus the def line) coincides only
# across databases.  Real within-repo dedup needs the name-normalised behavioural
# hash (FACTORY.md §6, step 8); global dedup needs the cross-repo fragment store.
# The mechanism is built now so both upgrades are a change of key, not of structure.
# ---------------------------------------------------------------------------


class Annotator:
    """The annotation ENGINE: produces descriptions for one function.

    `describe(request)` receives the material an annotator may read — signature,
    ordered params, and what the function calls — and returns
    ``{'function': str, 'params': {name: str}, 'returns': str}``.  It must not read
    or emit the function's name or location: see the identity-independence note above.
    """

    name = "base"
    version = "0"

    def describe(self, request: Dict[str, Any]) -> Dict[str, Any]:
        raise NotImplementedError


class StubAnnotator(Annotator):
    """A deterministic, offline stand-in for a real model.

    Spends no tokens and does no I/O; its output is a pure function of the request,
    so the confidence harness can assert on it exactly.  Every line is visibly a
    stub and must never be mistaken for a real description.
    """

    name = "stub"
    version = "1"

    def describe(self, request: Dict[str, Any]) -> Dict[str, Any]:
        params = list(request.get("params") or [])
        calls = sorted({c for c in (request.get("calls") or [])})
        summary = (
            f"[stub] a function taking {len(params)} parameter(s); "
            f"calls {', '.join(calls) if calls else 'nothing tracked'}."
        )
        return {
            "function": summary,
            "params": {p: f"[stub] parameter {p!r}." for p in params},
            "returns": "[stub] the function's return value.",
        }


def _load_locals(path: Optional[Path] = None) -> Dict[str, str]:
    """Read `locals.txt` at the repo root — machine-local, git-ignored config.

    A plain KEY=value file (one per line; blanks and #-comments skipped; the value is
    everything after the first '='), the same convention the sibling repos already use
    for local settings and secrets.  Used here for ANTHROPIC_API_KEY so a dev run needs
    no exported environment variable.  Never commit it — it holds secrets (.gitignore
    excludes it).  Missing or unreadable file returns {}.
    """
    if path is None:
        path = Path(__file__).resolve().parent / "locals.txt"
    out: Dict[str, str] = {}
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return out
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        key, value = s.split("=", 1)
        out[key.strip()] = value.strip()
    return out


def _load_installer():
    """versholn's `install_and_import`, if its chokepoint is reachable — else None.

    Providing a third-party dependency is versholn's job, not CodeIntel's (§2 phase
    boundary): `anthropic` belongs in compat.json's pip pins, and in a bootstrapped
    environment versholn has already installed the pinned version, so a plain import
    just works.  `install_and_import` is versholn's documented graceful fallback for
    local dev — it installs on demand through the one chokepoint that also enforces
    the pinned version.

    CodeIntel does NOT hunt for versholn, run pip, or touch sys.path — that is
    bootstrap-layer work, and doing it here would invert the phase boundary.  It only
    tries to import versholn: reachable in a bootstrapped environment, or when its repo
    root is on PYTHONPATH.  Two import spellings are tried because versholn's own flat
    sys.path convention puts its repo root on the path (so `versholn` is the module),
    while a workspace-root path sees the sibling directory (so `versholn.versholn` is).
    """
    import importlib
    for name in ("versholn", "versholn.versholn"):
        try:
            mod = importlib.import_module(name)
        except Exception:
            continue
        fn = getattr(mod, "install_and_import", None)
        if callable(fn):
            return fn
    return None


class ClaudeAnnotator(Annotator):
    """A model-backed engine: asks Claude to describe a function from its source.

    The `anthropic` package is a THIRD-PARTY dependency, and this codebase forbids
    module-level third-party imports (versholn's `check_imports` rule — the same rule
    the factory's per-path dependency model rests on).  The import is therefore
    function-local by construction: constructing a ClaudeAnnotator costs nothing and
    needs nothing installed; only a real `describe()` call imports and calls the SDK.
    That is why the default engine can stay the offline stub while this one waits,
    unused and dependency-free, until explicitly selected with `--engine claude`.

    Credentials resolve the SDK's normal way (ANTHROPIC_API_KEY, or an `ant auth login`
    profile); this never prompts for a key.  The model defaults to the current Opus and
    can be overridden with $CODEINTEL_ANNOTATE_MODEL — a cheaper model (e.g. Haiku) is
    a reasonable choice for a large bulk pass, but that is the operator's call to make.

    Unlike the stub, this engine reads the body and does NOT force identity-independence
    beyond instructing the model to describe behaviour rather than restate the name —
    two genuinely-identical vendored copies still produce the same description because
    their inputs match, which is all cross-repo dedup needs.
    """

    name = "claude"
    version = "1"

    _SCHEMA: Dict[str, Any] = {
        "type": "object",
        "properties": {
            "function": {"type": "string"},
            "params": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string"},
                        "description": {"type": "string"},
                    },
                    "required": ["name", "description"],
                    "additionalProperties": False,
                },
            },
            "returns": {"type": "string"},
        },
        "required": ["function", "params", "returns"],
        "additionalProperties": False,
    }

    _SYSTEM = (
        "You document Python functions for a code-reuse catalogue: other engineers "
        "search these descriptions to decide whether a function already does what they "
        "need.  Describe what the function DOES, factually and concisely, from the code "
        "shown.  Describe behaviour, not the function's name.  Give one or two sentences "
        "for the function, one clause for each named parameter, and one clause for the "
        "return.  Do not speculate beyond the code; if behaviour depends on a callee you "
        "cannot see, say so plainly rather than guessing."
    )

    def __init__(self) -> None:
        self.model = os.environ.get(
            "CODEINTEL_ANNOTATE_MODEL", "claude-opus-4-8"
        ).strip() or "claude-opus-4-8"

    def describe(self, request: Dict[str, Any]) -> Dict[str, Any]:
        # `anthropic` is third-party, so the import is function-local by the
        # check_imports rule.  Prefer versholn's chokepoint (installs the compat-pinned
        # version on demand); fall back to a plain import; else say exactly how to
        # provide it — without CodeIntel itself running pip or hunting for versholn.
        installer = _load_installer()
        if installer is not None:
            anthropic = installer("anthropic")
        else:
            try:
                import anthropic
            except ImportError as exc:
                raise CommandError(
                    "the 'claude' engine needs the 'anthropic' SDK, which is not "
                    "installed.\n"
                    "  This dependency belongs in versholn's compat.json pip pins; in a\n"
                    "  bootstrapped environment versholn installs the pinned version and\n"
                    "  this just works.  For a standalone dev run, make versholn's\n"
                    "  install-and-import chokepoint reachable so it installs on demand:\n"
                    "      PYTHONPATH=<path-to>/versholn python codeintel.py annotate "
                    "--engine claude ...\n"
                    "  or install it directly:  pip install anthropic"
                ) from exc

        params = list(request.get("params") or [])
        calls = sorted({c for c in (request.get("calls") or [])})
        user = (
            f"Signature:\n{request.get('signature', '')}\n\n"
            f"Source:\n{request.get('body', '') or '(body unavailable)'}\n\n"
            f"Parameters: {', '.join(params) if params else '(none)'}\n"
            f"Calls: {', '.join(calls) if calls else '(none tracked)'}"
        )
        # Credentials: an exported env var wins; otherwise ANTHROPIC_API_KEY from
        # locals.txt at the repo root (git-ignored).  Only pass api_key when we found
        # one, so an ANTHROPIC_AUTH_TOKEN / ant-profile setup still resolves normally.
        api_key = (os.environ.get("ANTHROPIC_API_KEY")
                   or _load_locals().get("ANTHROPIC_API_KEY", ""))
        if not api_key and not os.environ.get("ANTHROPIC_AUTH_TOKEN"):
            raise CommandError(
                "no Anthropic credentials for the 'claude' engine.\n"
                "  Put a line  ANTHROPIC_API_KEY=sk-ant-...  in locals.txt at the repo\n"
                "  root (beside codeintel.py; git-ignored), or export ANTHROPIC_API_KEY."
            )
        client = anthropic.Anthropic(api_key=api_key) if api_key else anthropic.Anthropic()
        resp = client.messages.create(
            model=self.model,
            max_tokens=1024,
            system=self._SYSTEM,
            output_config={
                "format": {"type": "json_schema", "schema": self._SCHEMA},
                "effort": "low",
            },
            messages=[{"role": "user", "content": user}],
        )
        text = next(b.text for b in resp.content if b.type == "text")
        data = json.loads(text)
        described = {p["name"]: p["description"] for p in data.get("params", [])}
        return {
            "function": data["function"],
            "params": {p: described.get(p, "") for p in params},
            "returns": data.get("returns", ""),
        }


ANNOTATORS: Dict[str, Annotator] = {
    StubAnnotator.name:   StubAnnotator(),
    ClaudeAnnotator.name: ClaudeAnnotator(),
}


def _annotation_dedup_key(target: Dict[str, Any]) -> str:
    """A digest of everything the engine reads.

    Two functions share a key only if their signature, parameters, calls AND body
    all match.  Grouping on it means the engine is invoked once per distinct key and
    the result fanned out.  The body hash is included so two functions that merely
    share a signature never collide — soundness first.

    Within one database this key is effectively unique per function (the body hash
    embeds the def line, hence the name), so the grouping rarely fires today.  It
    becomes effective when the key is swapped for the name-normalised behavioural
    hash (step 8) or when the pass runs across repos via the fragment store.  Built
    now so those are a change of key, not of structure.
    """
    import hashlib as _hashlib
    parts = [
        target.get("signature", ""),
        "|".join(target.get("params", [])),
        "|".join(sorted({c for c in target.get("calls", [])})),
        target.get("body_sha256", ""),
    ]
    return _hashlib.sha256("\x00".join(parts).encode("utf-8")).hexdigest()


def annotate(
    target: str = ".", *, db_path: str = "", engine: str = "stub",
    limit: int = 0, refresh: bool = False,
) -> str:
    """Attach generated descriptions to functions — incrementally, non-destructively.

    For each function, records a description of the function and of each of its
    arguments, derived from the code and what it calls.  Runs incrementally: only
    functions with no current generated description (or a stale one) are visited, so
    re-running is cheap and resumable.  Groups by content so the engine is called once
    per distinct function; today that is once per function within a repo, and becomes
    real deduplication across repos and under the behavioural hash (step 8).

    Curated descriptions (human corrections) are NEVER touched: this writes only the
    'generated' tier.  When a body changes, its generated description is refreshed while
    any curated one is left standing for a human to re-confirm.

    The default engine is a deterministic offline STUB that spends no tokens.  Pass
    `--engine claude` for real model-generated descriptions (uses the Anthropic SDK's
    normal credentials; model defaults to Opus, override with $CODEINTEL_ANNOTATE_MODEL).
    --refresh re-describes even functions whose description is already current; --limit
    caps the number of distinct functions described in one run (0 = no limit), which is
    the lever for cost-controlled chunking of a paid pass.

    Staleness here is single-function (did the body change?).  A callee changing without
    this body changing is not yet detected — that is what the transitive behavioural hash
    (FACTORY.md §6, roadmap step 8) will add.
    """
    annotator = ANNOTATORS.get(engine)
    if annotator is None:
        raise CommandError(
            f"unknown annotation engine: {engine!r}.  "
            f"known: {', '.join(sorted(ANNOTATORS))}"
        )

    scan_path = Path(target).resolve()
    db = _open_db(require_existing=True, db_path=db_path, target=scan_path, for_write=True)
    try:
        targets = db.annotation_targets()

        # Incremental: a function is visited when it has no generated description, or a
        # stale one (source body hash != current), unless --refresh forces all.
        def needs(t: Dict[str, Any]) -> bool:
            return refresh or t["generated_source"] != t["body_sha256"]

        todo = [t for t in targets if needs(t)]

        # Deduplicate by content: the engine is called once per distinct function.
        by_key: Dict[str, List[Dict[str, Any]]] = {}
        for t in todo:
            by_key.setdefault(_annotation_dedup_key(t), []).append(t)

        groups = list(by_key.items())
        capped = groups[: limit] if limit and limit > 0 else groups

        now = _utcnow()
        engine_calls = 0
        functions_written = 0
        for _key, group in capped:
            rep = group[0]
            # The body is read only for the representative that is actually described
            # (once per distinct function, after the incremental/limit filters), so a
            # cheap stub run never touches the filesystem for skipped functions.
            result = annotator.describe({
                "signature": rep["signature"],
                "params":    rep["params"],
                "calls":     rep["calls"],
                "body":      db.entity_source(rep["entity_id"]),
            })
            engine_calls += 1
            for t in group:
                eid = t["entity_id"]
                body_sha = t["body_sha256"]
                db.upsert_generated_annotation(
                    eid, "function", "", result["function"],
                    body_sha, annotator.name, annotator.version, now)
                for pname in t["params"]:
                    pdesc = result["params"].get(pname)
                    if pdesc is not None:
                        db.upsert_generated_annotation(
                            eid, "param", pname, pdesc,
                            body_sha, annotator.name, annotator.version, now)
                db.upsert_generated_annotation(
                    eid, "return", "", result["returns"],
                    body_sha, annotator.name, annotator.version, now)
                functions_written += 1
        db.commit()
    finally:
        db.close()

    total = len(targets)
    still_todo = len(todo) - functions_written
    return (
        f"annotate ({annotator.name} v{annotator.version}): "
        f"{functions_written} function(s) described in {engine_calls} engine call(s); "
        f"{total - len(todo)} already current; {max(0, still_todo)} left "
        f"(raise --limit or re-run)."
    )


def status(*, db_path: str = "") -> str:
    """Show DB health, schema versions, and scan statistics."""
    # Deliberately NOT for_write=True.  status is the diagnostic: if it refused
    # to run on a broken or from-the-future database, the user would have no
    # in-tool way to discover what was wrong with it.
    db = _open_db(require_existing=True, db_path=db_path)

    state = db.migration_state()

    out: List[str] = [
        f"DB path                  : {db.db_path}",
        f"scanner_version          : {state['scanner_version']}",
        f"schema_version_base      : {state['base_version']}  (embedded SCHEMA_SQL)",
    ]

    if state["has_ledger"]:
        out.append(
            f"schema_version_effective : {state['effective_version']}  "
            f"({state['applied']} migrations applied)"
        )
    else:
        out.append(
            f"schema_version_effective : {state['effective_version']}  "
            f"(no migration ledger — base schema only)"
        )

    out.append(
        f"migrations               : {state['applied']} applied, "
        f"{len(state['pending'])} pending, {len(state['failed'])} failed, "
        f"{len(state['unknown'])} unknown"
    )

    # --- Schema warnings ---------------------------------------------------
    if state["unknown"]:
        highest = max(
            (m["version"] for m in state["unknown"]), key=_version_tuple, default="?"
        )
        out.append("")
        out.append(
            f"WARNING: {len(state['unknown'])} applied migrations are unknown to "
            f"this scanner (highest: {highest})."
        )
        out.append(
            "         This database was written by a newer CodeIntel. "
            "Writes are disabled."
        )
        out.append(
            f"         Upgrade codeintel.py, or delete {db.db_path} and rescan."
        )
        for m in state["unknown"]:
            out.append(f"           unknown  {m['key']}  ({m['version']}, {m['status']})")

    if state["failed"]:
        out.append("")
        out.append(
            f"WARNING: {len(state['failed'])} migrations FAILED. Writes are disabled."
        )
        for m in state["failed"]:
            out.append(f"           failed   {m['key']}  ({m['version']})  {m['error']}")

    if state["pending"]:
        out.append("")
        out.append(
            f"WARNING: {len(state['pending'])} migrations are pending "
            f"(registered but not applied)."
        )
        for m in state["pending"]:
            out.append(f"           pending  {m['key']}  ({m['version']})")

    if state["migration_error"]:
        out.append("")
        out.append(f"WARNING: migration error: {state['migration_error']}")

    out.append("")

    repo_rows = db.query(
        "SELECT gr.repo_slug, gr.root_path, gr.remote_url, gb.branch_name "
        "FROM git_branch gb "
        "JOIN git_repo gr ON gr.id = gb.repo_id "
        "ORDER BY gr.repo_slug, gb.branch_name"
    )
    out.append(f"repos/branches  : {len(repo_rows)}")
    for row in repo_rows:
        out.append(
            f"  {row['repo_slug']} / {row['branch_name']}  ({row['root_path']})"
        )
        # The remote URL is the global identity: without it this repo cannot be
        # joined to a compat.json pin, and cross-repo queries cannot see it.
        identity = row["remote_url"] or "(no remote — not joinable to compat.json)"
        out.append(f"    identity    : {identity}")

    latest = db.query(
        "SELECT id, status, started_at, finished_at, "
        "       files_scanned, entities_observed, drifts_detected, "
        "       commit_sha, tree_state, extractor_version "
        "FROM scan_run "
        "ORDER BY id DESC LIMIT 1"
    )
    if latest:
        sr = latest[0]
        out.append(
            f"latest scan run : id={sr['id']}  status={sr['status']}  "
            f"started={sr['started_at']}  finished={sr['finished_at'] or '-'}  "
            f"files={sr['files_scanned']}  entities={sr['entities_observed']}  "
            f"drifts={sr['drifts_detected']}"
        )
        commit = sr["commit_sha"] or "(none)"
        short = commit[:12] if sr["commit_sha"] else commit
        out.append(
            f"  provenance    : commit={short}  tree={sr['tree_state']}  "
            f"extractor={sr['extractor_version'] or '?'}"
        )
        # Only a clean tree at a named commit is reproducible from its cache key,
        # and therefore safe to publish to a shared index cache.
        cacheable = bool(sr["commit_sha"]) and sr["tree_state"] == "clean"
        out.append(
            f"  cacheable     : {'yes' if cacheable else 'no'}"
            + ("" if cacheable else "  (not reproducible from a commit alone)")
        )
    else:
        out.append("latest scan run : none")

    active_entities = db.query(
        "SELECT COUNT(*) AS n FROM code_entity WHERE lifecycle_status = 'active'"
    )[0]["n"]
    source_files = db.query("SELECT COUNT(*) AS n FROM source_file")[0]["n"]
    open_drifts = db.query(
        "SELECT COUNT(*) AS n FROM drift_event WHERE status = 'open'"
    )[0]["n"]
    failed_runs = db.query(
        "SELECT COUNT(*) AS n FROM scan_run WHERE status = 'failed'"
    )[0]["n"]

    sf_rows = db.get_source_files_for_stale()
    stale_count = 0
    for row in sf_rows:
        p = Path(row["root_path"]) / row["file_path"]
        if not p.exists() or _hash_file(p) != row["file_hash"]:
            stale_count += 1

    out.extend([
        f"active entities : {active_entities}",
        f"source files    : {source_files}",
        f"stale files     : {stale_count}",
        f"open drifts     : {open_drifts}",
        f"failed runs     : {failed_runs}",
    ])

    # Cacheability is PER FILE, not per repo.  A single modified file used to make
    # the whole index unpublishable; now only that file's fragment is.  On a
    # working developer's machine — which is always slightly dirty — that is the
    # difference between "nothing is cacheable" and "almost everything is".
    state_rows = db.query(
        "SELECT file_state, COUNT(*) AS n FROM source_file GROUP BY file_state"
    )
    if state_rows:
        states = {r["file_state"]: r["n"] for r in state_rows}
        committed = states.get("committed", 0)
        total = sum(states.values())
        parts = [f"{n} {s}" for s, n in sorted(states.items())]
        out.append(f"file states     : {', '.join(parts)}")
        out.append(
            f"  cacheable     : {committed}/{total} files reproducible from the commit"
        )

    # Untracked source files exist on disk but are NOT indexed, because only tracked
    # files are.  Say so.  An agent that cannot find a function must be told "it may
    # be in a file you haven't committed", not left to conclude the code is absent.
    for row in repo_rows:
        root = Path(row["root_path"])
        untracked = _untracked_source_files(root, _default_extractors())
        if untracked:
            out.append("")
            out.append(
                f"untracked source: {len(untracked)} file(s) present but NOT indexed "
                f"(only tracked files are)"
            )
            for p in untracked[:10]:
                try:
                    shown = p.relative_to(root).as_posix()
                except ValueError:
                    shown = str(p)
                out.append(f"    {shown}")
            if len(untracked) > 10:
                out.append(f"    ... and {len(untracked) - 10} more")
            out.append("    git add them to have them indexed.")
        break  # one repo root per DB in the normal one-DB-per-repo model

    db.close()
    return "\n".join(out)


def orient(name: str, *, db_path: str = "") -> str:
    """
    Show rich orientation info for an entity (agent use).

    Agent-facing entity lookup. Returns rich orientation information for each
    active entity whose qualified_name or name matches the search term.
    """
    db = _open_db(require_existing=True, db_path=db_path)
    escaped = _like_escape(name)

    rows = db.query(
        """
        WITH
        matching_entities AS (
            SELECT
                entity_id,
                qualified_name,
                name,
                entity_type,
                file_path,
                start_line,
                end_line,
                language,
                detection_method
            FROM v_entity_current
            WHERE qualified_name LIKE ? ESCAPE '\\'
               OR name LIKE ? ESCAPE '\\'
        ),
        entity_text_pivot AS (
            SELECT
                entity_id,
                MAX(CASE WHEN text_kind = 'signature'
                         THEN text_body END) AS signature_text,
                MAX(CASE WHEN text_kind = 'docstring'
                         THEN text_body END) AS docstring_text
            FROM entity_text
            WHERE entity_id IN (
                SELECT entity_id
                FROM matching_entities
            )
            GROUP BY entity_id
        )
        SELECT
            m.entity_id,
            m.qualified_name,
            m.name,
            m.entity_type,
            m.file_path,
            m.start_line,
            m.end_line,
            m.language,
            m.detection_method,
            t.signature_text,
            t.docstring_text
        FROM matching_entities AS m
        LEFT JOIN entity_text_pivot AS t
          ON t.entity_id = m.entity_id
        ORDER BY m.file_path, m.start_line
        """,
        (f"%{escaped}%", f"%{escaped}%"),
    )
    db.close()

    if not rows:
        return f"No active entities matching '{name}'."

    parts: List[str] = []
    for row in rows:
        fp = row["file_path"] or ""
        loc = f"{fp}:{row['start_line']}-{row['end_line']}" if fp else ""
        block: List[str] = [f"[{row['entity_type']}] {row['qualified_name']}"]
        if loc:
            block.append(f"  location  : {loc}")
        block.append(f"  language  : {row['language'] or '-'}")
        block.append(f"  detection : {row['detection_method'] or '-'}")
        if row["signature_text"]:
            block.append(f"  signature : {row['signature_text']}")
        if row["docstring_text"]:
            first_para = row["docstring_text"].split("\n\n")[0].strip()
            block.append(f"  docstring : {first_para}")
        parts.append("\n".join(block))

    return "\n\n".join(parts)


def drifts(scope: str = "open", *, db_path: str = "") -> str:
    """List drift events by scope: open, latest, or all."""
    db = _open_db(require_existing=True, db_path=db_path)

    scope_norm = scope.strip().lower()
    if scope_norm == "open":
        rows = db.query(
            "SELECT drift_event_id, scan_run_id, drift_kind, "
            "       qualified_name, entity_type, file_path, start_line, "
            "       old_hash, new_hash, status "
            "FROM v_open_drifts "
            "ORDER BY drift_event_id"
        )
    elif scope_norm in ("latest", "all"):
        latest_scan_run_id: Optional[int] = None
        if scope_norm == "latest":
            latest = db.query("SELECT id FROM scan_run ORDER BY id DESC LIMIT 1")
            latest_scan_run_id = latest[0]["id"] if latest else None
            if latest_scan_run_id is None:
                db.close()
                return "No scan runs found."

        sql = (
            "SELECT de.id AS drift_event_id, de.scan_run_id, de.drift_kind, "
            "       e.qualified_name, e.entity_type, sf.file_path, el.start_line, "
            "       de.old_hash, de.new_hash, de.status "
            "FROM drift_event de "
            "JOIN code_entity e ON e.id = de.entity_id "
            "LEFT JOIN entity_location el "
            "  ON el.id = ("
            "      SELECT el2.id FROM entity_location el2 "
            "      WHERE el2.entity_id = e.id "
            "      ORDER BY el2.scan_run_id DESC, el2.id DESC "
            "      LIMIT 1"
            "  ) "
            "LEFT JOIN source_file sf ON sf.id = el.source_file_id "
        )
        params: Tuple[object, ...] = ()
        if latest_scan_run_id is not None:
            sql += "WHERE de.scan_run_id = ? "
            params = (latest_scan_run_id,)
        sql += "ORDER BY de.id"
        rows = db.query(sql, params)
    else:
        db.close()
        raise CommandError("scope must be one of: open, latest, all")

    db.close()

    if not rows:
        if scope_norm == "open":
            return "No open drift events."
        return f"No drift events for scope '{scope_norm}'."

    label = "Open drifts" if scope_norm == "open" else f"Drifts ({scope_norm})"
    out: List[str] = [f"{label} ({len(rows)}):"]
    for row in rows:
        fp = row["file_path"] or ""
        loc = (
            f"{fp}:{row['start_line']}"
            if fp and row["start_line"] is not None
            else fp
        )
        old_h = (row["old_hash"] or "")[:10] or "-"
        new_h = (row["new_hash"] or "")[:10] or "-"
        out.append(
            f"  [{row['drift_kind']:8}] id={row['drift_event_id']} "
            f"run={row['scan_run_id']} "
            f"{row['qualified_name']} ({row['entity_type']}) "
            f"@ {loc}  "
            f"old={old_h} new={new_h}"
        )

    return "\n".join(out)


def ack_drift(
    drift_event_id: int,
    by: str = "human",
    note: str = "",
    resolution: str = "acknowledged",
    *,
    db_path: str = "",
) -> str:
    """Acknowledge a drift event and record acknowledgement metadata."""
    db = _open_db(require_existing=True, db_path=db_path, for_write=True)
    if not db.drift_event_exists(drift_event_id):
        db.close()
        raise CommandError(f"drift event id not found: {drift_event_id}")
    db.update_drift_resolution(
        drift_event_id,
        status="acknowledged",
        by=by,
        note=note,
        resolution_kind=resolution,
    )
    db.commit()
    db.close()
    return f"Acknowledged drift id={drift_event_id}."


def ignore_drift(
    drift_event_id: int,
    by: str = "human",
    note: str = "",
    *,
    db_path: str = "",
) -> str:
    """Mark a drift event as ignored with acknowledgement metadata."""
    db = _open_db(require_existing=True, db_path=db_path, for_write=True)
    if not db.drift_event_exists(drift_event_id):
        db.close()
        raise CommandError(f"drift event id not found: {drift_event_id}")
    db.update_drift_resolution(
        drift_event_id,
        status="ignored",
        by=by,
        note=note,
        resolution_kind="ignored",
    )
    db.commit()
    db.close()
    return f"Ignored drift id={drift_event_id}."


def stale(*, db_path: str = "") -> str:
    """
    List source files modified since last scan.

    Report source files whose on-disk sha256 no longer matches the stored
    file_hash, meaning they have been modified since the last scan.
    Paths are stored repo-relative and resolved against the repo root.
    """
    db = _open_db(require_existing=True, db_path=db_path)
    rows = db.get_source_files_for_stale()
    db.close()

    stale_files: List[Tuple[str, str]] = []
    for row in rows:
        p = Path(row["root_path"]) / row["file_path"]
        if not p.exists():
            stale_files.append((row["file_path"], "missing"))
        elif _hash_file(p) != row["file_hash"]:
            stale_files.append((row["file_path"], "modified"))

    if not stale_files:
        return "All scanned source files are current."

    out: List[str] = [f"Stale ({len(stale_files)}):"]
    for file_path, reason in stale_files:
        out.append(f"  [{reason}] {file_path}")

    return "\n".join(out)


def commands() -> str:
    """List published commands and one-line descriptions."""
    out: List[str] = ["Available commands:"]
    for spec in _registry().specs():
        alias_hint = (
            f"  (alias: {', '.join(spec.aliases)})" if spec.aliases else ""
        )
        out.append(f"  {spec.name:<11} {spec.summary}{alias_hint}")
    return "\n".join(out)


def help_json() -> str:
    """Emit command registry metadata as JSON."""
    payload = [spec.describe() for spec in _registry().specs()]
    return json.dumps(payload, indent=2, default=str)


# ---------------------------------------------------------------------------
# Validation helpers
# ---------------------------------------------------------------------------


def _extract_source_entity_snapshot(
    path: Path, repo_root: Path
) -> Tuple[str, List[Dict[str, Any]]]:
    """
    Run the appropriate LanguageExtractor for path and return
    (language, normalised_records).

    Each normalised record contains:
        entity_type, name, qualified_name, parent_qualified_name,
        start_line, end_line, detection_method, body_hash,
        signature_text, docstring_text
    """
    extractors: List[LanguageExtractor] = _default_extractors()
    extractor: Optional[LanguageExtractor] = None
    for ext in extractors:
        if ext.supports_path(path):
            extractor = ext
            break

    if extractor is None:
        raise CommandError(f"unsupported_source_type: {path.suffix!r}")

    raw = extractor.extract_file(path, repo_root)
    if raw is None:
        raise CommandError(f"extract_failed: could not parse {path}")

    normalised: List[Dict[str, Any]] = []
    for rec in raw:
        sig_text = ""
        doc_text = ""
        for text_kind, text_body in rec.get("texts", []):
            if text_kind == "signature":
                sig_text = text_body or ""
            elif text_kind == "docstring":
                doc_text = text_body or ""
        normalised.append(
            {
                "entity_type": rec["entity_type"],
                "name": rec["name"],
                "qualified_name": rec["qualified_name"],
                "parent_qualified_name": rec.get("parent_qualified_name"),
                "start_line": rec["start_line"],
                "end_line": rec["end_line"],
                "detection_method": rec["detection_method"],
                "body_hash": _hash_text(rec["body_text"]),
                "signature_text": sig_text,
                "docstring_text": doc_text,
            }
        )
    return extractor.language_name, normalised


class _LookupError(Exception):
    """
    A repo/branch/file lookup failed.  Carries a machine-readable `kind` so
    validate_source can turn it into a report issue rather than a traceback.
    """

    def __init__(self, kind: str, message: str) -> None:
        super().__init__(message)
        self.kind = kind
        self.message = message


def _resolve_branch_id(
    db: CodeIndexDb, repo_root: Path, branch_name: str
) -> int:
    """
    Resolve (repo_root, branch_name) to a git_branch.id.

    A relative file_path is meaningless on its own: two repositories, or two
    branches of one repository, can each hold a 'utils.py'.  Every source-file
    lookup must therefore be scoped by repository root AND branch, and must
    never fall back to "the first row that matches the path".

    Raises _LookupError with a specific kind when the repo or branch is absent.
    """
    # Compare resolved paths, not raw strings: the stored root_path was written
    # by a scan that may have used a different spelling of the same directory.
    wanted = repo_root.resolve()
    repo_rows = db.query("SELECT id, repo_slug, root_path FROM git_repo")

    matches = [
        row for row in repo_rows
        if Path(row["root_path"]).resolve() == wanted
    ]

    if not matches:
        known = ", ".join(sorted({r["root_path"] for r in repo_rows})) or "(none)"
        raise _LookupError(
            "repo_not_in_db",
            f"repository {str(wanted)!r} is not present in this database.  "
            f"Repositories in this DB: {known}.  "
            f"Run 'scan' on this repository first.",
        )
    if len(matches) > 1:
        raise _LookupError(
            "ambiguous_repo",
            f"repository root {str(wanted)!r} matches {len(matches)} git_repo "
            f"rows; the database is inconsistent.",
        )

    repo_id = matches[0]["id"]

    branch_rows = db.query(
        "SELECT id, branch_name FROM git_branch WHERE repo_id = ?",
        (repo_id,),
    )
    for row in branch_rows:
        if row["branch_name"] == branch_name:
            return int(row["id"])

    known_branches = ", ".join(sorted(r["branch_name"] for r in branch_rows)) or "(none)"
    raise _LookupError(
        "branch_not_in_db",
        f"branch {branch_name!r} has not been scanned in this database.  "
        f"Branches present for this repository: {known_branches}.  "
        f"Scan this branch, or pass --branch <name> to validate against one "
        f"of the branches listed above.",
    )


def _load_db_entity_snapshot(
    db: CodeIndexDb, branch_id: int, file_path: str
) -> Tuple[Optional[sqlite3.Row], List[Dict[str, Any]]]:
    """
    Load the source_file row and active entity records for file_path on one
    specific branch.  Read-only; never modifies DB state.

    source_file is UNIQUE(branch_id, file_path), so this can match at most one
    row — there is no "first match" to pick.

    Returns (source_file_row_or_None, normalised_db_records).
    """
    sf_rows = db.query(
        "SELECT id, file_hash FROM source_file "
        "WHERE branch_id = ? AND file_path = ?",
        (branch_id, file_path),
    )
    if not sf_rows:
        return None, []

    sf_row = sf_rows[0]
    sf_id = sf_row["id"]

    rows = db.query(
        """
        WITH ent AS (
            SELECT
                ec.id          AS entity_id,
                ec.qualified_name,
                ec.name,
                ec.entity_type,
                ec.parent_entity_id,
                ec.lifecycle_status,
                el.start_line,
                el.end_line,
                el.detection_method
            FROM code_entity ec
            JOIN entity_location el
              ON el.id = (
                  SELECT el2.id FROM entity_location el2
                  WHERE el2.entity_id = ec.id
                  ORDER BY el2.scan_run_id DESC, el2.id DESC
                  LIMIT 1
              )
            WHERE el.source_file_id = ?
              AND ec.lifecycle_status = 'active'
        ),
        txt AS (
            SELECT
                entity_id,
                MAX(CASE WHEN text_kind = 'signature'  THEN text_body END) AS sig,
                MAX(CASE WHEN text_kind = 'docstring'  THEN text_body END) AS doc
            FROM entity_text
            WHERE entity_id IN (SELECT entity_id FROM ent)
            GROUP BY entity_id
        ),
        hsh AS (
            SELECT entity_id, hash_value
            FROM entity_hash eh
            WHERE hash_kind = 'body_sha256'
              AND entity_id IN (SELECT entity_id FROM ent)
              AND scan_run_id = (
                  SELECT MAX(scan_run_id) FROM entity_hash eh2
                  WHERE eh2.entity_id = eh.entity_id
                    AND eh2.hash_kind  = 'body_sha256'
              )
        )
        SELECT
            e.entity_id,
            e.qualified_name,
            e.name,
            e.entity_type,
            e.start_line,
            e.end_line,
            e.detection_method,
            COALESCE(t.sig, '') AS signature_text,
            COALESCE(t.doc, '') AS docstring_text,
            COALESCE(h.hash_value, '') AS body_hash
        FROM ent e
        LEFT JOIN txt t ON t.entity_id = e.entity_id
        LEFT JOIN hsh h ON h.entity_id = e.entity_id
        ORDER BY e.start_line, e.qualified_name
        """,
        (sf_id,),
    )

    normalised: List[Dict[str, Any]] = [
        {
            "qualified_name": r["qualified_name"],
            "name": r["name"],
            "entity_type": r["entity_type"],
            "start_line": r["start_line"],
            "end_line": r["end_line"],
            "detection_method": r["detection_method"],
            "signature_text": r["signature_text"] or "",
            "docstring_text": r["docstring_text"] or "",
            "body_hash": r["body_hash"] or "",
        }
        for r in rows
    ]
    return sf_row, normalised


def _compare_source_and_db_snapshots(
    source_records: List[Dict[str, Any]],
    db_records: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """
    Compare source and DB entity snapshots keyed by qualified_name.
    Returns a list of issue dicts (severity, kind, qualified_name, message,
    details).
    """
    src_by_qname: Dict[str, Dict] = {r["qualified_name"]: r for r in source_records}
    db_by_qname:  Dict[str, Dict] = {r["qualified_name"]: r for r in db_records}

    issues: List[Dict[str, Any]] = []

    for qname in sorted(src_by_qname):
        if qname not in db_by_qname:
            issues.append(
                {
                    "severity": "error",
                    "kind": "missing_in_db",
                    "qualified_name": qname,
                    "message": f"{qname!r} found in source but not in DB",
                    "details": None,
                }
            )

    for qname in sorted(db_by_qname):
        if qname not in src_by_qname:
            issues.append(
                {
                    "severity": "error",
                    "kind": "missing_in_source",
                    "qualified_name": qname,
                    "message": f"{qname!r} found in DB but not in source",
                    "details": None,
                }
            )

    for qname in sorted(src_by_qname):
        if qname not in db_by_qname:
            continue
        s = src_by_qname[qname]
        d = db_by_qname[qname]

        if s["body_hash"] and d["body_hash"] and s["body_hash"] != d["body_hash"]:
            issues.append(
                {
                    "severity": "warning",
                    "kind": "body_hash_mismatch",
                    "qualified_name": qname,
                    "message": f"{qname!r} body hash differs",
                    "details": {
                        "source": s["body_hash"][:12],
                        "db": d["body_hash"][:12],
                    },
                }
            )

        if (s["start_line"], s["end_line"]) != (d["start_line"], d["end_line"]):
            issues.append(
                {
                    "severity": "warning",
                    "kind": "line_range_mismatch",
                    "qualified_name": qname,
                    "message": (
                        f"{qname!r} line range differs: "
                        f"source {s['start_line']}-{s['end_line']} "
                        f"vs db {d['start_line']}-{d['end_line']}"
                    ),
                    "details": {
                        "source": [s["start_line"], s["end_line"]],
                        "db": [d["start_line"], d["end_line"]],
                    },
                }
            )

        s_sig = (s["signature_text"] or "").strip()
        d_sig = (d["signature_text"] or "").strip()
        if s_sig != d_sig:
            issues.append(
                {
                    "severity": "warning",
                    "kind": "signature_mismatch",
                    "qualified_name": qname,
                    "message": f"{qname!r} signature differs",
                    "details": {"source": s_sig[:120], "db": d_sig[:120]},
                }
            )

        s_doc = (s["docstring_text"] or "").strip()
        d_doc = (d["docstring_text"] or "").strip()
        if s_doc != d_doc:
            issues.append(
                {
                    "severity": "warning",
                    "kind": "docstring_mismatch",
                    "qualified_name": qname,
                    "message": f"{qname!r} docstring differs",
                    "details": {
                        "source": s_doc[:120],
                        "db": d_doc[:120],
                    },
                }
            )

    return issues


def _format_validation_report_text(report: Dict[str, Any]) -> str:
    """Render a validation report dict as a human/agent-readable text string."""
    ok_tag = "CLEAN" if report["ok"] else "DRIFT"
    lines: List[str] = [
        f"validate-source  [{ok_tag}]",
        f"  source       : {report['source_path']}",
        f"  db           : {report['db_path']}",
        f"  repo root    : {report['repo_root']}",
        f"  branch       : {report.get('branch', '?')} "
        f"({report.get('branch_source', '?')})",
        f"  rel path     : {report['repo_relative_path']}",
    ]

    fhm = report["file_hash_match"]
    hash_tag = "match" if fhm else ("MISMATCH" if fhm is False else "n/a")
    lines.append(f"  file hash    : {hash_tag}")

    s = report["summary"]
    lines += [
        "",
        "  summary:",
        f"    source entities      : {s['source_entities']}",
        f"    db entities          : {s['db_entities']}",
        f"    missing in db        : {s['missing_in_db']}",
        f"    missing in source    : {s['missing_in_source']}",
        f"    line range mismatches: {s['line_range_mismatches']}",
        f"    signature mismatches : {s['signature_mismatches']}",
        f"    docstring mismatches : {s['docstring_mismatches']}",
        f"    body hash mismatches : {s['body_hash_mismatches']}",
    ]

    issues = report.get("issues", [])
    if issues:
        lines.append("")
        lines.append("  issues:")
        for iss in issues:
            qn = f"  [{iss['qualified_name']}]" if iss.get("qualified_name") else ""
            lines.append(
                f"    [{iss['severity'].upper():7}] {iss['kind']}{qn}: {iss['message']}"
            )
            if iss.get("details"):
                det = iss["details"]
                if isinstance(det, dict):
                    for k, v in det.items():
                        lines.append(f"              {k}: {v}")
    else:
        lines.append("")
        lines.append("  no issues found.")

    return "\n".join(lines)


def _format_validation_report_json(report: Dict[str, Any]) -> str:
    """Render a validation report dict as a JSON string."""
    return json.dumps(report, indent=2, default=str)


# ---------------------------------------------------------------------------
# validate_source — published command
# ---------------------------------------------------------------------------


def validate_source(
    path: str,
    *,
    db_path: str = "",
    branch: str = "",
    format: str = "text",
) -> str:
    """
    Validate one source file against a codeintel database.

    Extract Python/SQL entities from path using the same extractor logic as
    scan, then compare them with the active DB representation for that file.
    Returns a text report by default, or JSON when format == 'json'.

    The file is located by (repository root, branch, repo-relative path) — never
    by relative path alone, which is ambiguous across repositories and branches.
    The branch defaults to the one currently checked out; pass --branch to
    validate against a different scanned branch (also the way to validate from a
    detached HEAD, whose 'branch name' is a bare commit SHA).
    """
    if format not in ("text", "json"):
        raise CommandError("format must be text or json")

    source_path = Path(path).resolve()
    if not source_path.exists():
        raise CommandError(f"path does not exist: {source_path}")

    db_file = _resolve_db_path(db_path, source_path)
    if not db_file.exists():
        raise CommandError(
            f"no database found at {db_file}.  Run:  python codeintel.py scan <path>"
        )

    repo_slug, root_path_str, detected_branch = _get_repo_info(source_path)
    repo_root = Path(root_path_str)
    rel_path = _repo_relative_path(source_path, repo_root)
    branch_name = branch or detected_branch

    # Build base report skeleton.
    report: Dict[str, Any] = {
        "ok": False,
        "db_path": str(db_file),
        "source_path": str(source_path),
        "repo_root": root_path_str,
        "branch": branch_name,
        "branch_source": "explicit" if branch else "detected",
        "repo_relative_path": rel_path,
        "file_hash_source": _hash_file(source_path),
        "file_hash_db": None,
        "file_hash_match": None,
        "summary": {
            "source_entities": 0,
            "db_entities": 0,
            "missing_in_db": 0,
            "missing_in_source": 0,
            "line_range_mismatches": 0,
            "signature_mismatches": 0,
            "docstring_mismatches": 0,
            "body_hash_mismatches": 0,
        },
        "issues": [],
    }

    def _finish() -> str:
        """
        Tally and render.  Every exit path goes through here, so the summary has
        the same shape whether validation completed or bailed out early — a JSON
        consumer never sees a summary missing its issues/errors/warnings keys.
        """
        def _count(kind: str) -> int:
            return sum(1 for i in report["issues"] if i["kind"] == kind)

        report["summary"]["missing_in_db"]          = _count("missing_in_db")
        report["summary"]["missing_in_source"]      = _count("missing_in_source")
        report["summary"]["line_range_mismatches"]  = _count("line_range_mismatch")
        report["summary"]["signature_mismatches"]   = _count("signature_mismatch")
        report["summary"]["docstring_mismatches"]   = _count("docstring_mismatch")
        report["summary"]["body_hash_mismatches"]   = _count("body_hash_mismatch")

        report["summary"]["issues"]   = len(report["issues"])
        report["summary"]["errors"]   = sum(
            1 for i in report["issues"] if i["severity"] == "error"
        )
        report["summary"]["warnings"] = sum(
            1 for i in report["issues"] if i["severity"] == "warning"
        )
        report["ok"] = report["summary"]["issues"] == 0

        if format == "json":
            return _format_validation_report_json(report)
        return _format_validation_report_text(report)

    def _fail(kind: str, message: str) -> str:
        report["issues"].append(
            {
                "severity": "error",
                "kind": kind,
                "qualified_name": None,
                "message": message,
                "details": None,
            }
        )
        return _finish()

    # --- Extract source snapshot ----------------------------------------
    try:
        _lang, source_records = _extract_source_entity_snapshot(
            source_path, repo_root
        )
    except CommandError as exc:
        return _fail(str(exc).split(":")[0].strip(), str(exc))

    report["summary"]["source_entities"] = len(source_records)

    # --- Load DB snapshot --------------------------------------------------
    db = CodeIndexDb(db_file)
    try:
        try:
            branch_id = _resolve_branch_id(db, repo_root, branch_name)
        except _LookupError as exc:
            return _fail(exc.kind, exc.message)

        sf_row, db_records = _load_db_entity_snapshot(db, branch_id, rel_path)
    finally:
        db.close()

    if sf_row is None:
        return _fail(
            "file_not_scanned_on_branch",
            f"{rel_path!r} has not been scanned on branch {branch_name!r} "
            f"of repository {root_path_str!r}.  Run 'scan' first.",
        )

    report["file_hash_db"] = sf_row["file_hash"]
    report["file_hash_match"] = (
        report["file_hash_source"] == report["file_hash_db"]
    )
    if not report["file_hash_match"]:
        report["issues"].append(
            {
                "severity": "warning",
                "kind": "file_hash_mismatch",
                "qualified_name": None,
                "message": "File has changed since last scan",
                "details": {
                    "source": report["file_hash_source"][:12],
                    "db": report["file_hash_db"][:12],
                },
            }
        )

    report["summary"]["db_entities"] = len(db_records)

    # --- Compare -----------------------------------------------------------
    issues = _compare_source_and_db_snapshots(source_records, db_records)
    report["issues"].extend(issues)

    return _finish()


# ---------------------------------------------------------------------------
# TextCallableCommand — metadata object for a single approved callable
# ---------------------------------------------------------------------------


@dataclass
class TextCallableCommand:
    """
    Metadata representation of a single AI-approved text-callable function.

    This object is **metadata only**.  It does not hold a reference to the
    live callable and does not execute code.

    Fields are populated from ``v_text_callable_current`` rows at registry
    load time via ``from_row()``.  A future phase may add ``invoke()`` —
    leave room by keeping the dataclass open.

    Command naming note
    -------------------
    ``command_name`` is currently the bare function name (last dotted segment
    of ``qualified_name``).  This is sufficient for single-repo use, but
    future multi-repo deployments may expose two functions with the same bare
    name from different repos (e.g. both have a "scan" function).  A future
    phase should add repo-qualified lookup (e.g. ``<repo>/<command_name>``)
    to ``find()``.  The ``repo_name`` field is already present to support
    this.
    """

    command_name: str           # short name derived from the function name
    entity_id: int
    qualified_name: str
    callable_kind: str          # entity_type from the scanner (e.g. python_function)
    summary: str                # first sentence of docstring, if available
    description: str            # full docstring text, if available
    arg_spec: List[Dict[str, Any]]   # [{name, type, description}]
    return_spec: Dict[str, Any]      # {type, description}
    repo_name: str
    repo_root: str
    file_path: str
    start_line: Optional[int]
    end_line: Optional[int]
    review_note: Optional[str]
    reviewed_by: Optional[str]
    reviewed_at: str

    # ------------------------------------------------------------------
    # Construction

    @classmethod
    def from_row(cls, row: object) -> "TextCallableCommand":
        """
        Materialise a TextCallableCommand from a self-contained DB row.

        The row must come from the registry's loading query which JOINs
        ``entity_text`` and ``git_repo`` so that docstring and repo metadata
        are available without any secondary ``entity_id`` lookup.

        Accepts a sqlite3.Row, a dict, or any object supporting ``row[key]``
        or ``getattr(row, key)`` access.
        """
        def g(key: str, default: object = None) -> object:
            if isinstance(row, dict):
                return row.get(key, default)
            try:
                return row[key]  # type: ignore[index]
            except (KeyError, IndexError, TypeError):
                pass
            return getattr(row, key, default)

        qname: str = str(g("qualified_name") or "")
        command_name = qname.rsplit(".", 1)[-1] if "." in qname else qname

        # Docstring fields come directly from the row (self-contained).
        docstring_text: str = str(g("docstring_text") or "")
        first_para = docstring_text.split("\n\n")[0].strip()
        summary = first_para.splitlines()[0].strip() if first_para else ""

        return cls(
            command_name   = command_name,
            entity_id      = int(g("entity_id") or 0),
            qualified_name = qname,
            callable_kind  = str(g("entity_type") or ""),
            summary        = summary,
            description    = docstring_text,
            arg_spec       = [],   # populated by AI review in a future phase
            return_spec    = {"type": "text", "description": ""},
            repo_name      = str(g("repo_name") or ""),
            repo_root      = str(g("repo_root") or ""),
            file_path      = str(g("file_path") or ""),
            start_line     = g("start_line"),
            end_line       = g("end_line"),
            review_note    = g("review_note"),
            reviewed_by    = g("reviewed_by"),
            reviewed_at    = str(g("reviewed_at") or ""),
        )

    # ------------------------------------------------------------------
    # Serialisation

    def to_dict(self) -> Dict[str, Any]:
        """Return a JSON-serialisable dict suitable for MCP tool descriptions."""
        return {
            "command_name":   self.command_name,
            "entity_id":      self.entity_id,
            "qualified_name": self.qualified_name,
            "callable_kind":  self.callable_kind,
            "summary":        self.summary,
            "description":    self.description,
            "arg_spec":       self.arg_spec,
            "return_spec":    self.return_spec,
            "repo_name":      self.repo_name,
            "repo_root":      self.repo_root,
            "file_path":      self.file_path,
            "start_line":     self.start_line,
            "end_line":       self.end_line,
            "review_note":    self.review_note,
            "reviewed_by":    self.reviewed_by,
            "reviewed_at":    self.reviewed_at,
        }

    def format_help_text(self) -> str:
        """Return a human-readable help block for this command."""
        lines: List[str] = [
            f"command       : {self.command_name}",
            f"qualified_name: {self.qualified_name}",
            f"kind          : {self.callable_kind}",
        ]
        if self.repo_name:
            lines.append(f"repo          : {self.repo_name}")
        if self.summary:
            lines.append(f"summary       : {self.summary}")
        if self.description and self.description != self.summary:
            for dl in self.description.splitlines():
                lines.append(f"  {dl}")
        if self.arg_spec:
            lines.append("args:")
            for a in self.arg_spec:
                atype = a.get("type") or "any"
                adesc = a.get("description") or ""
                suffix = f"  — {adesc}" if adesc else ""
                lines.append(f"    {a['name']} : {atype}{suffix}")
        ret_type = self.return_spec.get("type") or "any"
        ret_desc = self.return_spec.get("description") or ""
        ret_suffix = f"  — {ret_desc}" if ret_desc else ""
        lines.append(f"returns       : {ret_type}{ret_suffix}")
        if self.file_path:
            loc = f"{self.file_path}:{self.start_line}-{self.end_line}" \
                  if self.start_line else self.file_path
            lines.append(f"location      : {loc}")
        return "\n".join(lines)


# ---------------------------------------------------------------------------
# TextCallableArgumentCoercer — lightweight text → Python value converter
# ---------------------------------------------------------------------------


class TextCallableArgumentCoercer:
    """
    Convert text (or already-typed) inputs into Python values.

    Supported target type names (case-insensitive)::

        str / string
        int / integer
        float
        bool / boolean
        list / array
        dict / object / json

    An unknown type name raises ``ValueError`` — there is no silent fallback.
    """

    # Canonical name → handler key mapping.
    _ALIASES: Dict[str, str] = {
        "str":     "str",
        "string":  "str",
        "int":     "int",
        "integer": "int",
        "float":   "float",
        "bool":    "bool",
        "boolean": "bool",
        "list":    "list",
        "array":   "list",
        "dict":    "dict",
        "object":  "dict",
        "json":    "dict",
    }

    def coerce(self, value: object, target_type: str) -> object:
        """
        Coerce *value* to *target_type*.

        Raises ``ValueError`` for unknown type names or conversion failures.
        """
        raw_type = (target_type or "").strip().lower()
        canonical = self._ALIASES.get(raw_type)
        if canonical is None:
            raise ValueError(
                f"unknown target type {target_type!r}. "
                f"Supported: {', '.join(sorted(self._ALIASES))}"
            )

        raw = str(value) if not isinstance(value, str) else value

        if canonical == "str":
            return raw
        if canonical == "int":
            try:
                return int(raw)
            except (ValueError, TypeError):
                raise ValueError(f"cannot coerce {raw!r} to int")
        if canonical == "float":
            try:
                return float(raw)
            except (ValueError, TypeError):
                raise ValueError(f"cannot coerce {raw!r} to float")
        if canonical == "bool":
            if isinstance(value, bool):
                return value
            if raw.strip().lower() in ("1", "true", "yes", "y", "on"):
                return True
            if raw.strip().lower() in ("0", "false", "no", "n", "off"):
                return False
            raise ValueError(f"cannot coerce {raw!r} to bool")
        if canonical in ("list", "dict"):
            return self.coerce_json(raw)
        # Should be unreachable, but be explicit.
        raise ValueError(f"internal error: unhandled canonical type {canonical!r}")

    def coerce_json(self, text: str) -> object:
        """Parse *text* as JSON and return the result."""
        try:
            return json.loads(text)
        except json.JSONDecodeError as exc:
            raise ValueError(f"invalid JSON: {exc}") from exc


# ---------------------------------------------------------------------------
# TextCallableCommandRegistry — DB-backed registry of approved commands
# ---------------------------------------------------------------------------


class TextCallableCommandRegistry:
    """
    Materialise approved TextCallableCommand objects from ``v_text_callable_current``.

    The registry is **not** manually populated.  It reads directly from the
    database so that an AI review approval (followed by a rescan) automatically
    makes a command available — with no code changes required.

    The *db* argument accepts any object that exposes a ``query(sql, params)``
    method returning a list of row-like objects supporting ``row["column"]``
    access.  Both ``CodeIndexDb`` and ``CodeIntelDbUnionConnection`` satisfy
    this contract.  A raw ``sqlite3.Connection`` is also accepted.

    Each row returned by the loading query is **self-contained**: docstring
    text and repo metadata are obtained via SQL JOINs in the same query, so
    no secondary ``entity_id`` lookup is required.  This makes the registry
    safe to use with ``CodeIntelDbUnionConnection`` where ``entity_id`` is
    not globally unique across repos.

    Design note: ``invoke()`` is intentionally absent.  A future phase will
    add execution, dispatch, and MCP exposure.

    Command naming note
    -------------------
    ``find()`` currently matches on ``command_name`` (bare function name) and
    ``qualified_name``.  In a future multi-repo deployment two repos may both
    expose the same ``command_name``.  A repo-qualified lookup key will be
    needed; see ``TextCallableCommand`` for discussion.
    """

    # SQL that produces self-contained rows — no secondary lookups needed.
    # Joins entity_text for docstring and git_repo for repo metadata.
    # Works against a single CodeIndexDb or through CodeIntelDbUnionConnection
    # (which runs the query per-repo and merges results in Python).
    _LOAD_SQL = (
        "SELECT vtc.review_id, vtc.entity_id, vtc.qualified_name, vtc.name, "
        "       vtc.entity_type, vtc.file_path, vtc.start_line, vtc.end_line, "
        "       vtc.language, vtc.docstring_status, vtc.arg_textish_status, "
        "       vtc.return_textish_status, vtc.exposure_status, "
        "       vtc.review_note, vtc.reviewed_by, vtc.reviewed_at, "
        "       COALESCE(et.text_body, '') AS docstring_text, "
        "       COALESCE(gr.repo_slug, '') AS repo_name, "
        "       COALESCE(gr.root_path, '') AS repo_root "
        "FROM v_text_callable_current vtc "
        "LEFT JOIN entity_text et "
        "       ON et.entity_id = vtc.entity_id AND et.text_kind = 'docstring' "
        "LEFT JOIN code_entity ce ON ce.id = vtc.entity_id "
        "LEFT JOIN git_branch gb  ON gb.id = ce.branch_id "
        "LEFT JOIN git_repo gr    ON gr.id = gb.repo_id "
        "ORDER BY vtc.qualified_name"
    )

    def __init__(self, db: object) -> None:
        self._db = db
        self._cache: Optional[List[TextCallableCommand]] = None

    # ------------------------------------------------------------------
    # Public API

    def commands(self) -> List[TextCallableCommand]:
        """Return all currently approved TextCallableCommands."""
        if self._cache is None:
            self._cache = self._load()
        return list(self._cache)

    def find(self, name: str) -> Optional[TextCallableCommand]:
        """
        Look up a command by command_name or qualified_name.
        Returns None if not found.
        """
        for cmd in self.commands():
            if cmd.command_name == name or cmd.qualified_name == name:
                return cmd
        return None

    def help_json(self) -> List[Dict[str, Any]]:
        """Return a list of to_dict() payloads for all approved commands."""
        return [cmd.to_dict() for cmd in self.commands()]

    def help_text(self) -> str:
        """Return a human-readable listing of all approved commands."""
        cmds = self.commands()
        if not cmds:
            return "No approved text-callable commands found."
        blocks = [cmd.format_help_text() for cmd in cmds]
        return "\n\n".join(blocks)

    def invalidate(self) -> None:
        """Drop the in-memory cache so the next call re-reads from the DB."""
        self._cache = None

    # ------------------------------------------------------------------
    # Private

    def _query(self, sql: str, params: object = ()) -> list:
        db = self._db
        # CodeIndexDb / CodeIntelDbUnionConnection
        if hasattr(db, "query"):
            return db.query(sql, params)
        # Raw sqlite3.Connection
        if hasattr(db, "execute"):
            cur = db.execute(sql, params)  # type: ignore[union-attr]
            cur.row_factory = sqlite3.Row
            return cur.fetchall()
        raise TypeError(f"unsupported db type: {type(db)!r}")

    def _load(self) -> List[TextCallableCommand]:
        rows = self._query(self._LOAD_SQL)
        return [TextCallableCommand.from_row(row) for row in rows]


# ---------------------------------------------------------------------------
# TextCallable management functions
#
# These are ordinary top-level Python functions that are themselves eligible
# TextCallable candidates.  After 'bootstrap-text-callables' is run, they
# appear in v_text_callable_current and become callable through the generic
# CLI invocation path — no bespoke CLI handlers required.
# ---------------------------------------------------------------------------


def text_callable_candidates(
    db_path: str = "",
    name_filter: str = "",
    json_output: bool = False,
) -> str:
    """List TextCallable candidate functions.

    Reads from v_text_callable_candidate and includes the latest body and
    signature hashes plus any existing review status.  Pass name_filter to
    restrict results by qualified name or bare name (LIKE match).
    """
    db = CodeIndexDb(_resolve_db_path(db_path))
    try:
        rows = db.list_text_callable_candidates(name_filter)
    finally:
        db.close()

    if json_output:
        return json.dumps([dict(r) for r in rows], indent=2, default=str)

    if not rows:
        msg = "No TextCallable candidates found."
        if name_filter:
            msg = f"No TextCallable candidates matching {name_filter!r}."
        return msg

    lines = [f"TextCallable candidates ({len(rows)}):"]
    for row in rows:
        rev = row["current_review_status"] or "-"
        doc = "yes" if row["docstring_present"] else "no"
        bh = (row["body_hash"] or "")[:10] or "-"
        sh = (row["signature_hash"] or "")[:10] or "-"
        fp = row["file_path"] or ""
        loc = f"{fp}:{row['start_line']}-{row['end_line']}" if fp else "-"
        lines.append(
            f"  {row['qualified_name']}  [{row['entity_type']}]"
            f"  docstring={doc}  review={rev}"
            f"  body={bh}  sig={sh}  @ {loc}"
        )
    return "\n".join(lines)


def text_callables(
    db_path: str = "",
    name_filter: str = "",
    json_output: bool = False,
) -> str:
    """List currently approved, hash-fresh TextCallables.

    Reads from v_text_callable_current.  Only functions whose body and
    signature hashes still match the reviewed hashes are shown.
    """
    db = CodeIndexDb(_resolve_db_path(db_path))
    try:
        rows = db.list_current_text_callables(name_filter)
    finally:
        db.close()

    if json_output:
        return json.dumps([dict(r) for r in rows], indent=2, default=str)

    if not rows:
        msg = "No approved TextCallables found."
        if name_filter:
            msg = f"No approved TextCallables matching {name_filter!r}."
        return msg

    lines = [f"Approved TextCallables ({len(rows)}):"]
    for row in rows:
        fp = row["file_path"] or ""
        loc = f"{fp}:{row['start_line']}-{row['end_line']}" if fp else "-"
        lines.append(
            f"  {row['qualified_name']}  [{row['entity_type']}]"
            f"  reviewed_by={row['reviewed_by'] or '-'}"
            f"  reviewed_at={row['reviewed_at'] or '-'}  @ {loc}"
        )
    return "\n".join(lines)


def approve_text_callable(
    qualified_name: str,
    reviewer: str = "",
    note: str = "",
    db_path: str = "",
) -> str:
    """Approve a TextCallable candidate by qualified name.

    Looks up the candidate in v_text_callable_candidate, records the current
    body and signature hashes in text_callable_review with status 'approved',
    and returns a confirmation string.
    """
    db = _open_db(db_path=db_path, for_write=True)
    try:
        return db.approve_text_callable(
            qualified_name, reviewer=reviewer, note=note
        )
    finally:
        db.close()


def reject_text_callable(
    qualified_name: str,
    reviewer: str = "",
    note: str = "",
    db_path: str = "",
) -> str:
    """Reject a TextCallable candidate by qualified name.

    Records a rejection row in text_callable_review.  Rejected functions
    do not appear in v_text_callable_current.
    """
    db = _open_db(db_path=db_path, for_write=True)
    try:
        return db.reject_text_callable(
            qualified_name, reviewer=reviewer, note=note
        )
    finally:
        db.close()


def text_callable_help_json(db_path: str = "") -> str:
    """Return help JSON for all currently approved TextCallables.

    Produces JSON in the same style as help-json.  Each entry includes
    command name, aliases, parameters, summary, long description, qualified
    name, and source location.  Introspects live function signatures via
    inspect when the function is available in this module.
    """
    db = CodeIndexDb(_resolve_db_path(db_path))
    try:
        rows = db.list_current_text_callables()
    finally:
        db.close()

    current_globals = globals()
    payload: List[Dict[str, Any]] = []
    for row in rows:
        func_name = row["name"]
        func = current_globals.get(func_name)
        if func is not None:
            dash_name = func_name.replace("_", "-")
            spec = _CommandSpec(func_name, func, aliases=(dash_name,))
            entry = spec.describe()
        else:
            dash_name = func_name.replace("_", "-")
            entry = {
                "command": func_name,
                "aliases": [dash_name],
                "parameters": [],
                "summary": "",
                "long_description": "",
            }
        entry["qualified_name"] = row["qualified_name"]
        entry["file_path"] = row["file_path"] or ""
        entry["start_line"] = row["start_line"]
        entry["end_line"] = row["end_line"]
        payload.append(entry)

    return json.dumps(payload, indent=2, default=str)


# ---------------------------------------------------------------------------
# bootstrap-text-callables — built-in seed command
# ---------------------------------------------------------------------------


def bootstrap_text_callables(*, db_path: str = "") -> str:
    """Seed approval for the CodeIntel TextCallable management functions.

    Approves the bootstrap set of TextCallable management functions using
    their current scanned body and signature hashes.  Only inserts a review
    row when no existing row exists for that qualified name — existing
    approved, rejected, or stale rows are not overwritten.

    Run 'scan <path/to/codeintel.py>' before bootstrapping so that the
    management functions appear in v_text_callable_candidate with fresh
    hashes.
    """
    db = _open_db(require_existing=True, db_path=db_path, for_write=True)
    try:
        approved, skipped = db.bootstrap_text_callables(
            BOOTSTRAP_TEXT_CALLABLE_QNAMES
        )
        db.commit()
    finally:
        db.close()

    lines = ["bootstrap-text-callables:"]
    for qn in approved:
        lines.append(f"  approved : {qn}")
    for qn in skipped:
        lines.append(f"  skipped  : {qn}")
    if not approved and not skipped:
        lines.append(
            "  (no bootstrap candidates found — "
            "run 'scan' on codeintel.py first)"
        )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Publication mapping — the explicit source of command truth
# ---------------------------------------------------------------------------

PUBLISHED_COMMANDS: Dict[str, Callable] = {
    "scan":                     scan,
    "find":                     find,
    "orient":                   orient,
    "status":                   status,
    "stale":                    stale,
    "drifts":                   drifts,
    "ack-drift":                ack_drift,
    "ack_drift":                ack_drift,
    "ignore-drift":             ignore_drift,
    "ignore_drift":             ignore_drift,
    "commands":                 commands,
    "help-json":                help_json,
    "help_json":                help_json,
    "map":                      map_repo,
    "map_repo":                 map_repo,
    "validate-source":          validate_source,
    "validate_source":          validate_source,
    # Cross-repo commands are staticmethods on Workspace, so that what CodeIntel
    # knows about other repos and the questions asked of it stay together.
    # staticmethod, not classmethod: from_mapping pairs aliases by id(), and each
    # access to a classmethod builds a fresh bound method with a different id.
    "calls":                    calls,
    "check-imports":            check_imports,
    "check_imports":            check_imports,
    "registry":                 Workspace.registry,
    "collisions":               Workspace.collisions,
    "catalogue":                Workspace.catalogue,
    "catalog":                  Workspace.catalogue,
    "annotate":                 annotate,
    # bootstrap-text-callables is a built-in: it solves the chicken-and-egg
    # problem of approving the management functions before any TextCallable is
    # approved.  The 5 management functions themselves are NOT listed here —
    # they are exposed generically through v_text_callable_current.
    "bootstrap-text-callables": bootstrap_text_callables,
    "bootstrap_text_callables": bootstrap_text_callables,
}


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def build_registry() -> PublishedCommandRegistry:
    """Create and populate the command registry from PUBLISHED_COMMANDS."""
    return _registry()


def _try_invoke_text_callable(
    command_token: str, rest: List[str]
) -> Optional[int]:
    """
    Look up command_token in v_text_callable_current; invoke if found.

    Normalises the token to both underscore and dash forms before lookup.
    Finds the function in this module's globals by bare function name.
    Uses PublishedCommandRegistry._bind for argument parsing.

    Returns an exit code int (0 = success, 1 = error) if the command was
    found and handled, or None if no matching approved TextCallable exists.
    """
    name_variants = {
        command_token,
        command_token.replace("-", "_"),
        command_token.replace("_", "-"),
    }

    try:
        db = CodeIndexDb(_resolve_db_path())
        rows = db.list_current_text_callables()
        db.close()
    except Exception:
        return None

    matched_row = None
    for row in rows:
        if row["name"] in name_variants:
            matched_row = row
            break

    if matched_row is None:
        return None

    func_name = matched_row["name"]
    func = globals().get(func_name)
    if func is None:
        print(
            f"TextCallable command failed: {func_name}",
            file=sys.stderr,
        )
        print(
            f"Reason: function {func_name!r} not found in module globals",
            file=sys.stderr,
        )
        return 1

    spec = _CommandSpec(func_name, func)
    _tmp_reg = PublishedCommandRegistry()

    try:
        bound = _tmp_reg._bind(spec, rest)
    except CommandError as exc:
        print(f"TextCallable command failed: {func_name}", file=sys.stderr)
        print(f"Reason: {exc}", file=sys.stderr)
        return 1

    try:
        result = func(**bound)
    except CommandError as exc:
        print(f"TextCallable command failed: {func_name}", file=sys.stderr)
        print(f"Reason: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"TextCallable command failed: {func_name}", file=sys.stderr)
        print(f"Reason: {exc}", file=sys.stderr)
        return 1

    if isinstance(result, str):
        if result:
            print(result)
    elif isinstance(result, (dict, list)):
        print(json.dumps(result, indent=2, default=str))
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    registry = build_registry()

    if not args:
        registry.print_usage()
        return 0

    command_token = args[0]

    # 1. Built-in commands take precedence over TextCallable commands.
    spec = registry.resolve(command_token)
    if spec is not None:
        return registry.run(args)

    # 2. Fall through to approved TextCallable commands when the DB exists.
    if _resolve_db_path().exists():
        exit_code = _try_invoke_text_callable(command_token, args[1:])
        if exit_code is not None:
            return exit_code

    # 3. Unknown command.
    registry.print_usage(unknown=command_token)
    return 1


if __name__ == "__main__":
    sys.exit(main())
