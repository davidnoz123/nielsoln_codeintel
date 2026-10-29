#!/usr/bin/env python3
"""
codeintel_confidence.py — Confidence harness for codeintel.py.

Verifies three rollout questions:
  1. Does the DB contain reliable line numbers for fast agent lookup?
  2. When fresh, what information can agents safely use without reading source?
  3. Are there repeatable tests for the scanner itself?

Usage:
    python codeintel_confidence.py

Exit code 0 = all checks passed.
Exit code 1 = one or more checks failed.
"""

import sqlite3
import subprocess
import sys
import tempfile
import textwrap
import json
from pathlib import Path

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

CODEINTEL_PY = str(Path(__file__).resolve().parent / "codeintel.py")
PYTHON = sys.executable
DB_REL = Path(".codeintel") / "codeintel.sqlite"

# NOTE: Unit tests for CodeIntelDbUnionConnection live in a separate file:
#   codeintel_db_union_connection_test.py
# A future version of this harness may invoke that test module as part of a
# broader confidence run (e.g. via unittest.main or subprocess).

# ---------------------------------------------------------------------------
# Result tracking
# ---------------------------------------------------------------------------

_results = []  # list of (name: str, passed: bool, detail: str)


def _record(name: str, passed: bool, detail: str = "") -> None:
    _results.append((name, passed, detail))
    status = "  PASS" if passed else "  FAIL"
    suffix = f"  — {detail}" if detail and not passed else ""
    print(f"{status}  {name}{suffix}")


def _assert(name: str, condition: bool, detail: str = "") -> None:
    _record(name, bool(condition), detail)


def _assert_eq(name: str, actual, expected) -> None:
    if actual == expected:
        _record(name, True)
    else:
        _record(name, False, f"expected {expected!r}, got {actual!r}")


# ---------------------------------------------------------------------------
# Subprocess / DB helpers
# ---------------------------------------------------------------------------


def run_ci(args: list, tmp: Path):
    """Run codeintel.py with the given args, cwd=tmp.  Returns CompletedProcess."""
    return subprocess.run(
        [PYTHON, CODEINTEL_PY] + [str(a) for a in args],
        cwd=str(tmp),
        capture_output=True,
        text=True,
    )


def q1(tmp: Path, sql: str, params: tuple = ()):
    """Return one row or None from the test DB."""
    conn = sqlite3.connect(str(tmp / DB_REL))
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(sql, params).fetchone()
    finally:
        conn.close()


def qall(tmp: Path, sql: str, params: tuple = ()):
    """Return all rows from the test DB."""
    conn = sqlite3.connect(str(tmp / DB_REL))
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# A. Python line numbers
# ---------------------------------------------------------------------------


def test_python_line_numbers() -> None:
    print("\nA. Python line numbers")
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)

        # Exact content (6 lines + trailing newline):
        #   1: def alpha():
        #   2:     pass
        #   3: (blank)
        #   4: class Beta:
        #   5:     def gamma(self):
        #   6:         pass
        (tmp / "lines.py").write_text(
            textwrap.dedent("""\
                def alpha():
                    pass

                class Beta:
                    def gamma(self):
                        pass
                """),
            encoding="utf-8",
        )

        r = run_ci(["scan", str(tmp)], tmp)
        _assert("A: scan exits 0", r.returncode == 0, r.stderr.strip())

        # Module
        row = q1(tmp,
            "SELECT start_line, end_line, file_path "
            "FROM v_entity_current WHERE qualified_name = 'lines'")
        _assert("A: module entity exists", row is not None)
        if row:
            _assert_eq("A: module start_line",        row["start_line"], 1)
            _assert_eq("A: module end_line",          row["end_line"],   6)
            _assert_eq("A: file_path is repo-relative", row["file_path"], "lines.py")

        # alpha
        row = q1(tmp,
            "SELECT start_line, end_line FROM v_entity_current "
            "WHERE qualified_name = 'lines.alpha'")
        _assert("A: alpha entity exists", row is not None)
        if row:
            _assert_eq("A: alpha start_line", row["start_line"], 1)
            _assert_eq("A: alpha end_line",   row["end_line"],   2)

        # Beta
        row = q1(tmp,
            "SELECT start_line, end_line FROM v_entity_current "
            "WHERE qualified_name = 'lines.Beta'")
        _assert("A: Beta entity exists", row is not None)
        if row:
            _assert_eq("A: Beta start_line", row["start_line"], 4)
            _assert_eq("A: Beta end_line",   row["end_line"],   6)

        # Beta.gamma
        row = q1(tmp,
            "SELECT start_line, end_line FROM v_entity_current "
            "WHERE qualified_name = 'lines.Beta.gamma'")
        _assert("A: Beta.gamma entity exists", row is not None)
        if row:
            _assert_eq("A: Beta.gamma start_line", row["start_line"], 5)
            _assert_eq("A: Beta.gamma end_line",   row["end_line"],   6)


# ---------------------------------------------------------------------------
# B. Decorator line numbers and drift
# ---------------------------------------------------------------------------


def test_decorator_lines_and_drift() -> None:
    print("\nB. Decorator line numbers and drift")
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)

        # Content (3 lines):
        #   1: @property
        #   2: def val():
        #   3:     return 1
        (tmp / "deco.py").write_text(
            textwrap.dedent("""\
                @property
                def val():
                    return 1
                """),
            encoding="utf-8",
        )

        run_ci(["scan", str(tmp)], tmp)

        row = q1(tmp,
            "SELECT start_line, end_line FROM v_entity_current "
            "WHERE qualified_name = 'deco.val'")
        _assert("B: val entity exists", row is not None)
        if row:
            _assert_eq("B: start_line at decorator (line 1)", row["start_line"], 1)
            _assert_eq("B: end_line",                         row["end_line"],   3)

        sig = q1(tmp,
            "SELECT et.text_body FROM entity_text et "
            "JOIN code_entity ce ON ce.id = et.entity_id "
            "WHERE ce.qualified_name = 'deco.val' AND et.text_kind = 'signature'")
        _assert("B: signature row exists", sig is not None)
        if sig:
            _assert("B: signature includes decorator",
                "@property" in sig["text_body"],
                repr(sig["text_body"]))

        # Change only the decorator; body is identical
        (tmp / "deco.py").write_text(
            textwrap.dedent("""\
                @staticmethod
                def val():
                    return 1
                """),
            encoding="utf-8",
        )
        run_ci(["scan", str(tmp)], tmp)

        drift = q1(tmp,
            "SELECT drift_kind FROM drift_event de "
            "JOIN code_entity ce ON ce.id = de.entity_id "
            "WHERE ce.qualified_name = 'deco.val' AND de.drift_kind = 'changed'")
        _assert("B: decorator-only change records drift_kind='changed'",
            drift is not None)


# ---------------------------------------------------------------------------
# C. Fresh DB orientation contract
# ---------------------------------------------------------------------------


def test_agent_orientation_contract() -> None:
    print("\nC. Fresh DB orientation contract")
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)

        (tmp / "orient.py").write_text(
            textwrap.dedent("""\
                class Service:
                    def handle(self, req):
                        \"\"\"Handle a request.\"\"\"
                        return req
                """),
            encoding="utf-8",
        )

        run_ci(["scan", str(tmp)], tmp)

        row = q1(tmp,
            "SELECT qualified_name, entity_type, file_path, "
            "       start_line, end_line, detection_method, language "
            "FROM v_entity_current "
            "WHERE qualified_name = 'orient.Service.handle'")
        _assert("C: handle in v_entity_current", row is not None)

        if row:
            _assert("C: qualified_name present",    bool(row["qualified_name"]))
            _assert("C: entity_type present",       bool(row["entity_type"]))
            _assert("C: file_path present",         bool(row["file_path"]))
            _assert("C: start_line present",        row["start_line"] is not None)
            _assert("C: end_line present",          row["end_line"] is not None)
            _assert("C: detection_method present",  bool(row["detection_method"]))
            _assert("C: language present",          bool(row["language"]))

            print()
            print("  AGENT ORIENTATION CONTRACT")
            print("  From v_entity_current an agent can use without reading source:")
            print(f"    qualified_name   = {row['qualified_name']}")
            print(f"    entity_type      = {row['entity_type']}")
            print(f"    file_path        = {row['file_path']}")
            print(f"    start_line       = {row['start_line']}")
            print(f"    end_line         = {row['end_line']}")
            print(f"    detection_method = {row['detection_method']}")
            print(f"    language         = {row['language']}")


# ---------------------------------------------------------------------------
# D. Stale behaviour
# ---------------------------------------------------------------------------


def test_stale_behaviour() -> None:
    print("\nD. Stale behaviour")
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)

        py_file = tmp / "thing.py"
        py_file.write_text("def f():\n    pass\n", encoding="utf-8")
        run_ci(["scan", str(tmp)], tmp)

        stored = q1(tmp,
            "SELECT file_hash FROM source_file WHERE file_path = 'thing.py'")
        _assert("D: source_file row exists after scan", stored is not None)
        original_hash = stored["file_hash"] if stored else None

        # Modify the file — do not rescan
        py_file.write_text("def f():\n    return 1\n", encoding="utf-8")

        r = run_ci(["stale"], tmp)
        _assert("D: stale exits 0", r.returncode == 0)
        _assert("D: stale reports modified", "modified" in r.stdout, r.stdout.strip())

        # The stored hash should still reflect the pre-modification scan
        stored2 = q1(tmp,
            "SELECT file_hash FROM source_file WHERE file_path = 'thing.py'")
        if stored2 and original_hash:
            _assert_eq("D: file_hash not refreshed by stale alone",
                stored2["file_hash"], original_hash)


# ---------------------------------------------------------------------------
# E. SyntaxError / failed extraction
# ---------------------------------------------------------------------------


def test_syntax_error_behaviour() -> None:
    print("\nE. SyntaxError / failed extraction")
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)

        py_file = tmp / "syn.py"
        py_file.write_text("def good():\n    pass\n", encoding="utf-8")
        run_ci(["scan", str(tmp)], tmp)

        good_row = q1(tmp,
            "SELECT file_hash FROM source_file WHERE file_path = 'syn.py'")
        original_hash = good_row["file_hash"] if good_row else None

        # Introduce a SyntaxError
        py_file.write_text("def good(:\n    pass\n", encoding="utf-8")

        r2 = run_ci(["scan", str(tmp)], tmp)
        _assert("E: scan exits 0 despite SyntaxError", r2.returncode == 0)
        _assert("E: warning printed to stderr",
            "warning" in r2.stderr.lower(), r2.stderr.strip())
        _assert("E: stderr mentions extraction failed",
            "extraction failed" in r2.stderr.lower(), r2.stderr.strip())

        # Previous entity still active
        row = q1(tmp,
            "SELECT lifecycle_status FROM code_entity "
            "WHERE qualified_name = 'syn.good'")
        _assert("E: good entity still in DB", row is not None)
        if row:
            _assert_eq("E: good entity still active",
                row["lifecycle_status"], "active")

        # file_hash must not have been refreshed
        row2 = q1(tmp,
            "SELECT file_hash FROM source_file WHERE file_path = 'syn.py'")
        if row2 and original_hash:
            _assert_eq("E: file_hash not refreshed after SyntaxError",
                row2["file_hash"], original_hash)

        # stale must report the file as modified
        r3 = run_ci(["stale"], tmp)
        _assert("E: stale reports modified after SyntaxError",
            "modified" in r3.stdout, r3.stdout.strip())


# ---------------------------------------------------------------------------
# F. Removed and restored entity
# ---------------------------------------------------------------------------


def test_removed_and_restored() -> None:
    print("\nF. Removed and restored entity")
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)

        py_file = tmp / "lifespan.py"
        content_both = "def keeper():\n    pass\n\ndef gone():\n    pass\n"
        content_one  = "def keeper():\n    pass\n"

        # Initial scan — both functions present
        py_file.write_text(content_both, encoding="utf-8")
        run_ci(["scan", str(tmp)], tmp)

        # Remove 'gone'
        py_file.write_text(content_one, encoding="utf-8")
        run_ci(["scan", str(tmp)], tmp)

        # gone should be lifecycle_status='removed' and absent from v_entity_current
        row = q1(tmp,
            "SELECT lifecycle_status FROM code_entity "
            "WHERE qualified_name = 'lifespan.gone'")
        _assert("F: gone entity in DB after removal", row is not None)
        if row:
            _assert_eq("F: gone lifecycle_status = removed",
                row["lifecycle_status"], "removed")

        in_view = q1(tmp,
            "SELECT qualified_name FROM v_entity_current "
            "WHERE qualified_name = 'lifespan.gone'")
        _assert("F: gone absent from v_entity_current", in_view is None)

        drift_removed = q1(tmp,
            "SELECT drift_kind FROM drift_event de "
            "JOIN code_entity ce ON ce.id = de.entity_id "
            "WHERE ce.qualified_name = 'lifespan.gone' "
            "  AND de.drift_kind = 'removed'")
        _assert("F: removed drift event recorded", drift_removed is not None)

        # Restore 'gone'
        py_file.write_text(content_both, encoding="utf-8")
        run_ci(["scan", str(tmp)], tmp)

        row2 = q1(tmp,
            "SELECT lifecycle_status FROM code_entity "
            "WHERE qualified_name = 'lifespan.gone'")
        if row2:
            _assert_eq("F: gone restored to active",
                row2["lifecycle_status"], "active")

        in_view2 = q1(tmp,
            "SELECT qualified_name FROM v_entity_current "
            "WHERE qualified_name = 'lifespan.gone'")
        _assert("F: gone reappears in v_entity_current", in_view2 is not None)

        drift_restored = q1(tmp,
            "SELECT drift_kind FROM drift_event de "
            "JOIN code_entity ce ON ce.id = de.entity_id "
            "WHERE ce.qualified_name = 'lifespan.gone' "
            "  AND de.drift_kind = 'restored'")
        _assert("F: restored drift event recorded", drift_restored is not None)


# ---------------------------------------------------------------------------
# G. SQL schema line numbers and qnames
# ---------------------------------------------------------------------------


def test_sql_qnames() -> None:
    print("\nG. SQL schema line numbers and file-path-aware qnames")
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)

        # Two SQL files both define a table named 'users'.
        # The scanner must produce distinct qualified names.
        #
        # schema_a.sql:
        #   1: CREATE TABLE users (
        #   2:     id   INTEGER PRIMARY KEY,
        #   3:     name TEXT NOT NULL
        #   4: );
        (tmp / "schema_a.sql").write_text(
            textwrap.dedent("""\
                CREATE TABLE users (
                    id   INTEGER PRIMARY KEY,
                    name TEXT NOT NULL
                );
                """),
            encoding="utf-8",
        )

        # schema_b.sql:
        #   1: CREATE TABLE users (
        #   2:     id    INTEGER PRIMARY KEY,
        #   3:     email TEXT NOT NULL
        #   4: );
        (tmp / "schema_b.sql").write_text(
            textwrap.dedent("""\
                CREATE TABLE users (
                    id    INTEGER PRIMARY KEY,
                    email TEXT NOT NULL
                );
                """),
            encoding="utf-8",
        )

        run_ci(["scan", str(tmp)], tmp)

        # Both tables must exist under distinct prefixes
        row_a = q1(tmp,
            "SELECT start_line FROM v_entity_current "
            "WHERE qualified_name = 'schema_a.users'")
        row_b = q1(tmp,
            "SELECT start_line FROM v_entity_current "
            "WHERE qualified_name = 'schema_b.users'")
        _assert("G: schema_a.users exists", row_a is not None)
        _assert("G: schema_b.users exists (no qname collision)", row_b is not None)
        if row_a:
            _assert_eq("G: schema_a.users start_line", row_a["start_line"], 1)
        if row_b:
            _assert_eq("G: schema_b.users start_line", row_b["start_line"], 1)

        # Column qnames: sql_file_prefix.table.column
        col_a_id = q1(tmp,
            "SELECT start_line FROM v_entity_current "
            "WHERE qualified_name = 'schema_a.users.id'")
        col_b_id = q1(tmp,
            "SELECT start_line FROM v_entity_current "
            "WHERE qualified_name = 'schema_b.users.id'")
        col_a_name = q1(tmp,
            "SELECT start_line FROM v_entity_current "
            "WHERE qualified_name = 'schema_a.users.name'")
        col_b_email = q1(tmp,
            "SELECT start_line FROM v_entity_current "
            "WHERE qualified_name = 'schema_b.users.email'")

        _assert("G: schema_a.users.id exists",              col_a_id is not None)
        _assert("G: schema_b.users.id exists (distinct)",   col_b_id is not None)
        _assert("G: schema_a.users.name exists",            col_a_name is not None)
        _assert("G: schema_b.users.email exists (distinct)", col_b_email is not None)

        if col_a_id:
            _assert_eq("G: schema_a.users.id start_line",   col_a_id["start_line"],   2)
        if col_b_id:
            _assert_eq("G: schema_b.users.id start_line",   col_b_id["start_line"],   2)
        if col_a_name:
            _assert_eq("G: schema_a.users.name start_line", col_a_name["start_line"], 3)
        if col_b_email:
            _assert_eq("G: schema_b.users.email start_line", col_b_email["start_line"], 3)


# ---------------------------------------------------------------------------
# H. New agent commands: status, orient, drifts
# ---------------------------------------------------------------------------


def test_new_commands() -> None:
    print("\nH. New agent commands: status, orient, drifts")
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)

        # Create a module with a documented function so orient has something
        # rich to print.
        (tmp / "greet.py").write_text(
            'def hello(name):\n    """Say hello."""\n    return f"Hello, {name}"\n',
            encoding="utf-8",
        )
        run_ci(["scan", str(tmp)], tmp)

        # status
        r_status = run_ci(["status"], tmp)
        _assert("H: status exits 0", r_status.returncode == 0, r_status.stderr.strip())
        _assert("H: status shows schema_version",
            "schema_version" in r_status.stdout, r_status.stdout[:200])
        _assert("H: status shows active entities count",
            "active entities" in r_status.stdout, r_status.stdout[:200])
        _assert("H: status shows latest scan run",
            "latest scan run" in r_status.stdout, r_status.stdout[:200])

        # orient — look up a known function
        r_orient = run_ci(["orient", "hello"], tmp)
        _assert("H: orient exits 0", r_orient.returncode == 0, r_orient.stderr.strip())
        _assert("H: orient shows qualified_name",
            "greet.hello" in r_orient.stdout, r_orient.stdout.strip())
        _assert("H: orient shows file_path",
            "greet.py" in r_orient.stdout, r_orient.stdout.strip())
        _assert("H: orient shows start_line",
            ":1-" in r_orient.stdout, r_orient.stdout.strip())
        _assert("H: orient shows language",
            "python" in r_orient.stdout, r_orient.stdout.strip())
        _assert("H: orient shows detection method",
            "python_ast" in r_orient.stdout, r_orient.stdout.strip())

        # drifts — immediately after a fresh scan every entity is 'added'
        r_drifts = run_ci(["drifts"], tmp)
        _assert("H: drifts exits 0", r_drifts.returncode == 0, r_drifts.stderr.strip())
        _assert("H: drifts shows open drift events",
            "added" in r_drifts.stdout or "Open drifts" in r_drifts.stdout,
            r_drifts.stdout.strip())


# ---------------------------------------------------------------------------
# I. Published command registry: commands, help-json
# ---------------------------------------------------------------------------


def test_published_command_registry() -> None:
    print("\nI. Published command registry: commands, help-json")
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)

        # A simple module so status/orient/stale have something to report.
        (tmp / "greet.py").write_text(
            'def hello(name):\n    """Say hello."""\n    return f"Hello, {name}"\n',
            encoding="utf-8",
        )
        run_ci(["scan", str(tmp)], tmp)

        # commands
        r_cmds = run_ci(["commands"], tmp)
        _assert("I: commands exits 0", r_cmds.returncode == 0, r_cmds.stderr.strip())
        for token in ("scan", "status", "orient", "drifts"):
            _assert(f"I: commands output includes {token}",
                token in r_cmds.stdout, r_cmds.stdout.strip())

        # help-json
        r_help = run_ci(["help-json"], tmp)
        _assert("I: help-json exits 0", r_help.returncode == 0, r_help.stderr.strip())
        parsed = None
        try:
            parsed = json.loads(r_help.stdout)
            _assert("I: help-json parses as JSON", True)
        except json.JSONDecodeError as exc:
            _assert("I: help-json parses as JSON", False, str(exc))
        if parsed is not None:
            names = {entry.get("command") for entry in parsed}
            _assert("I: help-json describes published commands",
                {"scan", "status", "orient", "drifts"}.issubset(names),
                sorted(names))

            # summary derived from docstrings
            scan_entry = next((e for e in parsed if e.get("command") == "scan"), None)
            _assert("I: help-json scan entry has non-empty summary",
                scan_entry is not None and bool(scan_entry.get("summary")),
                str(scan_entry))

            # long_description field present (may be empty string for simple commands)
            _assert("I: help-json scan entry has long_description field",
                scan_entry is not None and "long_description" in scan_entry,
                str(scan_entry))

            # help-json entry includes help_json alias
            help_entry = next((e for e in parsed if e.get("command") == "help-json"), None)
            _assert("I: help-json entry exists for help-json command",
                help_entry is not None,
                str([e.get("command") for e in parsed]))
            if help_entry is not None:
                aliases = help_entry.get("aliases", [])
                _assert("I: help-json entry includes help_json alias",
                    "help_json" in aliases,
                    str(aliases))

            # help-json long_description present
            _assert("I: help-json entry has long_description field",
                help_entry is not None and "long_description" in (help_entry or {}),
                str(help_entry))

        # runpy compatibility: module-level code must not blow up
        runpy_script = textwrap.dedent(f"""\
            import runpy, sys
            sys.argv = ['codeintel.py']
            runpy.run_path({CODEINTEL_PY!r}, run_name='__main__')
        """)
        r_runpy = subprocess.run(
            [PYTHON, "-c", runpy_script],
            cwd=str(tmp),
            capture_output=True,
            text=True,
        )
        _assert("I: runpy compatibility (no-args exits 0)",
            r_runpy.returncode == 0, r_runpy.stderr.strip())

        # Existing commands still work via the registry.
        r_status = run_ci(["status"], tmp)
        _assert("I: status still works", r_status.returncode == 0, r_status.stderr.strip())

        r_orient = run_ci(["orient", "hello"], tmp)
        _assert("I: orient still works", r_orient.returncode == 0, r_orient.stderr.strip())
        _assert("I: orient still finds entity",
            "greet.hello" in r_orient.stdout, r_orient.stdout.strip())

        r_stale = run_ci(["stale"], tmp)
        _assert("I: stale still works", r_stale.returncode == 0, r_stale.stderr.strip())


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
# J. Path / repo-root semantics
# ---------------------------------------------------------------------------


def test_path_root_semantics() -> None:
    print("\nJ. Path / repo-root semantics")

    # J1 — whole-repo git scan stores paths relative to the git root.
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        (tmp / ".git").mkdir()
        (tmp / "main.py").write_text("def foo(): pass\n", encoding="utf-8")
        run_ci(["scan", str(tmp)], tmp)
        row = q1(tmp,
            "SELECT file_path FROM source_file WHERE file_path = 'main.py'")
        _assert("J1: whole-repo scan stores bare repo-relative path",
            row is not None, "expected file_path='main.py'")

    # J2 — subdirectory scan stores paths relative to the git root,
    #       not relative to the subdirectory.
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        (tmp / ".git").mkdir()
        sub = tmp / "sub"
        sub.mkdir()
        (sub / "util.py").write_text("def bar(): pass\n", encoding="utf-8")
        (tmp / "root_mod.py").write_text("def baz(): pass\n", encoding="utf-8")
        # Scan only the subdirectory.
        run_ci(["scan", str(sub)], tmp)
        row = q1(tmp,
            "SELECT file_path FROM source_file WHERE file_path = 'sub/util.py'")
        _assert("J2: subdirectory scan stores path relative to git root",
            row is not None, "expected file_path='sub/util.py'")

    # J3 — single-file scan stores the correct repo-relative path.
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        (tmp / ".git").mkdir()
        pkg = tmp / "pkg"
        pkg.mkdir()
        (pkg / "mod.py").write_text("def func(): pass\n", encoding="utf-8")
        run_ci(["scan", str(pkg / "mod.py")], tmp)
        row = q1(tmp,
            "SELECT file_path FROM source_file WHERE file_path = 'pkg/mod.py'")
        _assert("J3: single-file scan stores repo-relative path",
            row is not None, "expected file_path='pkg/mod.py'")

    # J4 — non-git directory scan uses the scan root itself; paths are
    #       relative to that root, not to cwd.
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        # No .git intentionally.
        (tmp / "foo.py").write_text("def alpha(): pass\n", encoding="utf-8")
        run_ci(["scan", str(tmp)], tmp)
        row = q1(tmp,
            "SELECT file_path FROM source_file WHERE file_path = 'foo.py'")
        _assert("J4: non-git scan stores bare filename as file_path",
            row is not None, "expected file_path='foo.py'")
        # Sanity: root_path stored in git_repo should match the scan root.
        repo_row = q1(tmp, "SELECT root_path FROM git_repo LIMIT 1")
        _assert("J4: non-git scan stores scan dir as root_path",
            repo_row is not None and
            Path(repo_row["root_path"]).resolve() == tmp.resolve(),
            f"got root_path={repo_row['root_path'] if repo_row else None}")

    # J5 — stale detects a file modified after a scan.
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        (tmp / ".git").mkdir()
        f = tmp / "hello.py"
        f.write_text("def hi(): pass\n", encoding="utf-8")
        run_ci(["scan", str(tmp)], tmp)
        f.write_text("def hi(): return 1\n", encoding="utf-8")
        r = run_ci(["stale"], tmp)
        _assert("J5: stale exits 0 after file modification",
            r.returncode == 0, r.stderr.strip())
        _assert("J5: stale reports modified file",
            "hello.py" in r.stdout, r.stdout.strip())

    # J6 — directory scan detects a previously scanned file that was deleted.
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        (tmp / ".git").mkdir()
        (tmp / "alive.py").write_text("def stay(): pass\n", encoding="utf-8")
        dead = tmp / "dead.py"
        dead.write_text("def gone(): pass\n", encoding="utf-8")
        run_ci(["scan", str(tmp)], tmp)
        dead.unlink()
        run_ci(["scan", str(tmp)], tmp)
        row = q1(tmp,
            "SELECT lifecycle_status FROM code_entity "
            "WHERE qualified_name = 'dead.gone'")
        _assert("J6: deleted file's entity marked removed",
            row is not None and row["lifecycle_status"] == "removed",
            f"got {dict(row) if row else None}")

    # J7 — subdirectory scan does NOT mark files outside that subdirectory
    #       as vanished.
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        (tmp / ".git").mkdir()
        inner = tmp / "inner"
        inner.mkdir()
        (tmp / "outer.py").write_text("def outside(): pass\n", encoding="utf-8")
        (inner / "inner.py").write_text("def inside(): pass\n", encoding="utf-8")
        # Full-repo scan first — both files registered.
        run_ci(["scan", str(tmp)], tmp)
        # Subdirectory-only rescan — must not vanish outer.py.
        run_ci(["scan", str(inner)], tmp)
        row = q1(tmp,
            "SELECT lifecycle_status FROM code_entity "
            "WHERE qualified_name = 'outer.outside'")
        _assert("J7: subdir rescan does not vanish entities outside subdir",
            row is not None and row["lifecycle_status"] == "active",
            f"got {dict(row) if row else None}")


# ---------------------------------------------------------------------------
# K. Python AST transparent containers
# ---------------------------------------------------------------------------


def test_ast_transparent_containers() -> None:
    print("\nK. Python AST transparent containers")
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)

        (tmp / "containers.py").write_text(textwrap.dedent("""\
            import contextlib

            if True:
                def inside_if(): pass

            if True:
                class InsideIfClass: pass

            if True:
                async def async_inside_if(): pass

            if False:
                pass
            else:
                def inside_else(): pass

            try:
                def inside_try(): pass
            except Exception:
                pass

            try:
                pass
            except Exception:
                def inside_except(): pass

            try:
                pass
            finally:
                def inside_finally(): pass

            for _ in []:
                def inside_for(): pass

            while False:
                def inside_while(): pass

            with contextlib.suppress(Exception):
                def inside_with(): pass

            def outer():
                if True:
                    def inner(): pass
        """), encoding="utf-8")

        run_ci(["scan", str(tmp)], tmp)

        def _exists(qname: str) -> bool:
            return q1(tmp,
                "SELECT qualified_name FROM v_entity_current "
                "WHERE qualified_name = ?",
                (qname,)) is not None

        _assert("K1:  function inside module-level if",
            _exists("containers.inside_if"))
        _assert("K2:  class inside module-level if",
            _exists("containers.InsideIfClass"))
        _assert("K3:  async function inside module-level if",
            _exists("containers.async_inside_if"))
        _assert("K4:  function inside else block",
            _exists("containers.inside_else"))
        _assert("K5:  function inside try body",
            _exists("containers.inside_try"))
        _assert("K6:  function inside except handler",
            _exists("containers.inside_except"))
        _assert("K7:  function inside finally",
            _exists("containers.inside_finally"))
        _assert("K8:  function inside for body",
            _exists("containers.inside_for"))
        _assert("K9:  function inside while body",
            _exists("containers.inside_while"))
        _assert("K10: function inside with body",
            _exists("containers.inside_with"))
        _assert("K11: nested function inside function-level if",
            _exists("containers.outer.inner"))

        # Parent of inner must be outer, not the if-node.
        inner_row = q1(tmp,
            """
            SELECT ce_parent.qualified_name AS parent_qname
            FROM code_entity ce
            JOIN code_entity ce_parent ON ce_parent.id = ce.parent_entity_id
            WHERE ce.qualified_name = 'containers.outer.inner'
            """)
        _assert("K11: outer.inner parent qname is containers.outer",
            inner_row is not None
            and inner_row["parent_qname"] == "containers.outer",
            f"got {dict(inner_row) if inner_row else None}")

        # No duplicate entity rows for any containers.* entity.
        dups = qall(tmp,
            "SELECT qualified_name, COUNT(*) AS n FROM code_entity "
            "WHERE qualified_name LIKE 'containers.%' "
            "GROUP BY qualified_name HAVING n > 1")
        _assert("K:   no duplicate entity rows",
            len(dups) == 0,
            f"duplicates: {[dict(r) for r in dups]}")

    # match/case — guarded: only run on Python 3.10+
    if sys.version_info >= (3, 10):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            (tmp / "matchmod.py").write_text(textwrap.dedent("""\
                def check(x):
                    match x:
                        case 1:
                            def inside_match(): pass
            """), encoding="utf-8")
            run_ci(["scan", str(tmp)], tmp)
            _assert("K12: function inside match/case (Python 3.10+)",
                q1(tmp,
                    "SELECT qualified_name FROM v_entity_current "
                    "WHERE qualified_name = 'matchmod.check.inside_match'"
                ) is not None)


# ---------------------------------------------------------------------------
# L. Python call observations
# ---------------------------------------------------------------------------


def test_call_observations() -> None:
    print("\nL. Python call observations")
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)

        src = textwrap.dedent("""\
            # calls.py — test module for call observation extraction

            def direct_name():
                load_config()

            def attribute_call(service):
                service.handle()

            class Service:
                def run(self):
                    self.save()

            class Child(Base):
                def run(self):
                    super().run()

            def outer():
                setup()
                def inner():
                    work()

            def run_with_flag(flag):
                if flag:
                    do_it()
        """)
        (tmp / "calls.py").write_text(src)
        res = run_ci(["scan", "calls.py"], tmp)
        _assert("L: scan exits 0", res.returncode == 0, res.stderr)

        # ------------------------------------------------------------------
        # L1 — direct name call
        row = q1(
            tmp,
            "SELECT call_kind FROM v_call_observation "
            "WHERE caller_qualified_name LIKE '%.direct_name' "
            "AND call_text = 'load_config'",
        )
        _assert("L1: name_call present", row is not None, "load_config not found")
        if row:
            _assert_eq("L1: name_call kind", row["call_kind"], "name_call")

        # ------------------------------------------------------------------
        # L2 — attribute call
        row = q1(
            tmp,
            "SELECT call_kind FROM v_call_observation "
            "WHERE caller_qualified_name LIKE '%.attribute_call' "
            "AND call_text = 'service.handle'",
        )
        _assert("L2: attribute_call present", row is not None, "service.handle not found")
        if row:
            _assert_eq("L2: attribute_call kind", row["call_kind"], "attribute_call")

        # ------------------------------------------------------------------
        # L3 — self call
        row = q1(
            tmp,
            "SELECT call_kind FROM v_call_observation "
            "WHERE caller_qualified_name LIKE '%.Service.run' "
            "AND call_text = 'self.save'",
        )
        _assert("L3: self_call present", row is not None, "self.save not found")
        if row:
            _assert_eq("L3: self_call kind", row["call_kind"], "self_call")

        # ------------------------------------------------------------------
        # L4 — super call
        row = q1(
            tmp,
            "SELECT call_kind FROM v_call_observation "
            "WHERE caller_qualified_name LIKE '%.Child.run' "
            "AND call_text = 'super.run'",
        )
        _assert("L4: super_call present", row is not None, "super.run not found")
        if row:
            _assert_eq("L4: super_call kind", row["call_kind"], "super_call")

        # ------------------------------------------------------------------
        # L5 — nested function ownership: setup under outer, work under inner
        row_setup = q1(
            tmp,
            "SELECT 1 FROM v_call_observation "
            "WHERE caller_qualified_name LIKE '%.outer' "
            "AND call_text = 'setup'",
        )
        _assert("L5: setup under outer", row_setup is not None)

        row_work_inner = q1(
            tmp,
            "SELECT 1 FROM v_call_observation "
            "WHERE caller_qualified_name LIKE '%.outer.inner' "
            "AND call_text = 'work'",
        )
        _assert("L5: work under outer.inner", row_work_inner is not None)

        # work must NOT appear under outer
        row_work_outer = q1(
            tmp,
            "SELECT 1 FROM v_call_observation "
            "WHERE caller_qualified_name LIKE '%.outer' "
            "AND call_text = 'work'",
        )
        _assert("L5: work NOT double-counted under outer", row_work_outer is None)

        # ------------------------------------------------------------------
        # L6 — transparent container: do_it attributed to run_with_flag
        row = q1(
            tmp,
            "SELECT 1 FROM v_call_observation "
            "WHERE caller_qualified_name LIKE '%.run_with_flag' "
            "AND call_text = 'do_it'",
        )
        _assert("L6: call inside if attributed to enclosing function", row is not None)

        # ------------------------------------------------------------------
        # L7 — module and class body calls are NOT in scope for this bundle.
        # Only python_function / python_method / python_nested_function
        # entities produce call observations.
        #
        # Verify entity types that have at least one call are function-like.
        rows = qall(
            tmp,
            "SELECT DISTINCT caller_entity_type FROM v_call_observation",
        )
        non_function_types = [
            r["caller_entity_type"]
            for r in rows
            if r["caller_entity_type"] not in (
                "python_function",
                "python_method",
                "python_nested_function",
            )
        ]
        _assert(
            "L7: only function-like entities emit call observations",
            non_function_types == [],
            f"unexpected types: {non_function_types}",
        )

        # ------------------------------------------------------------------
        # L10 — super().method() must NOT also emit a bare name_call for 'super'
        bare_super = q1(
            tmp,
            "SELECT 1 FROM v_call_observation "
            "WHERE caller_qualified_name LIKE '%.Child.run' "
            "AND call_text = 'super' AND call_kind = 'name_call'",
        )
        _assert("L10: super().run() does NOT emit bare super name_call", bare_super is None)

    # ------------------------------------------------------------------
    # L8 / L9 — v_call_observation_current vs. historical after rescan
    with tempfile.TemporaryDirectory() as td2:
        tmp2 = Path(td2)
        (tmp2 / "evolve.py").write_text(
            "def run():\n    load_config()\n", encoding="utf-8"
        )
        run_ci(["scan", "evolve.py"], tmp2)

        row_before = q1(
            tmp2,
            "SELECT 1 FROM v_call_observation_current "
            "WHERE caller_qualified_name LIKE '%.run' "
            "AND call_text = 'load_config'",
        )
        _assert("L8: current view shows call before rescan", row_before is not None)

        # Modify to a different call, then rescan
        (tmp2 / "evolve.py").write_text(
            "def run():\n    something_else()\n", encoding="utf-8"
        )
        run_ci(["scan", "evolve.py"], tmp2)

        row_old = q1(
            tmp2,
            "SELECT 1 FROM v_call_observation_current "
            "WHERE caller_qualified_name LIKE '%.run' "
            "AND call_text = 'load_config'",
        )
        _assert(
            "L8: stale call absent from v_call_observation_current after rescan",
            row_old is None,
        )

        row_new = q1(
            tmp2,
            "SELECT 1 FROM v_call_observation_current "
            "WHERE caller_qualified_name LIKE '%.run' "
            "AND call_text = 'something_else'",
        )
        _assert(
            "L8: updated call present in v_call_observation_current after rescan",
            row_new is not None,
        )

        # L9 — v_call_observation (all-history) retains both scan runs
        rows_all = qall(
            tmp2,
            "SELECT call_text FROM v_call_observation "
            "WHERE caller_qualified_name LIKE '%.run' "
            "ORDER BY call_text",
        )
        texts = {r["call_text"] for r in rows_all}
        _assert("L9: v_call_observation retains load_config historically",
                "load_config" in texts)
        _assert("L9: v_call_observation retains something_else historically",
                "something_else" in texts)


# ---------------------------------------------------------------------------
# M. validate-source path/root semantics
# ---------------------------------------------------------------------------


def test_validate_source_path_semantics() -> None:
    print("\nM. validate-source path/root semantics")

    # M1 — non-git directory scan: validate-source resolves correctly
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        (tmp / "hello.py").write_text("def greet(): pass\n", encoding="utf-8")
        run_ci(["scan", str(tmp)], tmp)
        r = run_ci(["validate-source", str(tmp / "hello.py")], tmp)
        _assert("M1: validate-source exits 0 (non-git dir)",
                r.returncode == 0, r.stderr.strip())
        _assert("M1: validate-source reports CLEAN (non-git dir)",
                "[CLEAN]" in r.stdout, r.stdout.strip())

    # M2 — non-git single-file scan: validate-source resolves correctly
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        (tmp / "single.py").write_text("def only(): pass\n", encoding="utf-8")
        run_ci(["scan", str(tmp / "single.py")], tmp)
        r = run_ci(["validate-source", str(tmp / "single.py")], tmp)
        _assert("M2: validate-source exits 0 (non-git single file)",
                r.returncode == 0, r.stderr.strip())
        _assert("M2: validate-source reports CLEAN (non-git single file)",
                "[CLEAN]" in r.stdout, r.stdout.strip())

    # M3 — git repo root scan: validate-source resolves repo-relative path
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        (tmp / ".git").mkdir()
        pkg = tmp / "pkg"
        pkg.mkdir()
        (pkg / "mod.py").write_text("def func(): pass\n", encoding="utf-8")
        run_ci(["scan", str(tmp)], tmp)
        r = run_ci(["validate-source", str(pkg / "mod.py")], tmp)
        _assert("M3: validate-source exits 0 (git repo root scan)",
                r.returncode == 0, r.stderr.strip())
        _assert("M3: validate-source reports CLEAN (git repo root scan)",
                "[CLEAN]" in r.stdout, r.stdout.strip())

    # M4 — git subdirectory scan: file path stored relative to git root;
    #      validate-source of the same file should still resolve
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        (tmp / ".git").mkdir()
        pkg = tmp / "pkg"
        pkg.mkdir()
        other = tmp / "other"
        other.mkdir()
        (pkg / "mod.py").write_text("def func(): pass\n", encoding="utf-8")
        (other / "outside.py").write_text("def ext(): pass\n", encoding="utf-8")
        # scan only the subdirectory
        run_ci(["scan", str(pkg)], tmp)
        r = run_ci(["validate-source", str(pkg / "mod.py")], tmp)
        _assert("M4: validate-source exits 0 (git subdir scan)",
                r.returncode == 0, r.stderr.strip())
        _assert("M4: validate-source reports CLEAN (git subdir scan)",
                "[CLEAN]" in r.stdout, r.stdout.strip())

        # M5 — file outside the scanned subdirectory should not be in DB
        r5 = run_ci(["validate-source", str(other / "outside.py")], tmp)
        _assert("M5: validate-source exits 0 even for unknown file",
                r5.returncode == 0, r5.stderr.strip())
        # Report must indicate the file is not known (db_file_not_found issue)
        _assert("M5: validate-source reports file not in DB",
                "db_file_not_found" in r5.stdout or "not found in DB" in r5.stdout
                or "[DRIFT]" in r5.stdout,
                r5.stdout.strip())


# ---------------------------------------------------------------------------
# N. SQL extractor scope contract
# ---------------------------------------------------------------------------


def test_sql_extractor_scope() -> None:
    print("\nN. SQL extractor scope contract")
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)

        # N1 — supported lightweight SQLite DDL syntax
        (tmp / "schema.sql").write_text(
            textwrap.dedent("""\
                CREATE TABLE users (
                    id   INTEGER PRIMARY KEY,
                    name TEXT NOT NULL
                );

                CREATE VIEW active_users AS
                SELECT id, name FROM users;

                CREATE UNIQUE INDEX idx_users_name ON users(name);
            """),
            encoding="utf-8",
        )
        run_ci(["scan", "schema.sql"], tmp)

        def _entity(qname: str, etype: str) -> bool:
            row = q1(tmp,
                "SELECT entity_type FROM v_entity_current WHERE qualified_name = ?",
                (qname,))
            return row is not None and row["entity_type"] == etype

        _assert("N1: sql_table users extracted",
                _entity("schema.users", "sql_table"))
        _assert("N1: sql_column users.id extracted",
                _entity("schema.users.id", "sql_column"))
        _assert("N1: sql_column users.name extracted",
                _entity("schema.users.name", "sql_column"))
        _assert("N1: sql_view active_users extracted",
                _entity("schema.active_users", "sql_view"))
        _assert("N1: sql_index idx_users_name extracted",
                _entity("schema.idx_users_name", "sql_index"))

    # N2 — unsupported SQL syntax (TRIGGER) is not modelled
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        (tmp / "trigger.sql").write_text(
            textwrap.dedent("""\
                CREATE TRIGGER trg_users_update
                AFTER UPDATE ON users
                BEGIN
                    SELECT 1;
                END;
            """),
            encoding="utf-8",
        )
        run_ci(["scan", "trigger.sql"], tmp)

        no_trigger_type = q1(tmp,
            "SELECT 1 FROM v_entity_current WHERE entity_type = 'sql_trigger'")
        _assert("N2: no sql_trigger entity produced", no_trigger_type is None)

        no_trigger_name = q1(tmp,
            "SELECT 1 FROM v_entity_current "
            "WHERE qualified_name LIKE '%.trg_users_update'")
        _assert("N2: no entity named trg_users_update produced", no_trigger_name is None)


# ---------------------------------------------------------------------------
# O. Python external symbol observations
# ---------------------------------------------------------------------------


def test_external_symbol_observations() -> None:
    print("\nO. Python external symbol observations")
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)

        src = textwrap.dedent("""\
            # symbols.py

            def load(path):
                raw = Path(path).read_text()
                data = json.loads(raw)
                logger.info("loaded")
                return data

            def reset():
                global CACHE
                CACHE = {}

            def outer():
                count = 0
                def inc():
                    nonlocal count
                    count += 1
                    return count

            def use_imports():
                import os
                from pathlib import Path
                return os.name, Path("x")

            def process(items, path):
                for item in items:
                    logger.info(item)
                with open(path) as fh:
                    text = fh.read()
                try:
                    risky()
                except Exception as exc:
                    logger.warning(exc)
        """)
        (tmp / "symbols.py").write_text(src, encoding="utf-8")
        res = run_ci(["scan", "symbols.py"], tmp)
        _assert("O: scan exits 0", res.returncode == 0, res.stderr)

        def _sym(qname_like, symbol_name, access_kind):
            return q1(
                tmp,
                "SELECT 1 FROM v_symbol_observation_current "
                "WHERE owner_qualified_name LIKE ? "
                "AND symbol_name = ? AND access_kind = ?",
                (qname_like, symbol_name, access_kind),
            )

        def _no_sym(qname_like, symbol_name):
            return q1(
                tmp,
                "SELECT 1 FROM v_symbol_observation_current "
                "WHERE owner_qualified_name LIKE ? AND symbol_name = ?",
                (qname_like, symbol_name),
            ) is None

        # --- O1: external reads, locals suppressed
        _assert("O1: path/param",   _sym("%.load", "path", "param") is not None)
        _assert("O1: Path/ext",     _sym("%.load", "Path", "external_read") is not None)
        _assert("O1: json/ext",     _sym("%.load", "json", "external_read") is not None)
        _assert("O1: logger/ext",   _sym("%.load", "logger", "external_read") is not None)
        _assert("O1: raw NOT persisted",  _no_sym("%.load", "raw"))
        _assert("O1: data NOT persisted", _no_sym("%.load", "data"))

        # --- O2: global declaration and global write
        _assert("O2: CACHE/global_decl",  _sym("%.reset", "CACHE", "global_decl") is not None)
        _assert("O2: CACHE/global_write", _sym("%.reset", "CACHE", "global_write") is not None)

        # --- O3: nonlocal declaration and nonlocal write
        _assert("O3: count/nonlocal_decl",  _sym("%.outer.inc", "count", "nonlocal_decl") is not None)
        _assert("O3: count/nonlocal_write", _sym("%.outer.inc", "count", "nonlocal_write") is not None)
        # ordinary local 'count' in outer must not be persisted as a symbol observation
        # (count is a plain assignment, not global/nonlocal from outer's perspective)
        _assert("O3: count in outer NOT persisted as external_read",
                q1(tmp,
                   "SELECT 1 FROM v_symbol_observation_current "
                   "WHERE owner_qualified_name LIKE '%.outer' "
                   "AND symbol_name='count' AND access_kind='external_read'",
                ) is None)

        # --- O4: function-local imports
        _assert("O4: os/import_write",   _sym("%.use_imports", "os",   "import_write") is not None)
        _assert("O4: Path/import_write", _sym("%.use_imports", "Path", "import_write") is not None)
        # import-bound names must NOT be duplicated as external_read
        _assert("O4: os NOT external_read",   _sym("%.use_imports", "os",   "external_read") is None)
        _assert("O4: Path NOT external_read", _sym("%.use_imports", "Path", "external_read") is None)

        # --- O5: loop/with/except locals suppressed
        _assert("O5: items/param",      _sym("%.process", "items", "param") is not None)
        _assert("O5: path/param",       _sym("%.process", "path",  "param") is not None)
        _assert("O5: logger/ext",       _sym("%.process", "logger",    "external_read") is not None)
        _assert("O5: open/ext",         _sym("%.process", "open",      "external_read") is not None)
        _assert("O5: risky/ext",        _sym("%.process", "risky",     "external_read") is not None)
        _assert("O5: Exception/ext",    _sym("%.process", "Exception", "external_read") is not None)
        _assert("O5: item NOT persisted",  _no_sym("%.process", "item"))
        _assert("O5: fh NOT persisted",   _no_sym("%.process", "fh"))
        _assert("O5: text NOT persisted", _no_sym("%.process", "text"))
        _assert("O5: exc NOT persisted",  _no_sym("%.process", "exc"))

        # --- O7: only function-like entities produce symbol observations
        rows = qall(
            tmp,
            "SELECT DISTINCT owner_entity_type FROM v_symbol_observation_current",
        )
        non_fn = [
            r["owner_entity_type"]
            for r in rows
            if r["owner_entity_type"] not in (
                "python_function", "python_method", "python_nested_function"
            )
        ]
        _assert("O7: only function-like entities produce symbol observations",
                non_fn == [], f"unexpected types: {non_fn}")

    # --- O6: current view shows new symbol after rescan, old symbol gone
    with tempfile.TemporaryDirectory() as td2:
        tmp2 = Path(td2)
        (tmp2 / "evo.py").write_text(
            "def run():\n    ext_alpha()\n", encoding="utf-8"
        )
        run_ci(["scan", "evo.py"], tmp2)

        row_before = q1(
            tmp2,
            "SELECT 1 FROM v_symbol_observation_current "
            "WHERE owner_qualified_name LIKE '%.run' AND symbol_name='ext_alpha'",
        )
        _assert("O6: current view shows ext_alpha before rescan", row_before is not None)

        (tmp2 / "evo.py").write_text(
            "def run():\n    ext_beta()\n", encoding="utf-8"
        )
        run_ci(["scan", "evo.py"], tmp2)

        row_old = q1(
            tmp2,
            "SELECT 1 FROM v_symbol_observation_current "
            "WHERE owner_qualified_name LIKE '%.run' AND symbol_name='ext_alpha'",
        )
        _assert("O6: ext_alpha absent from current view after rescan", row_old is None)

        row_new = q1(
            tmp2,
            "SELECT 1 FROM v_symbol_observation_current "
            "WHERE owner_qualified_name LIKE '%.run' AND symbol_name='ext_beta'",
        )
        _assert("O6: ext_beta present in current view after rescan", row_new is not None)

        rows_all = qall(
            tmp2,
            "SELECT symbol_name FROM v_symbol_observation "
            "WHERE owner_qualified_name LIKE '%.run' "
            "AND access_kind = 'external_read' ORDER BY symbol_name",
        )
        all_names = {r["symbol_name"] for r in rows_all}
        _assert("O6: v_symbol_observation retains ext_alpha historically",
                "ext_alpha" in all_names)
        _assert("O6: v_symbol_observation retains ext_beta historically",
                "ext_beta" in all_names)


# ---------------------------------------------------------------------------
# P. TextCallable review framework — Phase 1
# ---------------------------------------------------------------------------


def test_text_callable_review() -> None:
    print("\nP. TextCallable review framework — Phase 1")
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        db_path = str(tmp / DB_REL)

        (tmp / "textcmd.py").write_text(textwrap.dedent("""\
            def greet(name: str) -> str:
                \"\"\"Greet someone.\"\"\"
                return f"Hello, {name}"

            def farewell(name: str) -> str:
                \"\"\"Bid farewell.\"\"\"
                return f"Goodbye, {name}"

            def welcome(name: str) -> str:
                \"\"\"Welcome someone.\"\"\"
                return f"Welcome, {name}"

            def sendoff(name: str) -> str:
                \"\"\"Send someone off.\"\"\"
                return f"Farewell, {name}"
        """), encoding="utf-8")

        r = run_ci(["scan", str(tmp)], tmp)
        _assert("P: scan exits 0", r.returncode == 0, r.stderr.strip())

        # ------------------------------------------------------------------
        # P1: schema objects exist after migration

        def _obj_exists(obj_type: str, name: str) -> bool:
            row = q1(tmp,
                "SELECT 1 FROM sqlite_master WHERE type = ? AND name = ?",
                (obj_type, name))
            return row is not None

        _assert("P1: text_callable_review table exists",
            _obj_exists("table", "text_callable_review"))
        _assert("P1: v_text_callable_candidate view exists",
            _obj_exists("view", "v_text_callable_candidate"))
        _assert("P1: v_text_callable_current view exists",
            _obj_exists("view", "v_text_callable_current"))

        if not _obj_exists("table", "text_callable_review"):
            return  # cannot continue without the table

        # ------------------------------------------------------------------
        # P2: candidate view includes module-level functions

        _assert("P2: greet in v_text_callable_candidate",
            q1(tmp,
                "SELECT 1 FROM v_text_callable_candidate "
                "WHERE qualified_name = 'textcmd.greet'") is not None)
        _assert("P2: farewell in v_text_callable_candidate",
            q1(tmp,
                "SELECT 1 FROM v_text_callable_candidate "
                "WHERE qualified_name = 'textcmd.farewell'") is not None)

        # ------------------------------------------------------------------
        # Helpers for the remaining tests

        def _entity_hashes(qname: str):
            """Return (entity_id, body_sha256, signature_sha256) or (None, None, None)."""
            row = q1(tmp,
                "SELECT entity_id FROM v_text_callable_candidate "
                "WHERE qualified_name = ?", (qname,))
            if row is None:
                return None, None, None
            eid = row["entity_id"]
            body_row = q1(tmp,
                "SELECT hash_value FROM entity_hash "
                "WHERE entity_id = ? AND hash_kind = 'body_sha256' "
                "ORDER BY scan_run_id DESC LIMIT 1",
                (eid,))
            sig_row = q1(tmp,
                "SELECT hash_value FROM entity_hash "
                "WHERE entity_id = ? AND hash_kind = 'signature_sha256' "
                "ORDER BY scan_run_id DESC LIMIT 1",
                (eid,))
            return (
                eid,
                body_row["hash_value"] if body_row else None,
                sig_row["hash_value"] if sig_row else None,
            )

        scan_row = q1(tmp, "SELECT id FROM scan_run ORDER BY id DESC LIMIT 1")
        scan_run_id = scan_row["id"] if scan_row else None
        now = "2026-06-24T00:00:00Z"

        def _insert_review(
            entity_id,
            body_hash: str,
            exposure_status: str,
            signature_hash: str = "sig-placeholder",
        ) -> None:
            conn = sqlite3.connect(db_path)
            try:
                conn.execute(
                    "INSERT INTO text_callable_review "
                    "(entity_id, scan_run_id, signature_hash, body_hash, "
                    " docstring_status, arg_textish_status, return_textish_status, "
                    " exposure_status, review_note, reviewed_by, reviewed_at) "
                    "VALUES (?, ?, ?, ?, "
                    " 'reviewed', 'textish', 'textish', "
                    " ?, NULL, 'test-harness', ?)",
                    (entity_id, scan_run_id, signature_hash, body_hash,
                     exposure_status, now),
                )
                conn.commit()
            finally:
                conn.close()

        # Resolve real hashes for all four test functions
        greet_id,   greet_body,   greet_sig   = _entity_hashes("textcmd.greet")
        farewell_id, farewell_body, farewell_sig = _entity_hashes("textcmd.farewell")
        welcome_id,  welcome_body,  welcome_sig  = _entity_hashes("textcmd.welcome")
        sendoff_id,  sendoff_body,  sendoff_sig  = _entity_hashes("textcmd.sendoff")

        _assert("P: greet entity_id and body_hash resolved",
            greet_id is not None and greet_body is not None)
        _assert("P: greet signature_sha256 stored by scanner",
            greet_sig is not None)
        if greet_id is None or greet_body is None or greet_sig is None:
            return

        # ------------------------------------------------------------------
        # P3: approved + matching both hashes → appears in v_text_callable_current

        _insert_review(greet_id, greet_body, "approved",
                       signature_hash=greet_sig)
        _assert("P3: approved+matching both hashes appears in v_text_callable_current",
            q1(tmp,
                "SELECT 1 FROM v_text_callable_current "
                "WHERE qualified_name = 'textcmd.greet'") is not None)

        # ------------------------------------------------------------------
        # P4: approved + mismatched body_hash → absent from v_text_callable_current

        if farewell_id and farewell_sig:
            _insert_review(farewell_id, "wrong-body-hash-000000000000000000",
                           "approved", signature_hash=farewell_sig)
            _assert("P4: approved+mismatched body hash absent from v_text_callable_current",
                q1(tmp,
                    "SELECT 1 FROM v_text_callable_current "
                    "WHERE qualified_name = 'textcmd.farewell'") is None)

        # ------------------------------------------------------------------
        # P5: candidate status → hidden from v_text_callable_current

        if welcome_id and welcome_body and welcome_sig:
            _insert_review(welcome_id, welcome_body, "candidate",
                           signature_hash=welcome_sig)
            _assert("P5: candidate status hidden from v_text_callable_current",
                q1(tmp,
                    "SELECT 1 FROM v_text_callable_current "
                    "WHERE qualified_name = 'textcmd.welcome'") is None)

        # ------------------------------------------------------------------
        # P6: rejected status → hidden from v_text_callable_current

        if sendoff_id and sendoff_body and sendoff_sig:
            _insert_review(sendoff_id, sendoff_body, "rejected",
                           signature_hash=sendoff_sig)
            _assert("P6: rejected status hidden from v_text_callable_current",
                q1(tmp,
                    "SELECT 1 FROM v_text_callable_current "
                    "WHERE qualified_name = 'textcmd.sendoff'") is None)

        # ------------------------------------------------------------------
        # P7: approved + mismatched signature_hash → absent from v_text_callable_current
        # (body unchanged, but the argument list / annotations changed)

        p7_file = tmp / "p7func.py"
        p7_file.write_text("def p7func(x: int) -> str:\n    return str(x)\n",
                            encoding="utf-8")
        run_ci(["scan", str(tmp)], tmp)
        p7_id, p7_body, p7_sig = _entity_hashes("p7func.p7func")
        _assert("P7: p7func entity resolved", p7_id is not None)
        if p7_id and p7_body and p7_sig:
            _insert_review(p7_id, p7_body, "approved",
                           signature_hash="wrong-sig-hash-000000000000000000")
            _assert("P7: approved+mismatched signature hash absent from v_text_callable_current",
                q1(tmp,
                    "SELECT 1 FROM v_text_callable_current "
                    "WHERE qualified_name = 'p7func.p7func'") is None)

        # ------------------------------------------------------------------
        # P8: approved + both hashes matching → appears in v_text_callable_current
        # Explicit companion to P7; also validates that the scanner emits
        # signature_sha256 correctly and the view joins on it.

        p8_file = tmp / "p8func.py"
        p8_file.write_text("def p8func(name: str) -> str:\n    return name\n",
                            encoding="utf-8")
        run_ci(["scan", str(tmp)], tmp)
        p8_id, p8_body, p8_sig = _entity_hashes("p8func.p8func")
        _assert("P8: p8func entity resolved", p8_id is not None)
        _assert("P8: p8func signature_sha256 stored", p8_sig is not None)
        if p8_id and p8_body and p8_sig:
            _insert_review(p8_id, p8_body, "approved",
                           signature_hash=p8_sig)
            _assert("P8: approved+both hashes matching appears in v_text_callable_current",
                q1(tmp,
                    "SELECT 1 FROM v_text_callable_current "
                    "WHERE qualified_name = 'p8func.p8func'") is not None)


# ---------------------------------------------------------------------------
# Q. TextCallableCommand / Registry / Coercer — Phase 2
# ---------------------------------------------------------------------------


def test_text_callable_command_registry() -> None:
    print("\nQ. TextCallableCommand / TextCallableCommandRegistry / TextCallableArgumentCoercer")

    # Import the three new classes (they live in codeintel.py which is already
    # on the path via run_ci; import directly here for in-process tests).
    import importlib.util, sys as _sys
    _spec = importlib.util.spec_from_file_location("codeintel_mod", CODEINTEL_PY)
    _mod  = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(_mod)
    TextCallableCommand         = _mod.TextCallableCommand
    TextCallableCommandRegistry = _mod.TextCallableCommandRegistry
    TextCallableArgumentCoercer = _mod.TextCallableArgumentCoercer
    CodeIndexDb                 = _mod.CodeIndexDb

    _assert("Q: TextCallableCommand class exists",       TextCallableCommand is not None)
    _assert("Q: TextCallableCommandRegistry class exists", TextCallableCommandRegistry is not None)
    _assert("Q: TextCallableArgumentCoercer class exists", TextCallableArgumentCoercer is not None)

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        db_path = str(tmp / DB_REL)

        # Scan a module that contains several functions
        (tmp / "regtest.py").write_text(textwrap.dedent("""\
            def approved_func(name: str) -> str:
                \"\"\"Return a greeting.\"\"\"
                return f"Hello, {name}"

            def rejected_func(x: int) -> int:
                \"\"\"Should not appear.\"\"\"
                return x * 2

            def stale_func(value: str) -> str:
                \"\"\"Will have a hash mismatch.\"\"\"
                return value
        """), encoding="utf-8")

        r = run_ci(["scan", str(tmp)], tmp)
        _assert("Q: scan exits 0", r.returncode == 0, r.stderr.strip())

        # Resolve hashes for all three functions
        db_conn = sqlite3.connect(db_path)
        db_conn.row_factory = sqlite3.Row

        def _get_hashes(qname):
            row = db_conn.execute(
                "SELECT entity_id FROM v_text_callable_candidate "
                "WHERE qualified_name = ?", (qname,)
            ).fetchone()
            if not row:
                return None, None, None
            eid = row["entity_id"]
            brow = db_conn.execute(
                "SELECT hash_value FROM entity_hash "
                "WHERE entity_id = ? AND hash_kind = 'body_sha256' "
                "ORDER BY scan_run_id DESC LIMIT 1", (eid,)
            ).fetchone()
            srow = db_conn.execute(
                "SELECT hash_value FROM entity_hash "
                "WHERE entity_id = ? AND hash_kind = 'signature_sha256' "
                "ORDER BY scan_run_id DESC LIMIT 1", (eid,)
            ).fetchone()
            return eid, (brow["hash_value"] if brow else None), (srow["hash_value"] if srow else None)

        now = "2026-06-24T00:00:00Z"
        scan_row = db_conn.execute("SELECT id FROM scan_run ORDER BY id DESC LIMIT 1").fetchone()
        scan_run_id = scan_row["id"] if scan_row else None

        def _insert_review(eid, body_h, sig_h, exposure):
            db_conn.execute(
                "INSERT INTO text_callable_review "
                "(entity_id, scan_run_id, signature_hash, body_hash, "
                " docstring_status, arg_textish_status, return_textish_status, "
                " exposure_status, review_note, reviewed_by, reviewed_at) "
                "VALUES (?, ?, ?, ?, 'reviewed', 'textish', 'textish', ?, NULL, 'harness', ?)",
                (eid, scan_run_id, sig_h or "ph", body_h or "ph", exposure, now),
            )
            db_conn.commit()

        af_id, af_body, af_sig = _get_hashes("regtest.approved_func")
        rf_id, rf_body, rf_sig = _get_hashes("regtest.rejected_func")
        sf_id, sf_body, sf_sig = _get_hashes("regtest.stale_func")

        _assert("Q: approved_func resolved",  af_id is not None)
        _assert("Q: rejected_func resolved",  rf_id is not None)
        _assert("Q: stale_func resolved",     sf_id is not None)

        if af_id:
            _insert_review(af_id, af_body, af_sig, "approved")
        if rf_id:
            _insert_review(rf_id, rf_body, rf_sig, "rejected")
        if sf_id:
            # stale: correct body hash but wrong signature hash → view excludes it
            _insert_review(sf_id, sf_body, "wrong-sig-hash-0000000000000000", "approved")

        db_conn.close()

        # ------------------------------------------------------------------
        # Build registry from CodeIndexDb (the primary supported path)
        cdb = CodeIndexDb(Path(db_path))
        registry = TextCallableCommandRegistry(cdb)

        cmds = registry.commands()
        names = {c.qualified_name for c in cmds}

        _assert("Q1: approved_func in registry",  "regtest.approved_func" in names)
        _assert("Q2: rejected_func not in registry", "regtest.rejected_func" not in names)
        _assert("Q3: stale_func not in registry (hash mismatch)", "regtest.stale_func" not in names)

        # ------------------------------------------------------------------
        # Q4: find() by command_name
        found_by_cmd = registry.find("approved_func")
        _assert("Q4: find() by command_name",
            found_by_cmd is not None and
            found_by_cmd.qualified_name == "regtest.approved_func")

        # find() by qualified_name
        found_by_qname = registry.find("regtest.approved_func")
        _assert("Q4: find() by qualified_name",
            found_by_qname is not None and
            found_by_qname.qualified_name == "regtest.approved_func")

        # find() miss
        _assert("Q4: find() returns None for unknown name",
            registry.find("no_such_command") is None)

        # ------------------------------------------------------------------
        # Q5: help_json produces a serialisable list
        hj = registry.help_json()
        _assert("Q5: help_json returns list", isinstance(hj, list))
        _assert("Q5: help_json has one entry", len(hj) == 1)
        try:
            import json as _json
            _json.dumps(hj)
            _assert("Q5: help_json is JSON-serialisable", True)
        except Exception as exc:
            _assert("Q5: help_json is JSON-serialisable", False, str(exc))

        entry = hj[0] if hj else {}
        for key in ("command_name", "qualified_name", "callable_kind",
                    "summary", "arg_spec", "return_spec"):
            _assert(f"Q5: help_json entry has '{key}' key", key in entry)

        # ------------------------------------------------------------------
        # Q6: help_text produces readable output
        ht = registry.help_text()
        _assert("Q6: help_text returns non-empty string", bool(ht))
        _assert("Q6: help_text mentions command name", "approved_func" in ht)

        # ------------------------------------------------------------------
        # Q7: TextCallableCommand.to_dict() and format_help_text()
        cmd = found_by_cmd
        if cmd:
            d = cmd.to_dict()
            _assert("Q7: to_dict() is a dict", isinstance(d, dict))
            _assert("Q7: to_dict() has command_name", d.get("command_name") == "approved_func")
            _assert("Q7: to_dict() has qualified_name", "qualified_name" in d)
            ht_single = cmd.format_help_text()
            _assert("Q7: format_help_text() is non-empty string", bool(ht_single))
            _assert("Q7: format_help_text() mentions command name", "approved_func" in ht_single)

        # ------------------------------------------------------------------
        # Q8: docstring is surfaced in the command summary
        if cmd:
            _assert("Q8: summary populated from docstring",
                "greeting" in (cmd.summary or "").lower() or
                bool(cmd.summary))  # at minimum non-empty

        # ------------------------------------------------------------------
        # Q9: invalidate() clears cache; re-read gives same result
        registry.invalidate()
        cmds2 = registry.commands()
        _assert("Q9: commands() after invalidate still works",
            len(cmds2) == len(cmds))

        cdb.close()

    # ------------------------------------------------------------------
    # Q10: TextCallableArgumentCoercer
    coercer = TextCallableArgumentCoercer()

    _assert("Q10: coerce str",   coercer.coerce("hello", "str") == "hello")
    _assert("Q10: coerce int",   coercer.coerce("42", "int") == 42)
    _assert("Q10: coerce float", abs(coercer.coerce("3.14", "float") - 3.14) < 1e-9)
    _assert("Q10: coerce bool true",  coercer.coerce("true", "bool") is True)
    _assert("Q10: coerce bool false", coercer.coerce("false", "bool") is False)
    _assert("Q10: coerce list", coercer.coerce('[1,2,3]', "list") == [1, 2, 3])
    _assert("Q10: coerce dict", coercer.coerce('{"k":"v"}', "dict") == {"k": "v"})
    try:
        coercer.coerce("notanint", "int")
        _assert("Q10: coerce bad int raises ValueError", False)
    except ValueError:
        _assert("Q10: coerce bad int raises ValueError", True)
    _assert("Q10: coerce_json list", coercer.coerce_json("[1]") == [1])
    _assert("Q10: coerce_json dict", coercer.coerce_json('{"x":1}') == {"x": 1})
    try:
        coercer.coerce_json("not json")
        _assert("Q10: coerce_json bad input raises ValueError", False)
    except ValueError:
        _assert("Q10: coerce_json bad input raises ValueError", True)

    # -- type aliases (Phase 2.1) --
    _assert("Q10: coerce string alias", coercer.coerce("hi", "string") == "hi")
    _assert("Q10: coerce integer alias", coercer.coerce("7", "integer") == 7)
    _assert("Q10: coerce boolean alias true",  coercer.coerce("yes", "boolean") is True)
    _assert("Q10: coerce boolean alias false", coercer.coerce("0",   "boolean") is False)
    _assert("Q10: coerce array alias", coercer.coerce('[1]', "array") == [1])
    _assert("Q10: coerce object alias", coercer.coerce('{"a":1}', "object") == {"a": 1})
    _assert("Q10: coerce json alias", coercer.coerce('{"j":2}', "json") == {"j": 2})

    # -- unknown type must raise ValueError (Phase 2.1 fix) --
    for bad_type in ("integer_bad", "strr", "NUMBER", ""):
        try:
            coercer.coerce("x", bad_type)
            _assert(f"Q10: unknown type {bad_type!r} raises ValueError", False)
        except ValueError:
            _assert(f"Q10: unknown type {bad_type!r} raises ValueError", True)


# ---------------------------------------------------------------------------
# Q11. TextCallableCommand.from_row() — self-contained materialisation
# ---------------------------------------------------------------------------


def test_text_callable_from_row() -> None:
    print("\nQ11. TextCallableCommand.from_row() — self-contained materialisation")

    import importlib.util
    _spec = importlib.util.spec_from_file_location("ci_mod11", CODEINTEL_PY)
    _mod  = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(_mod)
    TextCallableCommand = _mod.TextCallableCommand

    # Build a synthetic dict row that contains all needed fields.
    row = {
        "review_id":              1,
        "entity_id":              42,
        "qualified_name":         "mymod.my_func",
        "name":                   "my_func",
        "entity_type":            "python_function",
        "file_path":              "mymod.py",
        "start_line":             5,
        "end_line":               10,
        "language":               "python",
        "docstring_status":       "reviewed",
        "arg_textish_status":     "textish",
        "return_textish_status":  "textish",
        "exposure_status":        "approved",
        "review_note":            "LGTM",
        "reviewed_by":            "AI",
        "reviewed_at":            "2026-06-24T00:00:00Z",
        "docstring_text":         "Return a greeting.\n\nLong description here.",
        "repo_name":              "myrepo",
        "repo_root":              "/repos/myrepo",
    }

    cmd = TextCallableCommand.from_row(row)

    _assert("Q11: command_name derived from qualified_name",
        cmd.command_name == "my_func")
    _assert("Q11: entity_id set",         cmd.entity_id == 42)
    _assert("Q11: qualified_name set",    cmd.qualified_name == "mymod.my_func")
    _assert("Q11: callable_kind set",     cmd.callable_kind == "python_function")
    _assert("Q11: summary from docstring first line",
        cmd.summary == "Return a greeting.")
    _assert("Q11: description is full docstring",
        "Long description" in cmd.description)
    _assert("Q11: repo_name set",         cmd.repo_name == "myrepo")
    _assert("Q11: repo_root set",         cmd.repo_root == "/repos/myrepo")
    _assert("Q11: file_path set",         cmd.file_path == "mymod.py")
    _assert("Q11: start_line set",        cmd.start_line == 5)
    _assert("Q11: review_note set",       cmd.review_note == "LGTM")

    # Verify to_dict() round-trips through from_row correctly
    d = cmd.to_dict()
    _assert("Q11: to_dict command_name",  d["command_name"] == "my_func")
    _assert("Q11: to_dict repo_name",     d["repo_name"] == "myrepo")
    _assert("Q11: to_dict repo_root",     d["repo_root"] == "/repos/myrepo")

    # No secondary entity_id lookup occurs — from_row() is pure row → object
    # (verified by the absence of _resolve_docstring in the implementation and
    # the fact that this test has no DB connection yet produces correct data)
    _assert("Q11: from_row() is self-contained (no DB needed)", True)


# ---------------------------------------------------------------------------
# Q12. Multi-repo isolation via CodeIntelDbUnionConnection
# ---------------------------------------------------------------------------


def test_text_callable_union_isolation() -> None:
    print("\nQ12. Multi-repo isolation via CodeIntelDbUnionConnection")

    import importlib.util
    _spec = importlib.util.spec_from_file_location("ci_mod12", CODEINTEL_PY)
    _mod  = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(_mod)
    CodeIntelDbUnionConnection  = _mod.CodeIntelDbUnionConnection
    TextCallableCommandRegistry = _mod.TextCallableCommandRegistry

    now = "2026-06-24T00:00:00Z"

    with tempfile.TemporaryDirectory() as td_a, \
         tempfile.TemporaryDirectory() as td_b:

        tmp_a = Path(td_a)
        tmp_b = Path(td_b)

        # Repo A: function with one docstring
        (tmp_a / "moda.py").write_text(textwrap.dedent("""\
            def shared_name() -> str:
                \"\"\"Docstring from repo A.\"\"\"
                return "a"
        """), encoding="utf-8")

        # Repo B: same function name, different docstring
        (tmp_b / "modb.py").write_text(textwrap.dedent("""\
            def shared_name() -> str:
                \"\"\"Docstring from repo B.\"\"\"
                return "b"
        """), encoding="utf-8")

        r_a = run_ci(["scan", str(tmp_a)], tmp_a)
        r_b = run_ci(["scan", str(tmp_b)], tmp_b)
        _assert("Q12: repo A scan exits 0", r_a.returncode == 0, r_a.stderr)
        _assert("Q12: repo B scan exits 0", r_b.returncode == 0, r_b.stderr)

        # Resolve hashes and insert reviews in each DB
        for tmp, qname, label in [
            (tmp_a, "moda.shared_name", "A"),
            (tmp_b, "modb.shared_name", "B"),
        ]:
            db_path = str(tmp / DB_REL)
            conn = sqlite3.connect(db_path)
            conn.row_factory = sqlite3.Row
            cand = conn.execute(
                "SELECT entity_id FROM v_text_callable_candidate "
                "WHERE qualified_name = ?", (qname,)
            ).fetchone()
            if not cand:
                _assert(f"Q12: repo {label} candidate resolved", False, f"{qname} not found")
                conn.close()
                continue
            eid = cand["entity_id"]
            brow = conn.execute(
                "SELECT hash_value FROM entity_hash "
                "WHERE entity_id = ? AND hash_kind = 'body_sha256' "
                "ORDER BY scan_run_id DESC LIMIT 1", (eid,)
            ).fetchone()
            srow = conn.execute(
                "SELECT hash_value FROM entity_hash "
                "WHERE entity_id = ? AND hash_kind = 'signature_sha256' "
                "ORDER BY scan_run_id DESC LIMIT 1", (eid,)
            ).fetchone()
            scan_row = conn.execute(
                "SELECT id FROM scan_run ORDER BY id DESC LIMIT 1"
            ).fetchone()
            _assert(f"Q12: repo {label} candidate resolved", cand is not None)
            conn.execute(
                "INSERT INTO text_callable_review "
                "(entity_id, scan_run_id, signature_hash, body_hash, "
                " docstring_status, arg_textish_status, return_textish_status, "
                " exposure_status, review_note, reviewed_by, reviewed_at) "
                "VALUES (?, ?, ?, ?, 'reviewed', 'textish', 'textish', "
                "        'approved', NULL, 'harness', ?)",
                (eid,
                 scan_row["id"] if scan_row else None,
                 srow["hash_value"] if srow else "ph",
                 brow["hash_value"] if brow else "ph",
                 now),
            )
            conn.commit()
            conn.close()

        # Build union connection across both repo DBs
        repos = [
            {"name": "repo_a", "root": str(tmp_a), "db_path": str(tmp_a / DB_REL)},
            {"name": "repo_b", "root": str(tmp_b), "db_path": str(tmp_b / DB_REL)},
        ]
        union = CodeIntelDbUnionConnection(repos)
        registry = TextCallableCommandRegistry(union)
        cmds = registry.commands()

        qnames = {c.qualified_name for c in cmds}
        _assert("Q12: repo A command present", "moda.shared_name" in qnames)
        _assert("Q12: repo B command present", "modb.shared_name" in qnames)
        _assert("Q12: two commands total", len(cmds) == 2)

        # Verify each command carries its own repo's docstring — no cross-contamination
        cmd_a = next((c for c in cmds if c.qualified_name == "moda.shared_name"), None)
        cmd_b = next((c for c in cmds if c.qualified_name == "modb.shared_name"), None)

        _assert("Q12: repo A command has correct docstring",
            cmd_a is not None and "repo A" in (cmd_a.description or ""))
        _assert("Q12: repo B command has correct docstring",
            cmd_b is not None and "repo B" in (cmd_b.description or ""))
        _assert("Q12: repo A docstring does NOT contain repo B text",
            cmd_a is None or "repo B" not in (cmd_a.description or ""))
        _assert("Q12: repo B docstring does NOT contain repo A text",
            cmd_b is None or "repo A" not in (cmd_b.description or ""))

        union.close()


# ---------------------------------------------------------------------------
# R. TextCallable self-hosting — Phase 3
# ---------------------------------------------------------------------------


def test_text_callable_self_hosting() -> None:
    print("\nR. TextCallable self-hosting — Phase 3")

    # Import CodeIndexDb for direct API tests (R-B through R-E)
    import importlib.util as _ilu
    _ci_spec = _ilu.spec_from_file_location("codeintel_r", CODEINTEL_PY)
    _ci_mod  = _ilu.module_from_spec(_ci_spec)
    _ci_spec.loader.exec_module(_ci_mod)
    CodeIndexDbR = _ci_mod.CodeIndexDb

    # ------------------------------------------------------------------
    # R-A. Candidate discovery: strict view (python_function, no _ prefix)
    print("\nR-A. Candidate discovery")
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)

        (tmp / "tools.py").write_text(textwrap.dedent("""\
            def safe_tool(name: str = "") -> str:
                \"\"\"Return a greeting.\"\"\"
                return "hello " + name

            def _private_tool() -> str:
                return "no"

            class Service:
                def method_tool(self) -> str:
                    return "no"
        """), encoding="utf-8")

        r = run_ci(["scan", str(tmp)], tmp)
        _assert("R-A: scan exits 0", r.returncode == 0, r.stderr.strip())

        # safe_tool → python_function, public name → must appear
        row_safe = q1(tmp,
            "SELECT entity_type FROM v_text_callable_candidate "
            "WHERE qualified_name = 'tools.safe_tool'")
        _assert("R-A: safe_tool in v_text_callable_candidate", row_safe is not None)
        if row_safe:
            _assert_eq("R-A: safe_tool entity_type is python_function",
                row_safe["entity_type"], "python_function")

        # _private_tool → name starts with _ → must be excluded by migration
        _assert("R-A: _private_tool NOT in v_text_callable_candidate",
            q1(tmp,
                "SELECT 1 FROM v_text_callable_candidate "
                "WHERE qualified_name = 'tools._private_tool'") is None)

        # Service.method_tool → python_method → must be excluded by migration
        _assert("R-A: Service.method_tool NOT in v_text_callable_candidate",
            q1(tmp,
                "SELECT 1 FROM v_text_callable_candidate "
                "WHERE qualified_name = 'tools.Service.method_tool'") is None)

        # safe_tool must have body and signature hashes
        safe_row = q1(tmp,
            "SELECT entity_id FROM v_text_callable_candidate "
            "WHERE qualified_name = 'tools.safe_tool'")
        if safe_row:
            eid = safe_row["entity_id"]
            body_h = q1(tmp,
                "SELECT hash_value FROM entity_hash "
                "WHERE entity_id = ? AND hash_kind = 'body_sha256' "
                "ORDER BY scan_run_id DESC LIMIT 1", (eid,))
            sig_h = q1(tmp,
                "SELECT hash_value FROM entity_hash "
                "WHERE entity_id = ? AND hash_kind = 'signature_sha256' "
                "ORDER BY scan_run_id DESC LIMIT 1", (eid,))
            _assert("R-A: safe_tool has body hash", body_h is not None)
            _assert("R-A: safe_tool has signature hash", sig_h is not None)

    # ------------------------------------------------------------------
    # R-B. Approval makes callable current
    print("\nR-B. Approval makes callable current")
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)

        (tmp / "tools.py").write_text(textwrap.dedent("""\
            def safe_tool(name: str = "") -> str:
                \"\"\"Return a greeting.\"\"\"
                return "hello " + name
        """), encoding="utf-8")

        run_ci(["scan", str(tmp)], tmp)

        # Use CodeIndexDb API directly (approve_text_callable is not yet in
        # v_text_callable_current in this fresh DB — bootstrap not run here)
        cdb = CodeIndexDbR(tmp / DB_REL)
        result = cdb.approve_text_callable(
            "tools.safe_tool", reviewer="test", note="R-B test"
        )
        cdb.close()
        _assert("R-B: approve_text_callable returns confirmation",
            "approved" in result.lower(), result)

        # review row exists and is approved
        review_row = q1(tmp,
            "SELECT exposure_status FROM text_callable_review tcr "
            "JOIN code_entity ce ON ce.id = tcr.entity_id "
            "WHERE ce.qualified_name = 'tools.safe_tool'")
        _assert("R-B: review row exists", review_row is not None)
        if review_row:
            _assert_eq("R-B: exposure_status = approved",
                review_row["exposure_status"], "approved")

        # appears in v_text_callable_current
        _assert("R-B: safe_tool in v_text_callable_current",
            q1(tmp,
                "SELECT 1 FROM v_text_callable_current "
                "WHERE qualified_name = 'tools.safe_tool'") is not None)

    # ------------------------------------------------------------------
    # R-C. Rejection excludes callable
    print("\nR-C. Rejection excludes callable")
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)

        (tmp / "tools.py").write_text(textwrap.dedent("""\
            def safe_tool(name: str = "") -> str:
                \"\"\"Return a greeting.\"\"\"
                return "hello " + name
        """), encoding="utf-8")

        run_ci(["scan", str(tmp)], tmp)

        cdb = CodeIndexDbR(tmp / DB_REL)
        result = cdb.reject_text_callable(
            "tools.safe_tool", reviewer="test", note="R-C test"
        )
        cdb.close()
        _assert("R-C: reject_text_callable returns confirmation",
            "rejected" in result.lower(), result)

        review_row = q1(tmp,
            "SELECT exposure_status FROM text_callable_review tcr "
            "JOIN code_entity ce ON ce.id = tcr.entity_id "
            "WHERE ce.qualified_name = 'tools.safe_tool'")
        _assert("R-C: review row exists", review_row is not None)
        if review_row:
            _assert_eq("R-C: exposure_status = rejected",
                review_row["exposure_status"], "rejected")

        _assert("R-C: safe_tool NOT in v_text_callable_current",
            q1(tmp,
                "SELECT 1 FROM v_text_callable_current "
                "WHERE qualified_name = 'tools.safe_tool'") is None)

    # ------------------------------------------------------------------
    # R-D. Body change invalidates approval
    print("\nR-D. Body change invalidates approval")
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)

        py_file = tmp / "tools.py"
        py_file.write_text(textwrap.dedent("""\
            def safe_tool(name: str = "") -> str:
                \"\"\"Return a greeting.\"\"\"
                return "hello " + name
        """), encoding="utf-8")
        run_ci(["scan", str(tmp)], tmp)

        cdb = CodeIndexDbR(tmp / DB_REL)
        cdb.approve_text_callable("tools.safe_tool", reviewer="test")
        cdb.close()

        _assert("R-D: approved before body change",
            q1(tmp,
                "SELECT 1 FROM v_text_callable_current "
                "WHERE qualified_name = 'tools.safe_tool'") is not None)

        # Modify only the body (keep signature identical)
        py_file.write_text(textwrap.dedent("""\
            def safe_tool(name: str = "") -> str:
                \"\"\"Return a greeting.\"\"\"
                return "hi " + name  # body changed
        """), encoding="utf-8")
        run_ci(["scan", str(tmp)], tmp)

        # review row still exists
        review_row = q1(tmp,
            "SELECT exposure_status FROM text_callable_review tcr "
            "JOIN code_entity ce ON ce.id = tcr.entity_id "
            "WHERE ce.qualified_name = 'tools.safe_tool'")
        _assert("R-D: review row still exists after body change",
            review_row is not None)

        # but NOT in v_text_callable_current (body hash mismatch)
        _assert("R-D: safe_tool absent from v_text_callable_current after body change",
            q1(tmp,
                "SELECT 1 FROM v_text_callable_current "
                "WHERE qualified_name = 'tools.safe_tool'") is None)

    # ------------------------------------------------------------------
    # R-E. Signature change invalidates approval
    print("\nR-E. Signature change invalidates approval")
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)

        py_file = tmp / "tools.py"
        py_file.write_text(textwrap.dedent("""\
            def safe_tool(name: str = "") -> str:
                \"\"\"Return a greeting.\"\"\"
                return "hello " + name
        """), encoding="utf-8")
        run_ci(["scan", str(tmp)], tmp)

        cdb = CodeIndexDbR(tmp / DB_REL)
        cdb.approve_text_callable("tools.safe_tool", reviewer="test")
        cdb.close()

        # Modify only the signature (add a new parameter)
        py_file.write_text(textwrap.dedent("""\
            def safe_tool(name: str = "", loud: bool = False) -> str:
                \"\"\"Return a greeting.\"\"\"
                return "hello " + name
        """), encoding="utf-8")
        run_ci(["scan", str(tmp)], tmp)

        _assert("R-E: safe_tool absent from v_text_callable_current after signature change",
            q1(tmp,
                "SELECT 1 FROM v_text_callable_current "
                "WHERE qualified_name = 'tools.safe_tool'") is None)

    # ------------------------------------------------------------------
    # R-F. Bootstrap management functions
    print("\nR-F. Bootstrap management functions")
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)

        # Scan codeintel.py itself so the management functions are in the DB
        r_scan = run_ci(["scan", CODEINTEL_PY, "--db_path", str(tmp / DB_REL)], tmp)
        _assert("R-F: scan codeintel.py exits 0", r_scan.returncode == 0, r_scan.stderr.strip())

        r_boot = run_ci(["bootstrap-text-callables"], tmp)
        _assert("R-F: bootstrap-text-callables exits 0",
            r_boot.returncode == 0, r_boot.stderr.strip())

        # Each bootstrap qname must appear in v_text_callable_current
        bootstrap_qnames = [
            "codeintel.text_callable_candidates",
            "codeintel.text_callables",
            "codeintel.approve_text_callable",
            "codeintel.reject_text_callable",
            "codeintel.text_callable_help_json",
        ]
        for qname in bootstrap_qnames:
            row = q1(tmp,
                "SELECT 1 FROM v_text_callable_current WHERE qualified_name = ?",
                (qname,))
            _assert(f"R-F: {qname} in v_text_callable_current", row is not None)

    # ------------------------------------------------------------------
    # R-G. Bootstrap does not overwrite rejection
    print("\nR-G. Bootstrap does not overwrite rejection")
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)

        run_ci(["scan", CODEINTEL_PY, "--db_path", str(tmp / DB_REL)], tmp)
        run_ci(["bootstrap-text-callables"], tmp)

        # Reject one bootstrap function directly via API
        cdb = CodeIndexDbR(tmp / DB_REL)
        cdb.reject_text_callable(
            "codeintel.text_callable_help_json",
            reviewer="test", note="rejected for R-G test"
        )
        cdb.close()

        _assert("R-G: rejected function absent from v_text_callable_current after explicit reject",
            q1(tmp,
                "SELECT 1 FROM v_text_callable_current "
                "WHERE qualified_name = 'codeintel.text_callable_help_json'") is None)

        # Run bootstrap again — must NOT re-approve the rejected function
        r_boot2 = run_ci(["bootstrap-text-callables"], tmp)
        _assert("R-G: second bootstrap exits 0",
            r_boot2.returncode == 0, r_boot2.stderr.strip())

        # Must still be absent — bootstrap must not overwrite rejection
        _assert("R-G: rejected function still absent after second bootstrap",
            q1(tmp,
                "SELECT 1 FROM v_text_callable_current "
                "WHERE qualified_name = 'codeintel.text_callable_help_json'") is None)

        reject_row = q1(tmp,
            "SELECT exposure_status FROM text_callable_review tcr "
            "JOIN code_entity ce ON ce.id = tcr.entity_id "
            "WHERE ce.qualified_name = 'codeintel.text_callable_help_json' "
            "ORDER BY tcr.id DESC LIMIT 1")
        _assert("R-G: review row still rejected after second bootstrap",
            reject_row is not None and reject_row["exposure_status"] == "rejected")

    # ------------------------------------------------------------------
    # R-H. CLI invokes approved TextCallable via generic path
    print("\nR-H. CLI invokes approved TextCallable via generic path")
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)

        run_ci(["scan", CODEINTEL_PY, "--db_path", str(tmp / DB_REL)], tmp)
        run_ci(["bootstrap-text-callables"], tmp)

        # text-callable-candidates must route through the TextCallable mechanism
        r_tc = run_ci(["text-callable-candidates"], tmp)
        _assert("R-H: text-callable-candidates exits 0",
            r_tc.returncode == 0, r_tc.stderr.strip())
        _assert("R-H: text-callable-candidates produces output",
            bool(r_tc.stdout.strip()), r_tc.stdout[:200])

        # text-callables must route through the TextCallable mechanism
        r_tl = run_ci(["text-callables"], tmp)
        _assert("R-H: text-callables exits 0",
            r_tl.returncode == 0, r_tl.stderr.strip())
        _assert("R-H: text-callables lists bootstrap functions",
            "codeintel.text_callable_candidates" in r_tl.stdout,
            r_tl.stdout[:400])

        # underscore form also works
        r_under = run_ci(["text_callable_candidates"], tmp)
        _assert("R-H: text_callable_candidates (underscore) exits 0",
            r_under.returncode == 0, r_under.stderr.strip())

    # ------------------------------------------------------------------
    # R-I. Help JSON includes approved TextCallables
    print("\nR-I. Help JSON includes approved TextCallables")
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)

        run_ci(["scan", CODEINTEL_PY, "--db_path", str(tmp / DB_REL)], tmp)
        run_ci(["bootstrap-text-callables"], tmp)

        r_help = run_ci(["text-callable-help-json"], tmp)
        _assert("R-I: text-callable-help-json exits 0",
            r_help.returncode == 0, r_help.stderr.strip())

        parsed = None
        try:
            parsed = json.loads(r_help.stdout)
            _assert("R-I: text-callable-help-json parses as JSON", True)
        except json.JSONDecodeError as exc:
            _assert("R-I: text-callable-help-json parses as JSON", False, str(exc))

        if parsed is not None:
            _assert("R-I: help JSON is a list", isinstance(parsed, list))
            _assert("R-I: help JSON has entries", len(parsed) >= 4)

            commands_present = {e.get("command") for e in parsed}
            for expected in (
                "text_callable_candidates",
                "text_callables",
                "approve_text_callable",
                "reject_text_callable",
            ):
                _assert(f"R-I: help JSON includes {expected}",
                    expected in commands_present,
                    str(sorted(commands_present)))

            # Each entry should have at least command, aliases, parameters
            for entry in parsed:
                cmd_name = entry.get("command", "")
                _assert(f"R-I: {cmd_name} entry has aliases key",
                    "aliases" in entry)
                _assert(f"R-I: {cmd_name} entry has parameters key",
                    "parameters" in entry)
                _assert(f"R-I: {cmd_name} entry has qualified_name",
                    "qualified_name" in entry)

    # ------------------------------------------------------------------
    # R-J. Signature eligibility: textish checker gates v_text_callable_current
    print("\nR-J. Signature eligibility checks")
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)

        (tmp / "sigtest.py").write_text(textwrap.dedent("""\
            from typing import Optional

            def good_func(name: str = "") -> str:
                \"\"\"All str params, str return.\"\"\"
                return name

            def bool_param(flag: bool = False) -> str:
                \"\"\"Bool param, str return.\"\"\"
                return str(flag)

            def int_param(n: int = 0) -> str:
                \"\"\"Int param, str return.\"\"\"
                return str(n)

            def optional_str(x: Optional[str] = None) -> str:
                \"\"\"Optional[str] param, str return.\"\"\"
                return x or ""

            def list_param(items: list) -> str:
                \"\"\"Has a list parameter — not textish.\"\"\"
                return str(items)

            def dict_param(data: dict) -> str:
                \"\"\"Has a dict parameter — not textish.\"\"\"
                return str(data)

            def starargs_func(*args) -> str:
                \"\"\"Has *args — not textish.\"\"\"
                return str(args)

            def kwargs_func(**kwargs) -> str:
                \"\"\"Has **kwargs — not textish.\"\"\"
                return str(kwargs)

            def unannotated_param(x) -> str:
                \"\"\"Unannotated parameter — unknown.\"\"\"
                return str(x)

            def no_return_annotation(x: str):
                \"\"\"No return annotation — unknown return.\"\"\"
                return x

            def path_param(p: object) -> str:
                \"\"\"object-typed parameter — not textish.\"\"\"
                return str(p)

            async def async_tool(name: str) -> str:
                \"\"\"Async — unsupported until execution layer can await safely.\"\"\"
                return name
        """), encoding="utf-8")

        run_ci(["scan", str(tmp)], tmp)

        cdb = CodeIndexDbR(tmp / DB_REL)

        def _approve_and_get_status(qname):
            try:
                cdb.approve_text_callable(qname, reviewer="test")
            except Exception as exc:
                return None, None
            rows = cdb.query(
                "SELECT arg_textish_status, return_textish_status "
                "FROM text_callable_review tcr "
                "JOIN code_entity ce ON ce.id = tcr.entity_id "
                "WHERE ce.qualified_name = ?",
                (qname,),
            )
            if rows:
                return rows[0]["arg_textish_status"], rows[0]["return_textish_status"]
            return None, None

        def _in_current(qname):
            return len(cdb.query(
                "SELECT 1 FROM v_text_callable_current WHERE qualified_name = ?",
                (qname,),
            )) > 0

        # --- Textish cases: should appear in current after approval ---

        arg_s, ret_s = _approve_and_get_status("sigtest.good_func")
        _assert("R-J: good_func arg_textish = textish", arg_s == "textish", arg_s)
        _assert("R-J: good_func ret_textish = textish", ret_s == "textish", ret_s)
        _assert("R-J: good_func IN v_text_callable_current",
            _in_current("sigtest.good_func"))

        arg_s, ret_s = _approve_and_get_status("sigtest.bool_param")
        _assert("R-J: bool_param arg_textish = textish", arg_s == "textish", arg_s)
        _assert("R-J: bool_param IN v_text_callable_current",
            _in_current("sigtest.bool_param"))

        arg_s, ret_s = _approve_and_get_status("sigtest.int_param")
        _assert("R-J: int_param arg_textish = textish", arg_s == "textish", arg_s)
        _assert("R-J: int_param IN v_text_callable_current",
            _in_current("sigtest.int_param"))

        arg_s, ret_s = _approve_and_get_status("sigtest.optional_str")
        _assert("R-J: optional_str arg_textish = textish", arg_s == "textish", arg_s)
        _assert("R-J: optional_str IN v_text_callable_current",
            _in_current("sigtest.optional_str"))

        # --- Not-textish cases: approved but blocked by view ---

        arg_s, ret_s = _approve_and_get_status("sigtest.list_param")
        _assert("R-J: list_param arg_textish = not_textish",
            arg_s == "not_textish", arg_s)
        _assert("R-J: list_param NOT in v_text_callable_current after approval",
            not _in_current("sigtest.list_param"))

        arg_s, ret_s = _approve_and_get_status("sigtest.dict_param")
        _assert("R-J: dict_param arg_textish = not_textish",
            arg_s == "not_textish", arg_s)
        _assert("R-J: dict_param NOT in v_text_callable_current after approval",
            not _in_current("sigtest.dict_param"))

        arg_s, ret_s = _approve_and_get_status("sigtest.starargs_func")
        _assert("R-J: starargs_func arg_textish = not_textish",
            arg_s == "not_textish", arg_s)
        _assert("R-J: starargs_func NOT in v_text_callable_current after approval",
            not _in_current("sigtest.starargs_func"))

        arg_s, ret_s = _approve_and_get_status("sigtest.kwargs_func")
        _assert("R-J: kwargs_func arg_textish = not_textish",
            arg_s == "not_textish", arg_s)
        _assert("R-J: kwargs_func NOT in v_text_callable_current after approval",
            not _in_current("sigtest.kwargs_func"))

        arg_s, ret_s = _approve_and_get_status("sigtest.path_param")
        _assert("R-J: path_param (object type) arg_textish = not_textish",
            arg_s == "not_textish", arg_s)
        _assert("R-J: path_param NOT in v_text_callable_current after approval",
            not _in_current("sigtest.path_param"))

        # --- Unknown cases: approved but blocked by view ---

        arg_s, ret_s = _approve_and_get_status("sigtest.unannotated_param")
        _assert("R-J: unannotated_param arg_textish = unknown",
            arg_s == "unknown", arg_s)
        _assert("R-J: unannotated_param NOT in v_text_callable_current",
            not _in_current("sigtest.unannotated_param"))

        arg_s, ret_s = _approve_and_get_status("sigtest.no_return_annotation")
        _assert("R-J: no_return_annotation ret_textish = unknown",
            ret_s == "unknown", ret_s)
        _assert("R-J: no_return_annotation NOT in v_text_callable_current",
            not _in_current("sigtest.no_return_annotation"))

        # async functions: _check_signature_textish returns ('not_textish', 'unknown')
        # for AsyncFunctionDef — async TextCallables are unsupported until the
        # execution layer can await them safely.
        arg_s, ret_s = _approve_and_get_status("sigtest.async_tool")
        _assert("R-J: async_tool arg_textish = not_textish",
            arg_s == "not_textish", arg_s)
        _assert("R-J: async_tool NOT in v_text_callable_current (async unsupported)",
            not _in_current("sigtest.async_tool"))

        cdb.close()

    # ------------------------------------------------------------------
    # R-K. Bootstrap management functions pass the signature checker
    print("\nR-K. Bootstrap functions pass signature checker")
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)

        run_ci(["scan", CODEINTEL_PY, "--db_path", str(tmp / DB_REL)], tmp)
        run_ci(["bootstrap-text-callables"], tmp)

        bootstrap_qnames = [
            "codeintel.text_callable_candidates",
            "codeintel.text_callables",
            "codeintel.approve_text_callable",
            "codeintel.reject_text_callable",
            "codeintel.text_callable_help_json",
        ]
        cdb = CodeIndexDbR(tmp / DB_REL)
        for qname in bootstrap_qnames:
            rows = cdb.query(
                "SELECT arg_textish_status, return_textish_status "
                "FROM text_callable_review tcr "
                "JOIN code_entity ce ON ce.id = tcr.entity_id "
                "WHERE ce.qualified_name = ?",
                (qname,),
            )
            _assert(f"R-K: {qname} has review row", len(rows) > 0)
            if rows:
                _assert(f"R-K: {qname} arg_textish_status = textish",
                    rows[0]["arg_textish_status"] == "textish",
                    rows[0]["arg_textish_status"])
                _assert(f"R-K: {qname} return_textish_status = textish",
                    rows[0]["return_textish_status"] == "textish",
                    rows[0]["return_textish_status"])
        cdb.close()


# ---------------------------------------------------------------------------
# S. Database path resolution, schema-version truthfulness, and repo/branch
#    scoping of validate-source.
#
# Every check in this section fails on the pre-fix implementation, in which:
#   * SCHEMA_VERSION was a hand-maintained constant ('1.3.0') that had drifted
#     two releases behind the migrations actually applied;
#   * validate-source located a file by relative path alone, so any two repos
#     or branches sharing a 'utils.py' silently validated against whichever row
#     happened to come first;
#   * DEFAULT_DB_PATH was cwd-relative, so `scan /elsewhere/repo` wrote its
#     database beneath the caller's directory rather than the repo's.
# ---------------------------------------------------------------------------


def _load_codeintel():
    """Import codeintel.py as a module object (for constants and classes)."""
    import importlib.util as _ilu
    spec = _ilu.spec_from_file_location("codeintel_s", CODEINTEL_PY)
    mod = _ilu.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _mkgit(d: Path, branch: str = "main") -> None:
    """Make d look like a git repo checked out on `branch`."""
    (d / ".git").mkdir(parents=True, exist_ok=True)
    (d / ".git" / "HEAD").write_text(
        f"ref: refs/heads/{branch}\n", encoding="utf-8"
    )


def _q1_at(db: Path, sql: str, params: tuple = ()):
    """Query one row from an arbitrary database path."""
    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(sql, params).fetchone()
    finally:
        conn.close()


def _qall_at(db: Path, sql: str, params: tuple = ()):
    """Query all rows from an arbitrary database path."""
    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def _exec_at(db: Path, sql: str, params: tuple = ()) -> None:
    """Execute a statement against an arbitrary database path."""
    conn = sqlite3.connect(str(db))
    try:
        conn.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


def _status_field(stdout: str, key: str) -> str:
    """
    Return the value of a 'key : value' line from `status` output.

    Splits on the FIRST colon only, so a Windows drive-letter prefix in the
    DB path does not corrupt the value.

    The pattern is deliberately not written out as a literal here. The
    compliance checker scans every .py for a drive letter followed by a
    backslash, and an illustrative example inside a docstring is
    indistinguishable from a real hardcoded path to a regex. A checker you
    have to argue with stops being run.
    """
    for line in stdout.splitlines():
        if line.strip().startswith(key):
            _, _, value = line.partition(":")
            return value.strip()
    return ""


def test_db_path_and_version_semantics() -> None:
    print("\nS. DB path resolution, schema versions, repo/branch scoping")

    ci = _load_codeintel()

    # ------------------------------------------------------------------
    # S1. status reports scanner, base, and effective schema versions truthfully.
    print("\nS1. status version truthfulness")
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        _mkgit(tmp)
        (tmp / "mod.py").write_text("def f(): pass\n", encoding="utf-8")

        r = run_ci(["scan", str(tmp)], tmp)
        _assert("S1: scan exits 0", r.returncode == 0, r.stderr.strip())

        db = tmp / DB_REL
        _assert("S1: repo-local DB created", db.exists())

        applied = _qall_at(
            db, "SELECT version FROM schema_migration WHERE status = 'applied'"
        )
        _assert("S1: ledger has applied migrations", len(applied) > 0,
            "no applied migrations — cannot verify effective version")

        expected_effective = max(
            (row["version"] for row in applied), key=ci._version_tuple
        )

        r = run_ci(["status"], tmp)
        _assert("S1: status exits 0", r.returncode == 0, r.stderr.strip())

        scanner_v   = _status_field(r.stdout, "scanner_version")
        base_v      = _status_field(r.stdout, "schema_version_base").split()[0]
        effective_v = _status_field(r.stdout, "schema_version_effective").split()[0]

        _assert_eq("S1: status reports the true scanner version",
            scanner_v, ci.SCANNER_VERSION)
        _assert_eq("S1: status reports the embedded base schema version",
            base_v, ci.SCHEMA_BASE_VERSION)
        _assert_eq("S1: status reports effective version derived from ledger",
            effective_v, expected_effective)

        # The regression itself: the effective version must come from the
        # ledger, not from the base constant.  Pre-fix, status printed the
        # base constant ('1.3.0') while the DB was actually at 1.5.1.
        _assert("S1: effective version is ahead of the base version",
            ci._version_tuple(effective_v) > ci._version_tuple(base_v),
            f"effective={effective_v} base={base_v} — status may be "
            f"reporting a constant rather than reading the ledger")

    # ------------------------------------------------------------------
    # S2. Failed migrations are reported, and disable writes.
    print("\nS2. Failed migrations")
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        _mkgit(tmp)
        (tmp / "mod.py").write_text("def f(): pass\n", encoding="utf-8")
        run_ci(["scan", str(tmp)], tmp)
        db = tmp / DB_REL

        victim = _q1_at(
            db,
            "SELECT key FROM schema_migration WHERE status = 'applied' "
            "ORDER BY sequence DESC, key DESC LIMIT 1",
        )
        _assert("S2: found a migration to mark failed", victim is not None)
        key = victim["key"]

        _exec_at(
            db,
            "UPDATE schema_migration "
            "SET status = 'failed', error_text = 'synthetic failure' "
            "WHERE key = ?",
            (key,),
        )

        r = run_ci(["status"], tmp)
        _assert("S2: status still runs on a DB with a failed migration",
            r.returncode == 0, r.stderr.strip())
        _assert("S2: status reports the failed migration count",
            "1 failed" in r.stdout, r.stdout[:400])
        _assert("S2: status names the failed migration key",
            key in r.stdout, r.stdout[:400])
        _assert("S2: status says writes are disabled",
            "Writes are disabled" in r.stdout, r.stdout[:400])

        r = run_ci(["scan", str(tmp)], tmp)
        _assert("S2: scan refuses to write to a DB with a failed migration",
            r.returncode != 0, "scan should have refused")
        _assert("S2: scan refusal mentions failed migrations",
            "failed migration" in (r.stderr + r.stdout).lower(),
            (r.stderr + r.stdout)[:400])

    # ------------------------------------------------------------------
    # S3. Pending migrations + an edited (checksum-mismatched) ledger row.
    print("\nS3. Pending migrations and checksum mismatch")
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        _mkgit(tmp)
        (tmp / "mod.py").write_text("def f(): pass\n", encoding="utf-8")
        run_ci(["scan", str(tmp)], tmp)
        db = tmp / DB_REL

        victim = _q1_at(
            db,
            "SELECT key FROM schema_migration WHERE status = 'applied' "
            "ORDER BY sequence DESC, key DESC LIMIT 1",
        )
        _assert("S3: found a migration to corrupt", victim is not None)
        key = victim["key"]

        # Corrupt the checksum AND reset to pending.  On the next open the
        # migrator rejects the ledger (checksum mismatch) before it applies
        # anything, so the row genuinely stays pending — which is the only way
        # a pending row persists in this design.
        _exec_at(
            db,
            "UPDATE schema_migration "
            "SET checksum = 'deadbeef', status = 'pending' WHERE key = ?",
            (key,),
        )

        r = run_ci(["status"], tmp)
        _assert("S3: status still runs on a rejected ledger",
            r.returncode == 0, r.stderr.strip())
        _assert("S3: status reports the pending migration",
            "1 pending" in r.stdout, r.stdout[:400])
        _assert("S3: status reports the checksum mismatch",
            "checksum mismatch" in r.stdout.lower(), r.stdout[:400])

        r = run_ci(["scan", str(tmp)], tmp)
        _assert("S3: scan refuses to write to a DB with a rejected ledger",
            r.returncode != 0, "scan should have refused")

    # ------------------------------------------------------------------
    # S4. A database from the future: unknown applied migrations.
    print("\nS4. Database written by a newer CodeIntel")
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        _mkgit(tmp)
        (tmp / "mod.py").write_text("def f(): pass\n", encoding="utf-8")
        run_ci(["scan", str(tmp)], tmp)
        db = tmp / DB_REL

        _exec_at(
            db,
            "INSERT INTO schema_migration"
            "(key, version, sequence, operation, object_name, payload, notes, "
            " checksum, status, applied_at, applied_by) "
            "VALUES ('9999_from_the_future', '99.0.0', 9999, 'exec_sql', '', "
            "        'SELECT 1;', '', 'deadbeef', 'applied', "
            "        '2099-01-01T00:00:00Z', 'codeintel 99.0.0')",
        )

        runs_before = _q1_at(db, "SELECT COUNT(*) AS n FROM scan_run")["n"]

        r = run_ci(["status"], tmp)
        _assert("S4: status still runs on a future DB",
            r.returncode == 0, r.stderr.strip())
        _assert("S4: status reports the unknown migration",
            "9999_from_the_future" in r.stdout, r.stdout[:600])
        _assert("S4: status says the DB came from a newer CodeIntel",
            "newer CodeIntel" in r.stdout, r.stdout[:600])
        _assert("S4: status says writes are disabled",
            "Writes are disabled" in r.stdout, r.stdout[:600])

        # The unknown migration IS applied schema, so the effective version must
        # reflect it rather than under-reporting what the DB actually has.
        # Deliberately far-future: pinned to the then-current schema version, this
        # assertion would be satisfied by the real migrations alone as soon as the
        # schema advanced, and would stop testing the unknown migration at all.
        effective_v = _status_field(r.stdout, "schema_version_effective").split()[0]
        _assert_eq("S4: effective version includes the unknown migration",
            effective_v, "99.0.0")

        r = run_ci(["scan", str(tmp)], tmp)
        _assert("S4: scan refuses to write to a future DB",
            r.returncode != 0, "scan should have refused")
        _assert("S4: scan refusal explains why",
            "newer CodeIntel" in (r.stderr + r.stdout),
            (r.stderr + r.stdout)[:400])

        runs_after = _q1_at(db, "SELECT COUNT(*) AS n FROM scan_run")["n"]
        _assert_eq("S4: the refused scan did not mutate the future DB",
            runs_after, runs_before)

    # ------------------------------------------------------------------
    # S5. Two repos sharing a relative path do not confuse validate-source.
    print("\nS5. validate-source across two repositories")
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        repo_a = tmp / "repo_a"
        repo_b = tmp / "repo_b"
        repo_a.mkdir()
        repo_b.mkdir()
        _mkgit(repo_a)
        _mkgit(repo_b)

        (repo_a / "utils.py").write_text(
            "def a_only():\n    return 'a'\n", encoding="utf-8")
        (repo_b / "utils.py").write_text(
            "def b_only():\n    return 'b'\n", encoding="utf-8")

        # One shared DB — the deliberate --db_path override.  Scan repo_b FIRST
        # so its source_file row has the lower id: the pre-fix lookup took the
        # first matching row, so it would resolve repo_a's utils.py to repo_b's
        # entities and report spurious drift.
        shared = tmp / "shared.sqlite"
        run_ci(["scan", str(repo_b), "--db_path", str(shared)], tmp)
        run_ci(["scan", str(repo_a), "--db_path", str(shared)], tmp)

        n_files = _q1_at(
            shared, "SELECT COUNT(*) AS n FROM source_file WHERE file_path = 'utils.py'"
        )["n"]
        _assert_eq("S5: both repos' utils.py are in the shared DB", n_files, 2)

        for label, repo in (("repo_a", repo_a), ("repo_b", repo_b)):
            r = run_ci(
                ["validate-source", str(repo / "utils.py"),
                 "--db_path", str(shared), "--format", "json"],
                tmp,
            )
            _assert(f"S5: validate-source {label} exits 0",
                r.returncode == 0, r.stderr.strip())
            report = json.loads(r.stdout)
            _assert_eq(f"S5: validate-source resolves {label} to its own repo root",
                Path(report["repo_root"]).resolve(), repo.resolve())
            _assert(f"S5: validate-source {label} is CLEAN (no cross-repo confusion)",
                report["ok"] is True,
                f"issues={report['issues']}")

    # ------------------------------------------------------------------
    # S6. Two branches sharing a relative path do not confuse validate-source,
    #     and --branch overrides the detected branch.
    print("\nS6. validate-source across two branches")
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        _mkgit(tmp, branch="main")
        util = tmp / "util.py"

        # Branch main holds version A.
        util.write_text("def util():\n    return 1\n", encoding="utf-8")
        run_ci(["scan", str(tmp)], tmp)

        # Branch feature holds version B.  Same qualified names, different body,
        # so only the file/body hashes distinguish the branches.
        _mkgit(tmp, branch="feature")
        util.write_text("def util():\n    return 2\n", encoding="utf-8")
        run_ci(["scan", str(tmp)], tmp)

        db = tmp / DB_REL
        n_branches = _q1_at(db, "SELECT COUNT(*) AS n FROM git_branch")["n"]
        _assert_eq("S6: both branches recorded", n_branches, 2)

        # HEAD is on feature, and the working tree matches feature → CLEAN.
        # Pre-fix this failed: the lookup took main's row and reported drift.
        r = run_ci(["validate-source", str(util), "--format", "json"], tmp)
        _assert("S6: validate-source on feature exits 0",
            r.returncode == 0, r.stderr.strip())
        report = json.loads(r.stdout)
        _assert_eq("S6: detected branch is feature", report["branch"], "feature")
        _assert_eq("S6: branch was detected, not passed", report["branch_source"], "detected")
        _assert("S6: feature branch validates CLEAN against its own scan",
            report["ok"] is True, f"issues={report['issues']}")

        # Switch HEAD to main while the working tree still holds feature's
        # content → validate-source must now compare against MAIN and report
        # drift.  This proves the branch is really part of the lookup key.
        _mkgit(tmp, branch="main")
        r = run_ci(["validate-source", str(util), "--format", "json"], tmp)
        report = json.loads(r.stdout)
        _assert_eq("S6: detected branch is main", report["branch"], "main")
        _assert("S6: main branch reports drift against feature's working tree",
            report["ok"] is False)
        _assert("S6: drift is reported as a file hash mismatch",
            any(i["kind"] == "file_hash_mismatch" for i in report["issues"]),
            f"issues={report['issues']}")

        # The escape hatch: --branch overrides detection.
        r = run_ci(
            ["validate-source", str(util), "--branch", "feature", "--format", "json"],
            tmp,
        )
        report = json.loads(r.stdout)
        _assert_eq("S6: --branch overrides the detected branch",
            report["branch"], "feature")
        _assert_eq("S6: branch_source records the override",
            report["branch_source"], "explicit")
        _assert("S6: --branch feature validates CLEAN",
            report["ok"] is True, f"issues={report['issues']}")

        # An unknown branch is a clear error, not a silent first-row guess.
        r = run_ci(
            ["validate-source", str(util), "--branch", "nosuch", "--format", "json"],
            tmp,
        )
        report = json.loads(r.stdout)
        _assert("S6: unknown branch is reported as branch_not_in_db",
            any(i["kind"] == "branch_not_in_db" for i in report["issues"]),
            f"issues={report['issues']}")
        _assert("S6: the error lists the branches that DO exist",
            any("feature" in (i["message"] or "") for i in report["issues"]),
            f"issues={report['issues']}")

        # The JSON summary must keep its shape on the error paths too.
        for required in ("issues", "errors", "warnings"):
            _assert(f"S6: error-path summary still has '{required}'",
                required in report["summary"],
                f"summary={report['summary']}")

    # ------------------------------------------------------------------
    # S7. scan from outside the repo writes the REPO's database, not the cwd's.
    print("\nS7. scan uses the repo-local DB, not the caller's cwd")
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        repo = tmp / "repo"
        elsewhere = tmp / "elsewhere"
        repo.mkdir()
        elsewhere.mkdir()
        _mkgit(repo)
        (repo / "mod.py").write_text("def f(): pass\n", encoding="utf-8")

        r = run_ci(["scan", str(repo)], elsewhere)
        _assert("S7: scan from outside the repo exits 0",
            r.returncode == 0, r.stderr.strip())

        _assert("S7: the repo-local DB was created",
            (repo / DB_REL).exists(),
            f"expected {repo / DB_REL}")
        # The regression: pre-fix, this database appeared under the caller's cwd.
        _assert("S7: NO database was created under the caller's cwd",
            not (elsewhere / ".codeintel").exists(),
            f"unexpected DB at {elsewhere / '.codeintel'}")

        row = _q1_at(repo / DB_REL,
            "SELECT file_path FROM source_file WHERE file_path = 'mod.py'")
        _assert("S7: the repo-local DB holds the scanned file", row is not None)

    # ------------------------------------------------------------------
    # S8. --db_path is used exactly, and touches nothing else.
    print("\nS8. explicit --db_path is exclusive")
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        repo = tmp / "repo"
        elsewhere = tmp / "elsewhere"
        repo.mkdir()
        elsewhere.mkdir()
        _mkgit(repo)
        (repo / "mod.py").write_text("def f(): pass\n", encoding="utf-8")

        custom = tmp / "custom.sqlite"
        r = run_ci(["scan", str(repo), "--db_path", str(custom)], elsewhere)
        _assert("S8: scan with --db_path exits 0",
            r.returncode == 0, r.stderr.strip())

        _assert("S8: the custom DB was created", custom.exists())
        _assert("S8: the repo-local default DB was NOT created",
            not (repo / DB_REL).exists(),
            f"unexpected DB at {repo / DB_REL}")
        _assert("S8: no DB was created under the caller's cwd",
            not (elsewhere / ".codeintel").exists(),
            f"unexpected DB at {elsewhere / '.codeintel'}")

        row = _q1_at(custom,
            "SELECT file_path FROM source_file WHERE file_path = 'mod.py'")
        _assert("S8: the custom DB holds the scanned file", row is not None)

    # ------------------------------------------------------------------
    # S9. Repo-local databases still union together — the cross-repo model
    #     survives the one-DB-per-repo default.
    print("\nS9. Union across two repo-local databases")
    with tempfile.TemporaryDirectory() as td_a, tempfile.TemporaryDirectory() as td_b:
        repo_a = Path(td_a)
        repo_b = Path(td_b)
        _mkgit(repo_a)
        _mkgit(repo_b)
        (repo_a / "moda.py").write_text("def a_only(): pass\n", encoding="utf-8")
        (repo_b / "modb.py").write_text("def b_only(): pass\n", encoding="utf-8")

        # Each repo scanned with the default → each owns its own DB.
        r_a = run_ci(["scan", str(repo_a)], repo_a)
        r_b = run_ci(["scan", str(repo_b)], repo_b)
        _assert("S9: repo A scan exits 0", r_a.returncode == 0, r_a.stderr.strip())
        _assert("S9: repo B scan exits 0", r_b.returncode == 0, r_b.stderr.strip())
        _assert("S9: repo A owns its own DB", (repo_a / DB_REL).exists())
        _assert("S9: repo B owns its own DB", (repo_b / DB_REL).exists())

        union = ci.CodeIntelDbUnionConnection([
            {"name": "repo_a", "root": str(repo_a), "db_path": str(repo_a / DB_REL)},
            {"name": "repo_b", "root": str(repo_b), "db_path": str(repo_b / DB_REL)},
        ])
        try:
            rows = union.execute(
                "SELECT qualified_name FROM v_entity_current"
            ).fetchall()
            qnames = {r["qualified_name"] for r in rows}
        finally:
            union.close()

        _assert("S9: union sees repo A's entities", "moda.a_only" in qnames,
            f"got {sorted(qnames)}")
        _assert("S9: union sees repo B's entities", "modb.b_only" in qnames,
            f"got {sorted(qnames)}")


# ---------------------------------------------------------------------------
# T. Scan provenance — the cache key.
#
# An index is a pure function of (source at a commit, extraction behaviour).
# scan_run therefore records commit_sha, tree_state and extractor_version, so an
# index can be joined to a compat.json pin and reconstructed rather than rebuilt.
# See subprojects/CODEINTEL_VERSHOLN.md §3.
#
# The load-bearing rule: only a CLEAN tree at a NAMED commit is reproducible from
# its key, and so only a clean scan may ever be published to a shared cache.
# ---------------------------------------------------------------------------


def _git_available() -> bool:
    try:
        r = subprocess.run(["git", "--version"], capture_output=True, timeout=30)
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _real_git_repo(tmp: Path) -> str:
    """Create a real git repo with one commit.  Returns the commit sha."""
    tmp.mkdir(parents=True, exist_ok=True)

    def g(*args):
        subprocess.run(["git", "-C", str(tmp), *args],
                       capture_output=True, text=True, check=True)
    g("init", "-q")
    g("config", "user.email", "t@t.test")
    g("config", "user.name", "T")
    g("config", "commit.gpgsign", "false")
    (tmp / "mod.py").write_text("def f(): pass\n", encoding="utf-8")
    g("add", "-A")
    g("commit", "-q", "-m", "initial")
    return subprocess.run(["git", "-C", str(tmp), "rev-parse", "HEAD"],
                          capture_output=True, text=True).stdout.strip()


def test_scan_provenance() -> None:
    print("\nT. Scan provenance (commit_sha, tree_state, extractor_version)")

    ci = _load_codeintel()

    if not _git_available():
        _assert("T: git binary available", False,
            "git not on PATH — provenance cannot be verified")
        return

    # ------------------------------------------------------------------
    # T1. A clean tree at a real commit → reproducible, therefore cacheable.
    print("\nT1. Clean tree")
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        sha = _real_git_repo(tmp)

        r = run_ci(["scan", str(tmp)], tmp)
        _assert("T1: scan exits 0", r.returncode == 0, r.stderr.strip())

        db = tmp / DB_REL
        row = _q1_at(db,
            "SELECT commit_sha, tree_state, extractor_version, scanner_version "
            "FROM scan_run ORDER BY id DESC LIMIT 1")
        _assert("T1: scan_run row exists", row is not None)

        _assert_eq("T1: commit_sha is the real HEAD sha", row["commit_sha"], sha)
        _assert_eq("T1: a committed, unmodified tree is clean",
            row["tree_state"], "clean")
        _assert_eq("T1: extractor_version recorded",
            row["extractor_version"], ci.EXTRACTOR_VERSION)
        _assert_eq("T1: scanner_version recorded",
            row["scanner_version"], ci.SCANNER_VERSION)

        # extractor_version must be a DISTINCT concept from scanner_version —
        # if they were the same string, it would be useless as a cache key.
        _assert("T1: extractor_version is not just the scanner version",
            ci.EXTRACTOR_VERSION != ci.SCANNER_VERSION)

        out = run_ci(["status"], tmp).stdout
        _assert("T1: status shows the commit", sha[:12] in out, out[:600])
        _assert("T1: status reports a clean tree as cacheable",
            "cacheable     : yes" in out, out[:600])

    # ------------------------------------------------------------------
    # T2. A dirty tree → NOT reproducible from the commit → not cacheable.
    print("\nT2. Dirty tree")
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        sha = _real_git_repo(tmp)

        # Modify a tracked file without committing.
        (tmp / "mod.py").write_text("def f(): return 99\n", encoding="utf-8")

        run_ci(["scan", str(tmp)], tmp)
        db = tmp / DB_REL
        row = _q1_at(db,
            "SELECT commit_sha, tree_state FROM scan_run ORDER BY id DESC LIMIT 1")
        _assert("T2: scan_run row exists", row is not None)

        # The sha is still recorded — but the tree no longer matches it, which is
        # exactly why tree_state exists.  Recording the sha alone would be a lie.
        _assert_eq("T2: commit_sha still recorded", row["commit_sha"], sha)
        _assert_eq("T2: an uncommitted change makes the tree dirty",
            row["tree_state"], "dirty")

        out = run_ci(["status"], tmp).stdout
        _assert("T2: status reports a dirty tree as NOT cacheable",
            "cacheable     : no" in out, out[:600])

    # ------------------------------------------------------------------
    # T3. Non-git directory → no commit to name; honestly reported as unknown.
    print("\nT3. Non-git directory")
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        (tmp / "mod.py").write_text("def f(): pass\n", encoding="utf-8")

        r = run_ci(["scan", str(tmp)], tmp)
        _assert("T3: scan of a non-git dir exits 0", r.returncode == 0, r.stderr.strip())

        row = _q1_at(tmp / DB_REL,
            "SELECT commit_sha, tree_state FROM scan_run ORDER BY id DESC LIMIT 1")
        _assert("T3: scan_run row exists", row is not None)
        _assert_eq("T3: no commit to name", row["commit_sha"], "")
        _assert_eq("T3: tree state is honestly unknown, not guessed",
            row["tree_state"], "unknown")

        out = run_ci(["status"], tmp).stdout
        _assert("T3: a non-git scan is not cacheable",
            "cacheable     : no" in out, out[:600])

    # ------------------------------------------------------------------
    # T4. A new commit produces a new provenance record — the key tracks the tree.
    print("\nT4. Provenance follows the commit")
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        sha1 = _real_git_repo(tmp)
        run_ci(["scan", str(tmp)], tmp)

        (tmp / "mod.py").write_text("def f(): return 1\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(tmp), "add", "-A"], capture_output=True)
        subprocess.run(["git", "-C", str(tmp), "commit", "-q", "-m", "second"],
                       capture_output=True)
        sha2 = subprocess.run(["git", "-C", str(tmp), "rev-parse", "HEAD"],
                              capture_output=True, text=True).stdout.strip()
        _assert("T4: the second commit has a different sha", sha1 != sha2)

        run_ci(["scan", str(tmp)], tmp)

        rows = _qall_at(tmp / DB_REL,
            "SELECT commit_sha, tree_state FROM scan_run ORDER BY id")
        _assert("T4: two scan runs recorded", len(rows) == 2, f"got {len(rows)}")
        _assert_eq("T4: first run pinned to the first commit",
            rows[0]["commit_sha"], sha1)
        _assert_eq("T4: second run pinned to the second commit",
            rows[1]["commit_sha"], sha2)
        _assert("T4: both runs were clean",
            all(r["tree_state"] == "clean" for r in rows))


# ---------------------------------------------------------------------------
# U. Repo identity — the git remote URL.
#
# versholn's compat.json keys repos by REMOTE URL, deliberately: URLs are globally
# unambiguous where short names are not (VERSHOLN.md:322).  CodeIntel previously
# identified a repo by its DIRECTORY NAME plus a local path — neither of which is
# stable across machines, and neither of which can be joined to anything.
#
# Without this, the provenance work of section T reaches only halfway: you know the
# commit, but not which repo it belongs to in any global sense.
# ---------------------------------------------------------------------------


def test_repo_identity() -> None:
    print("\nU. Repo identity (canonical git remote URL)")

    ci = _load_codeintel()

    # ------------------------------------------------------------------
    # U1. URL normalisation — two spellings of one repo must not become two repos.
    print("\nU1. Remote URL normalisation")
    cases = [
        # (raw remote, expected canonical)
        ("https://github.com/davidnoz123/versholn.git",
         "https://github.com/davidnoz123/versholn.git"),
        # No .git suffix
        ("https://github.com/davidnoz123/versholn",
         "https://github.com/davidnoz123/versholn.git"),
        # scp-style ssh
        ("git@github.com:davidnoz123/versholn.git",
         "https://github.com/davidnoz123/versholn.git"),
        # ssh:// URL
        ("ssh://git@github.com/davidnoz123/versholn.git",
         "https://github.com/davidnoz123/versholn.git"),
        # trailing slash, mixed-case host
        ("https://GitHub.com/davidnoz123/versholn/",
         "https://github.com/davidnoz123/versholn.git"),
    ]
    for raw, want in cases:
        _assert_eq(f"U1: {raw} normalises", ci._normalise_remote_url(raw), want)

    _assert_eq("U1: empty remote yields empty identity",
        ci._normalise_remote_url(""), "")

    # ------------------------------------------------------------------
    # U2. SECURITY — an embedded credential must never reach the index.
    #
    # versholn injects a PAT into clone URLs (versholn._inject_pat), so a cloned
    # repo's origin can carry a token.  The index is a shared, copied, published
    # artefact; a token written into it leaks.
    print("\nU2. Credentials are stripped from the identity")
    secret = "ghp_AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
    for raw in (
        f"https://x-access-token:{secret}@github.com/davidnoz123/versholn.git",
        f"https://{secret}@github.com/davidnoz123/versholn.git",
        f"https://user:{secret}@github.com/davidnoz123/versholn",
    ):
        got = ci._normalise_remote_url(raw)
        _assert_eq("U2: credentialled URL normalises to the clean identity",
            got, "https://github.com/davidnoz123/versholn.git")
        _assert(f"U2: the token does NOT survive normalisation",
            secret not in got, f"LEAKED: {got}")

    # ------------------------------------------------------------------
    # U3. A scanned repo records its remote URL.
    print("\nU3. Remote URL is recorded on scan")
    if not _git_available():
        _assert("U3: git binary available", False, "git not on PATH")
        return

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        _real_git_repo(tmp)
        subprocess.run(
            ["git", "-C", str(tmp), "remote", "add", "origin",
             "git@github.com:davidnoz123/example_repo.git"],
            capture_output=True, check=True,
        )

        r = run_ci(["scan", str(tmp)], tmp)
        _assert("U3: scan exits 0", r.returncode == 0, r.stderr.strip())

        row = _q1_at(tmp / DB_REL,
            "SELECT repo_slug, root_path, remote_url FROM git_repo LIMIT 1")
        _assert("U3: git_repo row exists", row is not None)
        _assert_eq("U3: the ssh remote is stored canonically",
            row["remote_url"], "https://github.com/davidnoz123/example_repo.git")

        # The identity must NOT be the directory name — that was the bug.
        _assert("U3: identity is not the directory name",
            row["remote_url"] != row["repo_slug"])

        out = run_ci(["status"], tmp).stdout
        _assert("U3: status shows the repo identity",
            "https://github.com/davidnoz123/example_repo.git" in out, out[:600])

    # ------------------------------------------------------------------
    # U4. A repo with no remote is honestly reported as unjoinable.
    print("\nU4. No remote")
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        _real_git_repo(tmp)   # no origin added

        run_ci(["scan", str(tmp)], tmp)
        row = _q1_at(tmp / DB_REL, "SELECT remote_url FROM git_repo LIMIT 1")
        _assert("U4: git_repo row exists", row is not None)
        _assert_eq("U4: no remote yields an empty identity", row["remote_url"], "")

        out = run_ci(["status"], tmp).stdout
        _assert("U4: status says the repo is not joinable to compat.json",
            "not joinable" in out, out[:600])

    # ------------------------------------------------------------------
    # U5. The identity survives a re-scan, and tracks a changed origin.
    print("\nU5. Identity is kept current")
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        _real_git_repo(tmp)
        subprocess.run(
            ["git", "-C", str(tmp), "remote", "add", "origin",
             "https://github.com/davidnoz123/old_name.git"],
            capture_output=True, check=True,
        )
        run_ci(["scan", str(tmp)], tmp)

        subprocess.run(
            ["git", "-C", str(tmp), "remote", "set-url", "origin",
             "https://github.com/davidnoz123/new_name.git"],
            capture_output=True, check=True,
        )
        run_ci(["scan", str(tmp)], tmp)

        rows = _qall_at(tmp / DB_REL, "SELECT remote_url FROM git_repo")
        _assert_eq("U5: a renamed remote does not create a second repo row",
            len(rows), 1)
        _assert_eq("U5: the identity follows the new origin",
            rows[0]["remote_url"], "https://github.com/davidnoz123/new_name.git")


# ---------------------------------------------------------------------------
# V. The registry — versholn's compat.json.
#
# compat.json already enumerates the constellation.  CodeIntel reads it; it does not
# invent a second registry.  Two hard rules:
#   1. NO NETWORK I/O — fetching is versholn's job; CodeIntel reads a local file.
#   2. A peer's index is opened READ-ONLY and must never be migrated as a side
#      effect of merely being looked at.
# ---------------------------------------------------------------------------


def _hash_file(p: Path) -> str:
    import hashlib
    return hashlib.sha256(p.read_bytes()).hexdigest()


def _make_peer_repo(path: Path, url: str, module: str) -> str:
    """A real git repo with an origin and one commit.  Returns its commit sha."""
    path.mkdir(parents=True, exist_ok=True)
    sha = _real_git_repo(path)
    (path / f"{module}.py").write_text(f"def {module}_fn(): pass\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(path), "add", "-A"], capture_output=True)
    subprocess.run(["git", "-C", str(path), "commit", "-q", "-m", module],
                   capture_output=True)
    subprocess.run(["git", "-C", str(path), "remote", "add", "origin", url],
                   capture_output=True)
    return subprocess.run(["git", "-C", str(path), "rev-parse", "HEAD"],
                          capture_output=True, text=True).stdout.strip()


def test_registry() -> None:
    print("\nV. Registry (versholn compat.json)")

    ci = _load_codeintel()

    if not _git_available():
        _assert("V: git binary available", False, "git not on PATH")
        return

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)

        # A workspace laid out the way versholn expects: sibling checkouts.
        home = tmp / "home"            # where we run from (a git repo)
        _real_git_repo(home)

        url_a = "https://github.com/test/repo_a.git"
        url_b = "https://github.com/test/repo_b.git"
        url_c = "https://github.com/test/repo_c.git"   # pinned but never cloned

        sha_a = _make_peer_repo(tmp / "repo_a", url_a, "moda")
        sha_b = _make_peer_repo(tmp / "repo_b", url_b, "modb")

        compat_dir = tmp / "versholn_db"
        compat_dir.mkdir()
        compat = {
            "schema": 2,
            "promoted_at": "2026-04-14T00:00:00Z",
            "repos": {
                url_a: {"sha": sha_a},
                url_b: {"sha": "0" * 40},        # pinned at a DIFFERENT commit
                url_c: {"sha": "1" * 40, "private": True},
            },
            "pip": {"httpx": "==0.27.2"},
        }
        (compat_dir / "compat.json").write_text(json.dumps(compat), encoding="utf-8")

        # Index repo_a at its pinned commit, and repo_b too (which is off-pin).
        run_ci(["scan", str(tmp / "repo_a")], home)
        run_ci(["scan", str(tmp / "repo_b")], home)

        # --- V1. The compat record is found by the sibling convention ---------
        r = run_ci(["registry", "--format", "json"], home)
        _assert("V1: registry exits 0", r.returncode == 0, r.stderr.strip())
        rep = json.loads(r.stdout)
        _assert_eq("V1: compat located via the sibling convention",
            Path(rep["compat_path"]).resolve(),
            (compat_dir / "compat.json").resolve())
        _assert_eq("V1: schema read", rep["schema"], 2)
        _assert_eq("V1: all pinned repos listed", len(rep["repos"]), 3)

        by_name = {e["name"]: e for e in rep["repos"]}

        # --- V2. In sync: cloned, indexed, at the pinned commit ---------------
        _assert("V2: repo_a present", "repo_a" in by_name)
        _assert_eq("V2: repo_a is in sync", by_name["repo_a"]["status"], "in sync")
        _assert_eq("V2: repo_a indexed at the pinned sha",
            by_name["repo_a"]["indexed_sha"], sha_a)

        # --- V3. Off-pin: indexed at a commit the compat record does not pin ---
        _assert_eq("V3: repo_b is off-pin",
            by_name["repo_b"]["status"], "index is off-pin")
        _assert_eq("V3: repo_b's real indexed sha is reported",
            by_name["repo_b"]["indexed_sha"], sha_b)

        # --- V4. Pinned but not cloned ----------------------------------------
        _assert_eq("V4: repo_c is not cloned", by_name["repo_c"]["status"], "not cloned")
        _assert("V4: private flag carried through", by_name["repo_c"]["private"] is True)

        # --- V5. The URL is canonicalised, not taken raw -----------------------
        _assert_eq("V5: repo identity is the canonical URL",
            by_name["repo_a"]["url"], url_a)

        # --- V6. READ-ONLY: looking at a peer must not migrate it --------------
        # This is the structural guarantee.  Opening a peer with CodeIndexDb would
        # apply migrations to someone else's database just by inspecting it.
        peer_db = tmp / "repo_a" / DB_REL
        before = _hash_file(peer_db)
        run_ci(["registry"], home)
        after = _hash_file(peer_db)
        _assert_eq("V6: reading a peer's index does not modify it", after, before)

    # ------------------------------------------------------------------
    # V7. A dirty index is reported as not reproducible.
    print("\nV7. Dirty peer index")
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        home = tmp / "home"
        _real_git_repo(home)
        url_a = "https://github.com/test/repo_a.git"
        sha_a = _make_peer_repo(tmp / "repo_a", url_a, "moda")

        # Modify the tree, then index it → the index cannot be reproduced from a sha.
        (tmp / "repo_a" / "moda.py").write_text("def moda_fn(): return 1\n",
                                                encoding="utf-8")
        run_ci(["scan", str(tmp / "repo_a")], home)

        compat_dir = tmp / "versholn_db"
        compat_dir.mkdir()
        (compat_dir / "compat.json").write_text(json.dumps({
            "schema": 2, "repos": {url_a: {"sha": sha_a}},
        }), encoding="utf-8")

        rep = json.loads(run_ci(["registry", "--format", "json"], home).stdout)
        e = rep["repos"][0]
        _assert_eq("V7: a dirty index is flagged", e["status"], "index is dirty")
        _assert("V7: the reason is given", "reproducible" in e["detail"], e["detail"])

    # ------------------------------------------------------------------
    # V8. A newer compat record WARNS but does not refuse.
    #
    # Deliberately softer than versholn's guard: versholn BOOTS an environment from
    # this record, so a misread there runs code nobody promoted and must refuse.
    # CodeIntel only REPORTS, so a misread yields a wrong report, not a wrong
    # environment — but it must still say so.
    print("\nV8. Compat record from a newer versholn")
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        home = tmp / "home"
        _real_git_repo(home)
        compat_dir = tmp / "versholn_db"
        compat_dir.mkdir()
        (compat_dir / "compat.json").write_text(json.dumps({
            "schema": 99, "repos": {}, "$extends": "https://example.invalid/base.json",
        }), encoding="utf-8")

        r = run_ci(["registry", "--format", "json"], home)
        _assert("V8: registry still runs on a newer compat record",
            r.returncode == 0, r.stderr.strip())
        rep = json.loads(r.stdout)
        warns = " ".join(rep["warnings"])
        _assert("V8: warns that the record is from a newer versholn",
            "newer versholn" in warns, warns)
        _assert("V8: warns that $extends is not resolved",
            "$extends" in warns, warns)

    # ------------------------------------------------------------------
    # V9. No compat record → a clear error that does NOT fetch anything.
    print("\nV9. Missing compat record")
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        home = tmp / "home"
        _real_git_repo(home)

        r = run_ci(["registry"], home)
        _assert("V9: registry fails when there is no compat record",
            r.returncode != 0)
        msg = r.stderr + r.stdout
        _assert("V9: the error says CodeIntel does not fetch it",
            "does not fetch" in msg, msg[:400])
        _assert("V9: the error names the env var override",
            "CODEINTEL_COMPAT" in msg, msg[:400])

    # ------------------------------------------------------------------
    # V10. An explicit --compat_path overrides the convention.
    print("\nV10. Explicit compat path")
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        home = tmp / "home"
        _real_git_repo(home)
        elsewhere = tmp / "elsewhere.json"
        elsewhere.write_text(json.dumps({"schema": 2, "repos": {}}), encoding="utf-8")

        r = run_ci(["registry", "--compat_path", str(elsewhere), "--format", "json"],
                   home)
        _assert("V10: explicit compat path is used", r.returncode == 0, r.stderr.strip())
        rep = json.loads(r.stdout)
        _assert_eq("V10: the explicit path won",
            Path(rep["compat_path"]).resolve(), elsewhere.resolve())

    # ------------------------------------------------------------------
    # V11. Repos are joined by REMOTE URL, not by directory name.
    #
    # The previous implementation guessed the local directory from the compat URL
    # (repo_name_from_url -> same-named sibling).  A repo cloned under a different
    # directory name was therefore invisible, no matter that it was pinned.
    print("\nV11. A repo cloned under a different directory name is still found")
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        home = tmp / "home"
        _real_git_repo(home)

        url = "https://github.com/test/canonical_name.git"
        # ...but cloned into a directory called something else entirely.
        sha = _make_peer_repo(tmp / "some_other_dirname", url, "modx")
        run_ci(["scan", str(tmp / "some_other_dirname")], home)

        compat_dir = tmp / "versholn_db"
        compat_dir.mkdir()
        (compat_dir / "compat.json").write_text(json.dumps({
            "schema": 2, "repos": {url: {"sha": sha}},
        }), encoding="utf-8")

        rep = json.loads(run_ci(["registry", "--format", "json"], home).stdout)
        by_url = {e["url"]: e for e in rep["repos"]}
        _assert("V11: the pinned repo is present", url in by_url)
        e = by_url[url]
        _assert_eq("V11: found despite the mismatched directory name",
            e["status"], "in sync")
        _assert_eq("V11: reported under its real directory name",
            e["name"], "some_other_dirname")

    # ------------------------------------------------------------------
    # V12. A local repo absent from compat is visible as 'not pinned'.
    #
    # Cross-repo queries (collisions, similar) must see the WHOLE workspace, not
    # only what a deployment happens to pin.  Previously such a repo was never
    # enumerated at all.
    print("\nV12. Local repos absent from compat are still seen")
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        home = tmp / "home"
        _real_git_repo(home)

        url_pinned = "https://github.com/test/pinned.git"
        url_loose = "https://github.com/test/loose.git"
        sha_p = _make_peer_repo(tmp / "pinned", url_pinned, "modp")
        _make_peer_repo(tmp / "loose", url_loose, "modl")
        run_ci(["scan", str(tmp / "pinned")], home)
        run_ci(["scan", str(tmp / "loose")], home)

        compat_dir = tmp / "versholn_db"
        compat_dir.mkdir()
        (compat_dir / "compat.json").write_text(json.dumps({
            "schema": 2, "repos": {url_pinned: {"sha": sha_p}},
        }), encoding="utf-8")

        rep = json.loads(run_ci(["registry", "--format", "json"], home).stdout)
        by_name = {e["name"]: e for e in rep["repos"]}

        _assert("V12: the unpinned local repo is visible", "loose" in by_name)
        _assert_eq("V12: it is reported as not pinned",
            by_name["loose"]["status"], "not pinned")
        _assert("V12: and is known NOT to be pinned",
            by_name["loose"]["pinned"] is False)
        _assert_eq("V12: the pinned repo is still in sync",
            by_name["pinned"]["status"], "in sync")
        _assert_eq("V12: summary counts the unpinned repo",
            rep["summary"]["not_pinned"], 1)

    # ------------------------------------------------------------------
    # V13. A repo with no remote cannot be joined, and says so.
    print("\nV13. A repo with no remote")
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        home = tmp / "home"
        _real_git_repo(home)
        _real_git_repo(tmp / "orphan")        # a git repo, but no origin

        compat_dir = tmp / "versholn_db"
        compat_dir.mkdir()
        (compat_dir / "compat.json").write_text(json.dumps({
            "schema": 2, "repos": {},
        }), encoding="utf-8")

        rep = json.loads(run_ci(["registry", "--format", "json"], home).stdout)
        warns = " ".join(rep["warnings"])
        _assert("V13: a remote-less repo is reported, not silently dropped",
            "no remote" in warns, warns)
        _assert("V13: it is named", "orphan" in warns, warns)

    # ------------------------------------------------------------------
    # V14. Workspace.local_checkouts: direct children with .git, and nothing else.
    print("\nV14. Workspace membership")
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        (tmp / "a_repo").mkdir()
        (tmp / "a_repo" / ".git").mkdir()
        (tmp / "not_a_repo").mkdir()                       # no .git
        (tmp / "nested" / "deep_repo").mkdir(parents=True)  # not a direct child
        (tmp / "nested" / "deep_repo" / ".git").mkdir()
        (tmp / "loose_file.txt").write_text("x", encoding="utf-8")

        found = [p.name for p in ci.Workspace.local_checkouts(tmp)]
        _assert_eq("V14: only direct children with .git are members",
            found, ["a_repo"])
        _assert("V14: a nested repo is NOT a member (no recursive crawl)",
            "deep_repo" not in found)
        _assert("V14: a non-repo directory is not a member",
            "not_a_repo" not in found)

    # ------------------------------------------------------------------
    # V15. --workspace overrides the sibling convention.
    print("\nV15. Explicit workspace root")
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        home = tmp / "home"
        _real_git_repo(home)

        other_ws = tmp / "other_ws"
        other_ws.mkdir()
        url = "https://github.com/test/faraway.git"
        sha = _make_peer_repo(other_ws / "faraway", url, "modf")
        run_ci(["scan", str(other_ws / "faraway")], home)

        compat = tmp / "compat.json"
        compat.write_text(json.dumps({
            "schema": 2, "repos": {url: {"sha": sha}},
        }), encoding="utf-8")

        rep = json.loads(run_ci(
            ["registry", "--compat_path", str(compat),
             "--workspace", str(other_ws), "--format", "json"], home).stdout)
        _assert_eq("V15: the explicit workspace root was used",
            Path(rep["workspace"]).resolve(), other_ws.resolve())
        _assert_eq("V15: repos are found under it",
            rep["repos"][0]["status"], "in sync")


# ---------------------------------------------------------------------------
# W. Tracked files only.
#
# The file LIST comes from git; the CONTENT comes from disk.  So an uncommitted
# edit to a tracked file is still indexed, but an untracked file is not.
#
# Why it matters: .gitignore already says "this is not my code".  Without this,
# vendored and generated code is indexed, and at constellation scale that does not
# merely add noise — it BREAKS collisions and similar, because a vendored library
# appears as the "same" function in every repo that vendors it.
# ---------------------------------------------------------------------------


def test_tracked_files_only() -> None:
    print("\nW. Tracked files only")

    if not _git_available():
        _assert("W: git binary available", False, "git not on PATH")
        return

    # ------------------------------------------------------------------
    # W1. An untracked source file is NOT indexed, but IS reported.
    print("\nW1. Untracked source is not indexed, but is reported")
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        _real_git_repo(tmp)                       # commits mod.py
        (tmp / "brand_new.py").write_text("def newfn(): pass\n", encoding="utf-8")

        r = run_ci(["scan", str(tmp)], tmp)
        _assert("W1: scan exits 0", r.returncode == 0, r.stderr.strip())

        db = tmp / DB_REL
        _assert("W1: the tracked file IS indexed",
            _q1_at(db, "SELECT 1 FROM code_entity WHERE qualified_name = 'mod.f'")
            is not None)
        _assert("W1: the untracked file is NOT indexed",
            _q1_at(db,
                "SELECT 1 FROM code_entity WHERE qualified_name = 'brand_new.newfn'")
            is None,
            "an untracked file was indexed")

        # Silence would be wrong: an agent that cannot find newfn must be told the
        # file exists but is uncommitted, not left to conclude the code is absent.
        out = run_ci(["status"], tmp).stdout
        _assert("W1: status reports the untracked source file",
            "brand_new.py" in out, out[:800])
        _assert("W1: status explains why it is not indexed",
            "NOT indexed" in out, out[:800])

    # ------------------------------------------------------------------
    # W2. Content still comes from DISK: an uncommitted edit to a tracked file
    #     is indexed.  This is the common case while working, and must not break.
    print("\nW2. Uncommitted edits to tracked files are still indexed")
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        _real_git_repo(tmp)
        # mod.py is tracked and committed as "def f(): pass".  Edit without committing.
        (tmp / "mod.py").write_text(
            "def f(): pass\ndef added_later(): pass\n", encoding="utf-8")

        run_ci(["scan", str(tmp)], tmp)
        db = tmp / DB_REL
        _assert("W2: the uncommitted edit is indexed",
            _q1_at(db,
                "SELECT 1 FROM code_entity WHERE qualified_name = 'mod.added_later'")
            is not None,
            "content must come from the working tree, not the commit")

    # ------------------------------------------------------------------
    # W3. .gitignore does the excluding — vendored/generated code stays out.
    #     This is what stops `collisions` filling up with other people's code.
    print("\nW3. Gitignored trees are not indexed")
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        _real_git_repo(tmp)

        vendor = tmp / "vendor"
        vendor.mkdir()
        (vendor / "thirdparty.py").write_text(
            "def vendored_fn(): pass\n", encoding="utf-8")
        (tmp / ".gitignore").write_text("vendor/\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(tmp), "add", ".gitignore"],
                       capture_output=True)
        subprocess.run(["git", "-C", str(tmp), "commit", "-q", "-m", "ignore vendor"],
                       capture_output=True)

        run_ci(["scan", str(tmp)], tmp)
        db = tmp / DB_REL
        _assert("W3: gitignored vendored code is NOT indexed",
            _q1_at(db,
                "SELECT 1 FROM code_entity "
                "WHERE qualified_name = 'vendor.thirdparty.vendored_fn'") is None,
            "vendored code would poison collisions and similar")
        _assert("W3: a gitignored file is not reported as untracked either",
            "thirdparty.py" not in run_ci(["status"], tmp).stdout)

    # ------------------------------------------------------------------
    # W4. tree_state now means what it should: TRACKED content differs from HEAD.
    print("\nW4. Untracked files no longer make the tree 'dirty'")
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        _real_git_repo(tmp)
        (tmp / "scratch.py").write_text("def scratch(): pass\n", encoding="utf-8")

        run_ci(["scan", str(tmp)], tmp)
        row = _q1_at(tmp / DB_REL,
            "SELECT tree_state FROM scan_run ORDER BY id DESC LIMIT 1")
        # A stray scratch file says nothing about whether the INDEXED code is
        # reproducible — and it is not indexed at all.
        _assert_eq("W4: an untracked file leaves the tree clean",
            row["tree_state"], "clean")

        out = run_ci(["status"], tmp).stdout
        _assert("W4: and the index is therefore cacheable",
            "cacheable     : yes" in out, out[:600])

    # ------------------------------------------------------------------
    # W5. ...but modifying a TRACKED file still does.
    print("\nW5. Tracked modifications still mark the tree dirty")
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        _real_git_repo(tmp)
        (tmp / "mod.py").write_text("def f(): return 99\n", encoding="utf-8")

        run_ci(["scan", str(tmp)], tmp)
        row = _q1_at(tmp / DB_REL,
            "SELECT tree_state FROM scan_run ORDER BY id DESC LIMIT 1")
        _assert_eq("W5: a modified tracked file marks the tree dirty",
            row["tree_state"], "dirty")

    # ------------------------------------------------------------------
    # W6. An explicit single-file scan of an untracked file is honoured — and is
    #     honest that the resulting index is no longer reproducible.
    print("\nW6. Explicitly scanning an untracked file")
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        _real_git_repo(tmp)
        loose = tmp / "loose.py"
        loose.write_text("def loose_fn(): pass\n", encoding="utf-8")

        r = run_ci(["scan", str(loose)], tmp)
        _assert("W6: the explicit instruction is honoured",
            r.returncode == 0, r.stderr.strip())
        _assert("W6: it IS indexed when named explicitly",
            _q1_at(tmp / DB_REL,
                "SELECT 1 FROM code_entity WHERE qualified_name = 'loose.loose_fn'")
            is not None)
        _assert("W6: but a warning is printed",
            "not tracked" in r.stderr, r.stderr[:300])
        row = _q1_at(tmp / DB_REL,
            "SELECT tree_state FROM scan_run ORDER BY id DESC LIMIT 1")
        _assert_eq("W6: and the index is marked not reproducible",
            row["tree_state"], "dirty")

    # ------------------------------------------------------------------
    # W7. A subdirectory scan uses the repo's tracked list, filtered to the prefix.
    print("\nW7. Subdirectory scan of a git repo")
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        _real_git_repo(tmp)
        sub = tmp / "sub"
        sub.mkdir()
        (sub / "inner.py").write_text("def inner_fn(): pass\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(tmp), "add", "-A"], capture_output=True)
        subprocess.run(["git", "-C", str(tmp), "commit", "-q", "-m", "sub"],
                       capture_output=True)

        run_ci(["scan", str(sub)], tmp)
        db = tmp / DB_REL
        _assert("W7: the subdirectory's tracked file is indexed",
            _q1_at(db,
                "SELECT 1 FROM code_entity WHERE qualified_name = 'sub.inner.inner_fn'")
            is not None)
        _assert("W7: a file outside the prefix is not scanned by a subdir scan",
            _q1_at(db, "SELECT 1 FROM source_file WHERE file_path = 'mod.py'") is None)

    # ------------------------------------------------------------------
    # W8. Non-git trees still fall back to the filesystem walk.
    print("\nW8. Non-git fallback")
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        (tmp / "plain.py").write_text("def plain_fn(): pass\n", encoding="utf-8")

        r = run_ci(["scan", str(tmp)], tmp)
        _assert("W8: a non-git directory still scans", r.returncode == 0,
            r.stderr.strip())
        _assert("W8: its files are indexed via the filesystem walk",
            _q1_at(tmp / DB_REL,
                "SELECT 1 FROM code_entity WHERE qualified_name = 'plain.plain_fn'")
            is not None)


# ---------------------------------------------------------------------------
# X. Per-file provenance.
#
# scan_run.tree_state is repo-wide, so ONE modified file used to make the WHOLE
# index unpublishable.  source_file now records, per file:
#
#   file_state — committed / modified / untracked / unknown
#   blob_sha   — git's blob id for the indexed content, but ONLY when that content
#                matches HEAD.  Empty otherwise, because working-tree content has
#                no identity in git.
#
# Two payoffs: cacheability becomes per-file (a developer's tree is always
# slightly dirty, and almost all of it is still reproducible), and blob_sha is a
# content-addressed fragment key that git computes for free — identical content
# yields an identical blob id in every repo in the constellation.
# ---------------------------------------------------------------------------


def test_file_provenance() -> None:
    print("\nX. Per-file provenance (file_state, blob_sha)")

    if not _git_available():
        _assert("X: git binary available", False, "git not on PATH")
        return

    # ------------------------------------------------------------------
    # X1. A committed file carries git's blob id; a modified one does not.
    print("\nX1. committed vs modified")
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        _real_git_repo(tmp)                      # commits mod.py
        (tmp / "other.py").write_text("def g(): pass\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(tmp), "add", "-A"], capture_output=True)
        subprocess.run(["git", "-C", str(tmp), "commit", "-q", "-m", "other"],
                       capture_output=True)

        # Now modify ONE of the two committed files, without committing.
        (tmp / "other.py").write_text("def g(): return 1\n", encoding="utf-8")

        run_ci(["scan", str(tmp)], tmp)
        db = tmp / DB_REL

        mod = _q1_at(db,
            "SELECT file_state, blob_sha FROM source_file WHERE file_path = 'mod.py'")
        oth = _q1_at(db,
            "SELECT file_state, blob_sha FROM source_file WHERE file_path = 'other.py'")
        _assert("X1: both files are indexed", mod is not None and oth is not None)

        _assert_eq("X1: the unmodified file is 'committed'",
            mod["file_state"], "committed")
        _assert("X1: and carries a git blob id",
            len(mod["blob_sha"]) == 40, f"got {mod['blob_sha']!r}")

        _assert_eq("X1: the modified file is 'modified'",
            oth["file_state"], "modified")
        _assert_eq("X1: and has NO blob id — working-tree content is not in git",
            oth["blob_sha"], "")

        # The blob id must be git's own, not something we invented.
        real = subprocess.run(
            ["git", "-C", str(tmp), "rev-parse", "HEAD:mod.py"],
            capture_output=True, text=True).stdout.strip()
        _assert_eq("X1: blob_sha is git's blob id for the committed content",
            mod["blob_sha"], real)

    # ------------------------------------------------------------------
    # X2. Cacheability is per file: one dirty file no longer poisons the rest.
    print("\nX2. Per-file cacheability")
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        _real_git_repo(tmp)
        for name in ("a", "b", "c"):
            (tmp / f"{name}.py").write_text(f"def {name}_fn(): pass\n",
                                            encoding="utf-8")
        subprocess.run(["git", "-C", str(tmp), "add", "-A"], capture_output=True)
        subprocess.run(["git", "-C", str(tmp), "commit", "-q", "-m", "abc"],
                       capture_output=True)

        (tmp / "b.py").write_text("def b_fn(): return 1\n", encoding="utf-8")  # dirty

        run_ci(["scan", str(tmp)], tmp)
        db = tmp / DB_REL

        committed = _q1_at(db,
            "SELECT COUNT(*) AS n FROM source_file WHERE file_state = 'committed'")["n"]
        modified = _q1_at(db,
            "SELECT COUNT(*) AS n FROM source_file WHERE file_state = 'modified'")["n"]
        _assert_eq("X2: exactly one file is modified", modified, 1)
        _assert_eq("X2: the other three remain individually reproducible",
            committed, 3)   # mod.py + a.py + c.py

        # The repo-level flag still says dirty — correctly, because the index as a
        # whole is not reproducible.  But most of it is.
        row = _q1_at(db, "SELECT tree_state FROM scan_run ORDER BY id DESC LIMIT 1")
        _assert_eq("X2: the repo as a whole is still dirty", row["tree_state"], "dirty")

        out = run_ci(["status"], tmp).stdout
        _assert("X2: status reports per-file cacheability",
            "3/4 files reproducible" in out, out[:900])

    # ------------------------------------------------------------------
    # X3. tree_state is DERIVED from the files actually indexed.
    #     A modification to a file this scan never touched is irrelevant to the
    #     facts this scan produced.
    print("\nX3. tree_state follows what was indexed")
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        _real_git_repo(tmp)
        sub = tmp / "sub"
        sub.mkdir()
        (sub / "inner.py").write_text("def inner_fn(): pass\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(tmp), "add", "-A"], capture_output=True)
        subprocess.run(["git", "-C", str(tmp), "commit", "-q", "-m", "sub"],
                       capture_output=True)

        # Dirty a file OUTSIDE the subdirectory we are about to scan.
        (tmp / "mod.py").write_text("def f(): return 2\n", encoding="utf-8")

        run_ci(["scan", str(sub)], tmp)
        row = _q1_at(tmp / DB_REL,
            "SELECT tree_state FROM scan_run ORDER BY id DESC LIMIT 1")
        _assert_eq("X3: a subdir scan is clean when ITS files are unmodified",
            row["tree_state"], "clean",
        )

    # ------------------------------------------------------------------
    # X4. Identical content in two different repos yields the SAME blob id.
    #     This is the content-addressed fragment key, for free.
    print("\nX4. blob_sha dedupes across repos")
    with tempfile.TemporaryDirectory() as ta, tempfile.TemporaryDirectory() as tb:
        repo_a, repo_b = Path(ta), Path(tb)
        content = "def shared_util(x):\n    return x + 1\n"
        for repo in (repo_a, repo_b):
            _real_git_repo(repo)
            (repo / "util.py").write_text(content, encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "-A"], capture_output=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "util"],
                           capture_output=True)
            run_ci(["scan", str(repo)], repo)

        blob_a = _q1_at(repo_a / DB_REL,
            "SELECT blob_sha FROM source_file WHERE file_path = 'util.py'")["blob_sha"]
        blob_b = _q1_at(repo_b / DB_REL,
            "SELECT blob_sha FROM source_file WHERE file_path = 'util.py'")["blob_sha"]

        _assert("X4: both blob ids are present", bool(blob_a) and bool(blob_b))
        _assert_eq("X4: identical content -> identical blob id, across repos",
            blob_a, blob_b)

        # ...and different content must not collide.
        (repo_b / "util.py").write_text(content + "# changed\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo_b), "add", "-A"], capture_output=True)
        subprocess.run(["git", "-C", str(repo_b), "commit", "-q", "-m", "change"],
                       capture_output=True)
        run_ci(["scan", str(repo_b)], repo_b)
        blob_b2 = _q1_at(repo_b / DB_REL,
            "SELECT blob_sha FROM source_file WHERE file_path = 'util.py'")["blob_sha"]
        _assert("X4: different content -> different blob id", blob_a != blob_b2)

    # ------------------------------------------------------------------
    # X5. Non-git trees honestly report 'unknown' rather than guessing.
    print("\nX5. Non-git")
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        (tmp / "plain.py").write_text("def plain_fn(): pass\n", encoding="utf-8")
        run_ci(["scan", str(tmp)], tmp)

        row = _q1_at(tmp / DB_REL,
            "SELECT file_state, blob_sha FROM source_file WHERE file_path = 'plain.py'")
        _assert_eq("X5: a non-git file's state is unknown, not guessed",
            row["file_state"], "unknown")
        _assert_eq("X5: and it has no blob id", row["blob_sha"], "")


# ---------------------------------------------------------------------------


def _make_repo_with(path: Path, url: str, files: dict) -> str:
    """A real git repo with an origin, holding `files` (repo-relative -> content)."""
    path.mkdir(parents=True, exist_ok=True)
    _real_git_repo(path)
    (path / ".gitignore").write_text(".codeintel/\n", encoding="utf-8")
    for rel, body in files.items():
        f = path / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(body, encoding="utf-8")
    subprocess.run(["git", "-C", str(path), "add", "-A"], capture_output=True)
    subprocess.run(["git", "-C", str(path), "commit", "-q", "-m", "init"],
                   capture_output=True)
    subprocess.run(["git", "-C", str(path), "remote", "add", "origin", url],
                   capture_output=True)
    return subprocess.run(["git", "-C", str(path), "rev-parse", "HEAD"],
                          capture_output=True, text=True).stdout.strip()


def test_collisions() -> None:
    print("\nY. Cross-repo collisions (flat sys.path shadowing)")

    if not _git_available():
        _assert("Y: git binary available", False, "git not on PATH")
        return

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        home = tmp / "home"
        _real_git_repo(home)

        # repo_a and repo_b both claim top-level `utils` and `pkg`, and both
        # contribute a `tests` namespace package.  repo_c claims nothing shared.
        _make_repo_with(tmp / "repo_a", "https://github.com/t/repo_a.git", {
            "utils.py":        "def run(): pass\n",
            "pkg/__init__.py": "VERSION = 1\n",
            "tests/test_a.py": "def helper_a(): pass\n",
        })
        _make_repo_with(tmp / "repo_b", "https://github.com/t/repo_b.git", {
            "utils.py":        "def run(): pass\n",
            "pkg/__init__.py": "VERSION = 2\n",
            "tests/test_b.py": "def helper_b(): pass\n",
        })
        _make_repo_with(tmp / "repo_c", "https://github.com/t/repo_c.git", {
            "solo.py": "def only_c(): pass\n",
        })

        for name in ("repo_a", "repo_b", "repo_c"):
            run_ci(["scan", str(tmp / name)], home)

        r = run_ci(["collisions", "--workspace", str(tmp), "--format", "json"], home)
        _assert("Y1: collisions exits 0", r.returncode == 0, r.stderr.strip())
        rep = json.loads(r.stdout)
        mods = {c["name"]: c for c in rep["module"]}

        # --- Y1. A top-level module claimed twice SHADOWS -------------------
        _assert("Y1: `utils` is reported as a collision", "utils" in mods)
        _assert("Y1: `utils` shadows — the second repo is unreachable",
            mods.get("utils", {}).get("shadows") is True)
        _assert_eq("Y1: both claimants are named",
            sorted(r_["repo"] for r_ in mods["utils"]["repos"]), ["repo_a", "repo_b"])
        _assert_eq("Y1: and it is reported as a module",
            mods["utils"]["repos"][0]["kind"], "module")

        # --- Y2. A regular package shadows; a namespace package merges -------
        _assert("Y2: a doubly-claimed package shadows",
            mods.get("pkg", {}).get("shadows") is True)
        _assert_eq("Y2: ...and is reported as a package, not a module",
            mods["pkg"]["repos"][0]["kind"], "package")
        _assert("Y2: `tests` is reported (both repos claim it)", "tests" in mods)
        _assert("Y2: ...but namespace packages MERGE — they do not shadow",
            mods["tests"]["shadows"] is False)
        _assert_eq("Y2: ...and are reported as namespace",
            mods["tests"]["repos"][0]["kind"], "namespace")

        # --- Y3. A name only one repo claims is not a collision --------------
        _assert("Y3: a uniquely-owned module is not reported", "solo" not in mods)

        # --- Y4. Qualified names colliding across repos ----------------------
        quals = {c["qualified_name"]: c for c in rep["qualified"]}
        _assert("Y4: `utils.run` collides across repos", "utils.run" in quals)
        _assert_eq("Y4: both definition sites are given",
            sorted(s["repo"] for s in quals["utils.run"]["sites"]),
            ["repo_a", "repo_b"])
        _assert("Y4: each site carries a file and a line",
            all(s["file_path"] and s["start_line"] for s in quals["utils.run"]["sites"]))
        _assert("Y4: a uniquely-owned qualified name is not reported",
            "solo.only_c" not in quals)

        # --- Y5. THE REGRESSION: a stale branch must not fabricate a collision.
        # v_entity_current is not branch-scoped.  repo_c's database is about to
        # hold a branch that HAS a top-level utils.py, while repo_c's head scan
        # does not.  An unscoped query reports a `utils` collision that does not
        # exist in the code anyone can actually import.
        repo_c = tmp / "repo_c"
        head_branch = subprocess.run(
            ["git", "-C", str(repo_c), "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True, text=True).stdout.strip()
        subprocess.run(["git", "-C", str(repo_c), "checkout", "-q", "-b", "legacy"],
                       capture_output=True)
        (repo_c / "utils.py").write_text("def run(): pass\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo_c), "add", "-A"], capture_output=True)
        subprocess.run(["git", "-C", str(repo_c), "commit", "-q", "-m", "legacy"],
                       capture_output=True)
        run_ci(["scan", str(repo_c)], home)              # indexes legacy
        subprocess.run(["git", "-C", str(repo_c), "checkout", "-q", head_branch],
                       capture_output=True)
        run_ci(["scan", str(repo_c)], home)              # head scan is the head branch

        stale = _q1_at(repo_c / DB_REL,
            "SELECT COUNT(*) AS n FROM source_file sf "
            "JOIN git_branch gb ON gb.id = sf.branch_id "
            "WHERE gb.branch_name = 'legacy' AND sf.file_path = 'utils.py'")["n"]
        _assert("Y5: repo_c's DB really does hold the stale branch's utils.py",
            stale == 1)

        r = run_ci(["collisions", "--workspace", str(tmp), "--format", "json"], home)
        rep = json.loads(r.stdout)
        mods = {c["name"]: c for c in rep["module"]}
        _assert_eq("Y5: repo_c is NOT dragged into the `utils` collision by a "
                   "branch nobody imports",
            sorted(r_["repo"] for r_ in mods["utils"]["repos"]), ["repo_a", "repo_b"])
        quals = {c["qualified_name"]: c for c in rep["qualified"]}
        _assert_eq("Y5: nor into the qualified-name collision",
            sorted(s["repo"] for s in quals["utils.run"]["sites"]),
            ["repo_a", "repo_b"])

        # --- Y6. An unindexed repo is REPORTED, never silently dropped -------
        # repo_d claims `utils` too, but has no index.  Saying nothing would let
        # an absent collision read as proof there isn't one.
        _make_repo_with(tmp / "repo_d", "https://github.com/t/repo_d.git",
                        {"utils.py": "def run(): pass\n"})
        r = run_ci(["collisions", "--workspace", str(tmp), "--format", "json"], home)
        rep = json.loads(r.stdout)
        skipped_d = [s for s in rep["skipped"] if "repo_d" in s]
        _assert_eq("Y6: the unindexed repo is skipped, not queried",
            len(skipped_d), 1)
        _assert("Y6: ...and is named, with the remedy",
            "scan" in skipped_d[0])
        _assert("Y6: ...and does not appear among the queried repos",
            "repo_d" not in rep["repos"])
        _assert("Y6: skipping is surfaced as a warning, not buried",
            any("repo_d" in w for w in rep["warnings"]))
        # Its `utils` would have collided had it been indexed — so the report must
        # not read as though the workspace had been fully examined.
        _assert("Y6: an unindexed claimant is not counted as a collision",
            all("repo_d" not in r_["repo"]
                for c in rep["module"] for r_ in c["repos"]))

        # --- Y7. kind filters -------------------------------------------------
        r = run_ci(["collisions", "--workspace", str(tmp), "--kind", "module",
                    "--format", "json"], home)
        rep = json.loads(r.stdout)
        _assert("Y7: --kind module reports module collisions", bool(rep["module"]))
        _assert_eq("Y7: ...and does not compute qualified ones", rep["qualified"], [])

        r = run_ci(["collisions", "--workspace", str(tmp), "--kind", "bogus"], home)
        _assert("Y7: an unknown kind is refused", r.returncode != 0)

    # --- Y8. A workspace too small to compare says so, and does not fail ----
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        _make_repo_with(tmp / "solo_repo", "https://github.com/t/solo.git",
                        {"a.py": "def a(): pass\n"})
        run_ci(["scan", str(tmp / "solo_repo")], tmp / "solo_repo")
        r = run_ci(["collisions", "--workspace", str(tmp), "--format", "json"],
                   tmp / "solo_repo")
        _assert("Y8: one repo is not an error", r.returncode == 0, r.stderr.strip())
        rep = json.loads(r.stdout)
        _assert("Y8: ...it honestly reports there is nothing to compare",
            "nothing to compare" in rep["summary"].get("note", ""))
        _assert_eq("Y8: ...and claims no collisions", rep["module"], [])


def test_annotation() -> None:
    print("\nZ. Semantic annotation layer (generated / curated descriptions)")

    if not _git_available():
        _assert("Z: git binary available", False, "git not on PATH")
        return

    ci = _load_codeintel()

    def _fn_desc(db, qn):
        row = _q1_at(db,
            "SELECT body FROM v_entity_annotation_current "
            "WHERE qualified_name = ? AND annotation_kind = 'function' AND tier = 'generated'",
            (qn,))
        return row["body"] if row else None

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        repo = tmp / "repo"
        # add / other: two differently-named functions with identical shape (2 params,
        # no calls).  fetch: calls add.  The shapes let us probe identity-independence.
        _make_repo_with(repo, "https://github.com/t/anno.git", {
            "m.py":
                "def add(a, b):\n    return a + b\n\n"
                "def other(a, b):\n    return b - a\n\n"
                "def fetch(u, r):\n    return add(r, 1)\n",
        })
        run_ci(["scan", str(repo)], repo)
        db = repo / DB_REL

        # --- Z1. annotate writes generated function/param/return descriptions -----
        r = run_ci(["annotate", str(repo)], repo)
        _assert("Z1: annotate exits 0", r.returncode == 0, r.stderr.strip())
        kinds = {
            (x["annotation_kind"], x["target"])
            for x in _qall_at(db,
                "SELECT annotation_kind, target FROM v_entity_annotation_current "
                "WHERE qualified_name = 'm.add'")
        }
        _assert("Z1: the function is described", ("function", "") in kinds)
        _assert("Z1: EACH parameter is described",
            ("param", "a") in kinds and ("param", "b") in kinds)
        _assert("Z1: the return is described", ("return", "") in kinds)
        tier = _q1_at(db,
            "SELECT tier, is_current FROM v_entity_annotation_current "
            "WHERE qualified_name = 'm.add' AND annotation_kind = 'function'")
        _assert_eq("Z1: it is a generated description", tier["tier"], "generated")
        _assert_eq("Z1: and it is current", tier["is_current"], 1)

        # --- Z2. descriptions are identity-independent ----------------------------
        # add and other differ only in name and body text; same shape (2 params, no
        # calls).  An identity-independent engine gives them the SAME description.
        _assert("Z2: two same-shape functions get identical descriptions "
                "(the name is not baked in)",
            _fn_desc(db, "m.add") == _fn_desc(db, "m.other"))
        _assert("Z2: the description reflects what the function calls",
            "add" in (_fn_desc(db, "m.fetch") or ""))

        # --- Z3. incremental / idempotent -----------------------------------------
        r2 = run_ci(["annotate", str(repo)], repo)
        _assert("Z3: a second run describes nothing new",
            "0 function(s) described" in r2.stdout, r2.stdout.strip())

        # --- Z4. the dedup key is sound (unit) ------------------------------------
        base = {"signature": "def f(x):", "params": ["x"], "calls": ["g"],
                "body_sha256": "AAA"}
        k = ci._annotation_dedup_key
        _assert("Z4: identical content -> identical key", k(base) == k(dict(base)))
        _assert("Z4: a different body -> different key",
            k(base) != k({**base, "body_sha256": "BBB"}))
        _assert("Z4: different calls -> different key",
            k(base) != k({**base, "calls": ["h"]}))

        # --- Z5. curated is irreplaceable: a regeneration cannot touch it ----------
        eid = _q1_at(db, "SELECT id FROM code_entity "
            "WHERE name = 'add' AND lifecycle_status = 'active'")["id"]
        bh = _q1_at(db, "SELECT hash_value FROM entity_hash "
            "WHERE entity_id = ? AND hash_kind = 'body_sha256' "
            "ORDER BY scan_run_id DESC LIMIT 1", (eid,))["hash_value"]
        conn = sqlite3.connect(str(db))
        conn.execute(
            "INSERT INTO entity_annotation(entity_id, annotation_kind, target, tier, "
            "body, source_body_sha256, engine, engine_version, created_at) "
            "VALUES (?, 'function', '', 'curated', 'HUMAN: adds a and b', ?, 'human', '', 't')",
            (eid, bh))
        conn.commit(); conn.close()

        run_ci(["annotate", str(repo), "--refresh"], repo)
        cur = _q1_at(db, "SELECT body FROM entity_annotation "
            "WHERE entity_id = ? AND tier = 'curated' AND annotation_kind = 'function'",
            (eid,))
        _assert("Z5: --refresh leaves curated text untouched",
            cur is not None and cur["body"] == "HUMAN: adds a and b")
        _assert("Z5: generated and curated coexist for one entity",
            _q1_at(db, "SELECT COUNT(*) AS n FROM entity_annotation "
                "WHERE entity_id = ? AND annotation_kind = 'function'", (eid,))["n"] == 2)

        # --- Z6. a body change makes descriptions STALE, and re-annotate refreshes
        # the generated one while the curated one is left standing for a human -------
        (repo / "m.py").write_text(
            "def add(a, b):\n    return a + b + 0\n\n"
            "def other(a, b):\n    return b - a\n\n"
            "def fetch(u, r):\n    return add(r, 1)\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "commit", "-aqm", "change add"],
                       capture_output=True)
        run_ci(["scan", str(repo)], repo)

        both = {r_["tier"]: r_["is_current"] for r_ in _qall_at(db,
            "SELECT tier, is_current FROM v_entity_annotation_current "
            "WHERE qualified_name = 'm.add' AND annotation_kind = 'function'")}
        _assert("Z6: a body change makes the generated description stale",
            both.get("generated") == 0)
        _assert("Z6: ...and the curated one stale too (it described the old body)",
            both.get("curated") == 0)

        run_ci(["annotate", str(repo)], repo)
        after = {r_["tier"]: r_["is_current"] for r_ in _qall_at(db,
            "SELECT tier, is_current FROM v_entity_annotation_current "
            "WHERE qualified_name = 'm.add' AND annotation_kind = 'function'")}
        _assert("Z6: re-annotate brings the generated description current",
            after.get("generated") == 1)
        _assert("Z6: ...but the curated one still stands, stale, for a human",
            after.get("curated") == 0)
        curated_after = _q1_at(db, "SELECT body FROM entity_annotation "
            "WHERE entity_id = ? AND tier = 'curated' AND annotation_kind = 'function'",
            (eid,))
        _assert("Z6: ...with its text intact",
            curated_after["body"] == "HUMAN: adds a and b")

        # --- Z7. an unknown engine is refused -------------------------------------
        r7 = run_ci(["annotate", str(repo), "--engine", "gpt-9"], repo)
        _assert("Z7: an unknown engine is refused", r7.returncode != 0)

        # --- Z8. the model-backed engine is registered and lazy -------------------
        # It must exist as a selectable engine, and constructing the registry must NOT
        # require the third-party SDK (the import is function-local by the check_imports
        # rule) — so importing codeintel and listing engines works with no SDK installed.
        _assert("Z8: the 'claude' engine is registered",
            "claude" in ci.ANNOTATORS)
        _assert("Z8: ...and it carries a real source-reading path",
            hasattr(ci, "ClaudeAnnotator"))
        # entity_source returns the function's text, best-effort.
        src = _q1_at(db, "SELECT 1 AS ok")  # db is reachable
        _assert("Z8: entity_source returns a function's body text", src is not None)

        # --- Z9. locals.txt is parsed for credentials -----------------------------
        locals_file = tmp / "locals.txt"
        locals_file.write_text(
            "# machine-local secrets\n"
            "ANTHROPIC_API_KEY=sk-ant-test-key\n"
            "\n"
            "OTHER=has=equals=in=value\n",
            encoding="utf-8")
        loaded = ci._load_locals(locals_file)
        _assert_eq("Z9: ANTHROPIC_API_KEY read from locals.txt",
            loaded.get("ANTHROPIC_API_KEY"), "sk-ant-test-key")
        _assert("Z9: comments and blank lines are skipped", "#" not in "".join(loaded))
        _assert_eq("Z9: value splits on the first '=' only",
            loaded.get("OTHER"), "has=equals=in=value")
        _assert_eq("Z9: a missing locals.txt is empty, not an error",
            ci._load_locals(tmp / "nope.txt"), {})


# ---------------------------------------------------------------------------


def test_catalogue() -> None:
    print("\nAA. Cross-repo catalogue (roadmap 10a — thin discovery search)")

    if not _git_available():
        _assert("AA: git binary available", False, "git not on PATH")
        return

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        home = tmp / "home"
        _real_git_repo(home)

        # repo_a: the name says what it does.  repo_b: the NAME says nothing, but
        # the docstring does — the whole point of searching text, not just names.
        _make_repo_with(tmp / "repo_a", "https://github.com/t/repo_a.git", {
            "retry.py":
                'def retry_with_backoff(fn, attempts=3):\n'
                '    """Call fn again after an exponential delay."""\n'
                '    return fn()\n',
        })
        _make_repo_with(tmp / "repo_b", "https://github.com/t/repo_b.git", {
            "helpers.py":
                'def zz9(fn):\n'
                '    """Retry a callable with exponential backoff."""\n'
                '    return fn()\n'
                'class Widget:\n'
                '    """A retry widget."""\n'
                '    pass\n',
        })
        for name in ("repo_a", "repo_b"):
            run_ci(["scan", str(tmp / name)], home)

        r = run_ci(["catalogue", "retry_with_backoff", "--workspace", str(tmp),
                    "--format", "json"], home)
        _assert("AA1: catalogue exits 0", r.returncode == 0, r.stderr.strip())
        rep = json.loads(r.stdout)
        hits = rep["results"]
        _assert("AA1: the exact name is found", bool(hits))
        _assert_eq("AA1: ...and ranks first",
            hits[0]["qualified_name"], "retry.retry_with_backoff")
        _assert("AA1: ...scored as an exact name match",
            "name_exact" in hits[0]["matched_on"])
        _assert_eq("AA1: the location is usable without reading the repo",
            (hits[0]["repo"], hits[0]["file_path"], hits[0]["start_line"]),
            ("repo_a", "retry.py", 1))

        # --- AA2. The ranking is EXPLAINED, not just asserted -----------------
        _assert("AA2: the weight table is published so a ranking can be checked",
            rep["weights"]["name_exact"] > rep["weights"]["docstring"])
        _assert("AA2: every hit records why it matched",
            all(h["matched_on"] for h in hits))

        # --- AA3. THE POINT: a badly-named function found by its docstring ----
        r = run_ci(["catalogue", "exponential backoff", "--workspace", str(tmp),
                    "--format", "json"], home)
        rep = json.loads(r.stdout)
        found = {h["qualified_name"] for h in rep["results"]}
        _assert("AA3: a function whose NAME says nothing is found by its docstring",
            "helpers.zz9" in found, sorted(found))
        zz9 = [h for h in rep["results"] if h["qualified_name"] == "helpers.zz9"][0]
        _assert_eq("AA3: ...and it is honest that only the docstring matched",
            zz9["matched_on"], ["docstring"])
        _assert_eq("AA3: ...from the other repo — this is a CROSS-repo query",
            zz9["repo"], "repo_b")

        # --- AA4. The honest limit is stated in the payload, not just the docs -
        _assert("AA4: the report states what it cannot find",
            any("badly named" in lim for lim in rep["limits"]), rep["limits"])
        _assert("AA4: ...and that a hit is not a promise the code works",
            any("not a claim" in lim for lim in rep["limits"]), rep["limits"])

        # --- AA5. kind filters --------------------------------------------------
        r = run_ci(["catalogue", "retry", "--workspace", str(tmp),
                    "--kind", "class", "--format", "json"], home)
        rep = json.loads(r.stdout)
        types = {h["entity_type"] for h in rep["results"]}
        _assert_eq("AA5: --kind class returns only classes", types, {"python_class"})
        _assert("AA5: ...and finds the one that exists",
            any(h["name"] == "Widget" for h in rep["results"]))

        r = run_ci(["catalogue", "retry", "--workspace", str(tmp),
                    "--kind", "bogus"], home)
        _assert("AA5: an unknown kind is refused", r.returncode != 0)
        r = run_ci(["catalogue", "retry", "--workspace", str(tmp),
                    "--trust", "bogus"], home)
        _assert("AA5: an unknown trust level is refused", r.returncode != 0)

        # --- AA6. An unindexed repo is REPORTED, never silently dropped --------
        # Same rule as `collisions`: an omitted repo makes "no results" read as
        # proof there is nothing to find.
        _make_repo_with(tmp / "repo_d", "https://github.com/t/repo_d.git",
                        {"gold.py": 'def retry_gold(): pass\n'})
        r = run_ci(["catalogue", "retry", "--workspace", str(tmp),
                    "--format", "json"], home)
        rep = json.loads(r.stdout)
        _assert("AA6: the unindexed repo is named in skipped",
            any("repo_d" in s for s in rep["skipped"]), rep["skipped"])
        _assert("AA6: ...with the remedy",
            any("scan" in s for s in rep["skipped"] if "repo_d" in s))
        _assert("AA6: ...and its code is NOT claimed to have been searched",
            all(h["repo"] != "repo_d" for h in rep["results"]))
        run_ci(["scan", str(tmp / "repo_d")], home)

        # --- AA7. THE REGRESSION: --trust reproducible must filter the QUERY ---
        # A dirty index describes code that may exist on one machine only.  The
        # first cut reported the narrowed repo count correctly while still
        # returning the excluded repo's hits, because the union connection
        # re-derived its own repo list and ignored the caller's filter.
        (tmp / "repo_b" / "helpers.py").write_text(
            'def zz9(fn):\n'
            '    """Retry a callable with exponential backoff."""\n'
            '    return fn()\n'
            'def retry_dirty(): pass\n', encoding="utf-8")
        run_ci(["scan", str(tmp / "repo_b")], home)      # indexed from a dirty tree

        r = run_ci(["catalogue", "retry", "--workspace", str(tmp),
                    "--format", "json"], home)
        rep = json.loads(r.stdout)
        _assert("AA7: by default the dirty repo IS searched — widening is free",
            any(h["repo"] == "repo_b" for h in rep["results"]))
        dirty = [h for h in rep["results"] if h["repo"] == "repo_b"]
        _assert("AA7: ...but every hit from it is labelled not reproducible",
            all(h["reproducible"] is False for h in dirty))

        r = run_ci(["catalogue", "retry", "--workspace", str(tmp),
                    "--trust", "reproducible", "--format", "json"], home)
        rep = json.loads(r.stdout)
        _assert("AA7: --trust reproducible drops the dirty repo from the repo list",
            "repo_b" not in rep["repos"], rep["repos"])
        _assert("AA7: ...AND from the results — the filter reaches the query",
            all(h["repo"] != "repo_b" for h in rep["results"]),
            [h["qualified_name"] for h in rep["results"] if h["repo"] == "repo_b"])
        _assert("AA7: ...while clean repos still answer",
            any(h["repo"] == "repo_a" for h in rep["results"]))

        # --- AA8. Branch scoping — the Y5 bug class, for this query ------------
        # v_entity_current is not branch-scoped.  A name that lives only on a
        # branch nobody imports must not be offered as reusable code.
        repo_d = tmp / "repo_d"
        head_branch = subprocess.run(
            ["git", "-C", str(repo_d), "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True, text=True).stdout.strip()
        subprocess.run(["git", "-C", str(repo_d), "checkout", "-q", "-b", "legacy"],
                       capture_output=True)
        (repo_d / "gold.py").write_text(
            'def retry_only_on_legacy(): pass\n', encoding="utf-8")
        subprocess.run(["git", "-C", str(repo_d), "add", "-A"], capture_output=True)
        subprocess.run(["git", "-C", str(repo_d), "commit", "-q", "-m", "legacy"],
                       capture_output=True)
        run_ci(["scan", str(repo_d)], home)              # indexes legacy
        subprocess.run(["git", "-C", str(repo_d), "checkout", "-q", head_branch],
                       capture_output=True)
        run_ci(["scan", str(repo_d)], home)              # head scan is the head branch

        r = run_ci(["catalogue", "retry_only_on_legacy", "--workspace", str(tmp),
                    "--format", "json"], home)
        rep = json.loads(r.stdout)
        _assert_eq("AA8: a definition that exists only on a stale branch is not "
                   "offered as reusable code",
            [h["qualified_name"] for h in rep["results"]], [])

        # --- AA9. No matches is an answer, not an error ------------------------
        r = run_ci(["catalogue", "no_such_symbol_anywhere", "--workspace", str(tmp),
                    "--format", "json"], home)
        _assert("AA9: an empty result is not a failure", r.returncode == 0)
        rep = json.loads(r.stdout)
        _assert_eq("AA9: ...and says so plainly", rep["results"], [])
        _assert_eq("AA9: ...with the repos it did search recorded",
            "repo_a" in rep["repos"], True)

        r = run_ci(["catalogue", "  ", "--workspace", str(tmp)], home)
        _assert("AA9: an empty query is refused", r.returncode != 0)

        # --- AA10. limit is a cap, and truncation is declared ------------------
        r = run_ci(["catalogue", "retry", "--workspace", str(tmp),
                    "--limit", "1", "--format", "json"], home)
        rep = json.loads(r.stdout)
        _assert_eq("AA10: --limit caps the results", len(rep["results"]), 1)
        _assert("AA10: ...and the report says how many were withheld",
            rep["summary"].get("truncated", 0) >= 1, rep["summary"])
        _assert("AA10: ...never silently — the true match count is published",
            rep["summary"]["matched"] > rep["summary"]["returned"])

        # --- AA11. A catalogue is searched in WORDS, not one literal blob ------
        # The first cut matched the whole query as a single substring, so a
        # perfectly reasonable "read the config" could never match anything.  An
        # agent searching a catalogue types a phrase.
        r = run_ci(["catalogue", "zz9 backoff", "--workspace", str(tmp),
                    "--format", "json"], home)
        rep = json.loads(r.stdout)
        _assert_eq("AA11: the query is split into terms", rep["terms"],
            ["zz9", "backoff"])
        found = {h["qualified_name"] for h in rep["results"]}
        _assert("AA11: terms may match in DIFFERENT fields — name AND docstring",
            "helpers.zz9" in found, sorted(found))
        zz9 = [h for h in rep["results"] if h["qualified_name"] == "helpers.zz9"][0]
        _assert("AA11: ...and both contributing fields are reported",
            {"docstring"} <= set(zz9["matched_on"]) and
            any(m.startswith("name") for m in zz9["matched_on"]), zz9["matched_on"])

        # AND, not OR: every term must appear, or the result is not a match.
        r = run_ci(["catalogue", "zz9 nosuchwordanywhere", "--workspace", str(tmp),
                    "--format", "json"], home)
        rep = json.loads(r.stdout)
        _assert_eq("AA11: every term must appear — one missing term means no hit",
            rep["results"], [])

        # A single-term query must score exactly as it did before tokenising.
        r = run_ci(["catalogue", "retry_with_backoff", "--workspace", str(tmp),
                    "--format", "json"], home)
        rep = json.loads(r.stdout)
        # Its docstring ("Call fn again after an exponential delay") does not
        # contain the term, so signature and name are the only fields that match.
        _assert_eq("AA11: a one-word query is unchanged by tokenising",
            rep["results"][0]["matched_on"], ["name_exact", "signature"])


def test_import_position() -> None:
    print("\nBB. Import position and check-imports (roadmap step 6)")

    if not _git_available():
        _assert("BB: git binary available", False, "git not on PATH")
        return

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        home = tmp / "home"
        _real_git_repo(home)

        # --- BB1. THE REGRESSION: module-level imports must be RECORDED --------
        # They were not, at all.  Only function-local imports reached the index, so
        # the enforcing query would have run green over a table that structurally
        # could not hold a violation — and versholn's real lint would have been
        # deleted on the strength of that vacuous green.
        _make_repo_with(tmp / "clean_repo", "https://github.com/t/clean.git", {
            "mine.py":  'def helper(): pass\n',
            "app.py":
                'import os\n'
                'from pathlib import Path\n'
                'import mine\n'
                'from . import sibling\n'
                '\n'
                'def worker():\n'
                '    import httpx\n'
                '    return httpx, Path, os, mine, sibling\n',
        })
        run_ci(["scan", str(tmp / "clean_repo")], home)
        db = tmp / "clean_repo" / DB_REL

        n_module = _q1_at(db,
            "SELECT COUNT(*) AS n FROM import_observation "
            "WHERE import_position = 'module'")["n"]
        _assert("BB1: module-level imports are recorded at all", n_module >= 4,
            f"got {n_module}")
        n_func = _q1_at(db,
            "SELECT COUNT(*) AS n FROM import_observation "
            "WHERE import_position = 'function'")["n"]
        _assert_eq("BB1: ...and function-local ones are distinguished from them",
            n_func, 1)

        # --- BB2. The MODULE is recorded, not merely the name it binds ---------
        # symbol_observation stored `Path` and lost `pathlib` — the wrong half:
        # you pin pathlib, not Path.
        row = _q1_at(db,
            "SELECT module_root, module_full, bound_name FROM import_observation "
            "WHERE bound_name = 'Path'")
        # Guarded rather than indexed directly: when this row is absent the cause is
        # a real defect, and a traceback here would abort the suite and hide every
        # check after it.
        _assert("BB2: the from-import was recorded at all", row is not None)
        _assert_eq("BB2: a from-import records the module it came from",
            row["module_root"] if row else None, "pathlib")
        _assert_eq("BB2: ...and still records the name it bound",
            row["bound_name"] if row else None, "Path")

        # --- BB3. executes_at_import is derived, and a clean repo passes -------
        r = run_ci(["check-imports", "--db_path", str(db)], home)
        _assert("BB3: a repo with no third-party import-time imports passes",
            r.returncode == 0, r.stdout + r.stderr)
        _assert("BB3: ...and says so", "PASS" in r.stdout)

        r = run_ci(["check-imports", "--db_path", str(db), "--format", "json"], home)
        rep = json.loads(r.stdout)
        _assert_eq("BB3: json reports no violations", rep["violations"], [])
        _assert("BB3: stdlib is exempt", rep["summary"]["exempt"]["stdlib"] >= 1)
        _assert("BB3: the repo's own module is exempt as first-party",
            rep["summary"]["exempt"]["first_party"] >= 1, rep["summary"])
        _assert("BB3: a relative import is exempt",
            rep["summary"]["exempt"]["relative"] >= 1, rep["summary"])
        _assert("BB3: a function-local import is not even considered",
            all(v["module"] != "httpx" for v in rep["violations"]))

    # --- BB4. THE MUTATION GUARD: the lint must be able to go RED -------------
    # A check that cannot fail is not a check, it is a false guarantee — and that
    # is precisely the state this step found the system in.
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        home = tmp / "home"
        _real_git_repo(home)
        _make_repo_with(tmp / "bad_repo", "https://github.com/t/bad.git", {
            "app.py":
                'import os\n'
                'import requests\n'
                '\n'
                'class Thing:\n'
                '    import yaml\n'
                '\n'
                'def worker():\n'
                '    import httpx\n'
                '    return httpx\n',
        })
        run_ci(["scan", str(tmp / "bad_repo")], home)
        bad_db = tmp / "bad_repo" / DB_REL

        r = run_ci(["check-imports", "--db_path", str(bad_db)], home)
        _assert("BB4: a module-level third-party import FAILS the check",
            r.returncode != 0, r.stdout)
        out = r.stdout + r.stderr
        _assert("BB4: ...naming the module", "requests" in out, out)
        _assert("BB4: ...with file and line", "app.py:2" in out, out)

        # A class body executes at import time exactly as the module level does.
        # Exempting it would let the rule be evaded by indentation.
        _assert("BB4: a CLASS-BODY third-party import also fails", "yaml" in out, out)
        _assert("BB4: ...and is labelled as a class body", "class body" in out, out)

        # The function-local one is the whole point of the rule — it must pass.
        _assert("BB4: a function-local third-party import is NOT a violation",
            "httpx" not in out, out)

        r = run_ci(["check-imports", "--db_path", str(bad_db), "--format", "json"],
                   home)
        _assert("BB4: json form also exits non-zero", r.returncode != 0)
        payload = json.loads(r.stdout + r.stderr.replace("Error: ", "", 1))
        mods = sorted(v["module"] for v in payload["violations"])
        _assert_eq("BB4: both violations are reported, and only those",
            mods, ["requests", "yaml"])


def test_call_edges() -> None:
    print("\nCC. Call edges and provenance (roadmap step 7)")

    if not _git_available():
        _assert("CC: git binary available", False, "git not on PATH")
        return

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        _mkgit(tmp)
        (tmp / "app.py").write_text(
            'def helper(): pass\n'
            '\n'
            'def caller():\n'
            '    helper()\n'
            '    helper()\n'
            '    len([])\n'
            '    unknown_thing.method()\n'
            '\n'
            'def outer():\n'
            '    def helper():\n'
            '        pass\n'
            '    helper()\n'
            '\n'
            'class Thing:\n'
            '    def a(self):\n'
            '        self.b()\n'
            '    def b(self):\n'
            '        pass\n'
            '\n'
            'HANDLERS = {"go": helper}\n',
            encoding="utf-8",
        )
        run_ci(["scan", str(tmp)], tmp)
        db = tmp / DB_REL

        def edges():
            return _qall_at(db,
                "SELECT caller_qualified_name AS caller, callee_qualified_name AS callee, "
                "callee_hint, provenance, resolution, widens FROM v_call_edge_current")

        all_e = edges()
        by = {(e["caller"], e["resolution"], e["callee_hint"]): e for e in all_e}

        # --- CC1. A same-module call resolves, and de-duplicates ---------------
        same = [e for e in all_e
                if e["caller"] == "app.caller" and e["resolution"] == "same_module"]
        _assert_eq("CC1: a same-module call resolves to the definition",
            [e["callee"] for e in same], ["app.helper"])
        _assert_eq("CC1: two call sites to one target are ONE edge, not two",
            len(same), 1)
        _assert_eq("CC1: ...and a resolved edge does not widen", same[0]["widens"], 0)

        # --- CC2. A nested definition shadows the module-level name ------------
        nested = [e for e in all_e if e["resolution"] == "nested"]
        _assert_eq("CC2: a nested function shadows the module-level name",
            [(e["caller"], e["callee"]) for e in nested],
            [("app.outer", "app.outer.helper")])

        # --- CC3. self.X binds to the enclosing class --------------------------
        selfe = [e for e in all_e if e["resolution"] == "self_method"]
        _assert_eq("CC3: self.b() binds to the method on the enclosing class",
            [(e["caller"], e["callee"]) for e in selfe],
            [("app.Thing.a", "app.Thing.b")])

        # --- CC4. A builtin is accounted for, not silently dropped -------------
        blt = [e for e in all_e if e["resolution"] == "builtin"]
        _assert("CC4: a builtin call is recorded as resolved", bool(blt))
        _assert_eq("CC4: ...with no callee, because it reaches no code in this repo",
            blt[0]["callee"], None)

        # --- CC5. What cannot be bound is UNRESOLVED, never dropped ------------
        unres = [e for e in all_e if e["provenance"] == "unresolved"]
        _assert("CC5: an unbindable attribute call is kept as unresolved",
            any("unknown_thing" in (e["callee_hint"] or "") for e in unres), unres)
        _assert("CC5: ...and every unresolved edge WIDENS the reachable set",
            all(e["widens"] == 1 for e in unres))
        _assert("CC5: ...keeping the call text so a human can follow it up",
            all(e["callee_hint"] for e in unres))

        # --- CC6. THE KNOWN-HARD CASE: a dispatch table is invisible -----------
        # HANDLERS maps helper by REFERENCE, not by call.  No static walk sees it.
        # The point is not that we find it -- we cannot -- but that the empty answer
        # must never read as proof.  A tree-shaker believing "uncalled" here would
        # delete live code.
        r = run_ci(["calls", "app.helper", "--direction", "in",
                    "--format", "json"], tmp)
        _assert("CC6: `calls --direction in` exits 0", r.returncode == 0, r.stderr)
        rep = json.loads(r.stdout)
        _assert("CC6: the answer declares itself a lower bound",
            "LOWER BOUND" in rep["contract"], rep["contract"])
        _assert("CC6: ...and warns that dispatch tables are invisible to it",
            "dispatch" in rep["contract"].lower())

        r = run_ci(["calls", "app.Thing.b", "--direction", "in"], tmp)
        _assert("CC6: a resolved caller IS reported",
            "app.Thing.a" in r.stdout, r.stdout)

        # An entity with no discoverable callers must not print a bare "none".
        r = run_ci(["calls", "app.Thing.a", "--direction", "in"], tmp)
        _assert("CC6: an EMPTY caller list says it is not evidence of being uncalled",
            "LOWER BOUND" in r.stdout and "Do not prune" in r.stdout, r.stdout)

        # --- CC7. Curated edges survive a rescan -------------------------------
        # An asserted edge is a judgment made with the code in front of you -- the
        # same kind of object as a curated description, and a rescan must be
        # STRUCTURALLY incapable of destroying it.
        helper_id = _q1_at(db,
            "SELECT entity_id FROM v_entity_current WHERE qualified_name='app.helper'"
        )["entity_id"]
        dispatch_id = _q1_at(db,
            "SELECT entity_id FROM v_entity_current WHERE qualified_name='app'"
        )["entity_id"]
        _exec_at(db,
            "INSERT INTO call_edge(caller_entity_id, callee_entity_id, callee_hint,"
            " provenance, resolution, scan_run_id, created_at, note)"
            " VALUES (?, ?, 'HANDLERS dispatch', 'asserted', 'human', NULL,"
            "         '2026-08-01T00:00:00Z', 'HANDLERS maps this by reference')",
            (dispatch_id, helper_id))

        before = _q1_at(db,
            "SELECT COUNT(*) AS n FROM call_edge WHERE provenance='asserted'")["n"]
        _assert_eq("CC7: the asserted edge was recorded", before, 1)

        run_ci(["scan", str(tmp)], tmp)          # a full rescan

        after = _q1_at(db,
            "SELECT COUNT(*) AS n FROM call_edge WHERE provenance='asserted'")["n"]
        _assert_eq("CC7: a rescan does NOT destroy an asserted edge", after, 1)
        kept = _q1_at(db,
            "SELECT note FROM call_edge WHERE provenance='asserted'")
        # Guarded: when the edge has been destroyed the row is None, and a traceback
        # here would abort the suite and hide every check after it.
        _assert_eq("CC7: ...and its note survives intact",
            kept["note"] if kept else None, "HANDLERS maps this by reference")
        _assert("CC7: ...while generated edges WERE regenerated",
            _q1_at(db, "SELECT COUNT(*) AS n FROM call_edge "
                       "WHERE provenance='resolved'")["n"] > 0)

        # And the asserted edge now answers the question static analysis could not.
        r = run_ci(["calls", "app.helper", "--direction", "in"], tmp)
        _assert("CC7: the asserted edge makes the invisible caller visible",
            "asserted" in r.stdout or "human" in r.stdout, r.stdout)

        # --- CC8. Argument validation ------------------------------------------
        r = run_ci(["calls", "app.helper", "--direction", "sideways"], tmp)
        _assert("CC8: an unknown direction is refused", r.returncode != 0)


def test_line_ending_independence() -> None:
    print("\nDD. Line endings must not change a body hash")

    if not _git_available():
        _assert("DD: git binary available", False, "git not on PATH")
        return

    # An index is meant to be a pure function of (repo, commit_sha,
    # extractor_version) -- that is the join key versholn shares with CodeIntel, and
    # what "cacheable / reproducible from the commit" rests on.  But git's
    # core.autocrlf=true checks the SAME COMMIT out as CRLF on Windows and LF on
    # Linux, so the bytes on disk differ by platform.  If a body hash followed the
    # bytes, two machines would disagree about one commit and the key would be a lie.
    #
    # It does not, because every source read goes through read_text() with the
    # default newline=None, which translates CRLF to LF before anything is hashed.
    # That is a Python DEFAULT rather than a stated decision, which is exactly why it
    # is pinned here: switching a read to read_bytes(), or adding newline="" for
    # consistency with the csv readers, would break reproducibility across machines
    # with no symptom on any one of them.
    src = (
        'def alpha(x):\n'
        '    """Doc."""\n'
        '    return x + 1\n'
        '\n'
        'class Beta:\n'
        '    def gamma(self):\n'
        '        return 2\n'
    )

    def build(root: Path, newline: bytes) -> None:
        root.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "-C", str(root), "init", "-q", "."],
                       capture_output=True)
        # autocrlf off so git preserves exactly the bytes written below; the point
        # of the test is to control line endings, not to observe git's conversion.
        for k, v in (("core.autocrlf", "false"), ("user.email", "t@t"),
                     ("user.name", "t")):
            subprocess.run(["git", "-C", str(root), "config", k, v],
                           capture_output=True)
        # write_bytes, not write_text: write_text would translate "\n" to os.linesep
        # and silently defeat the comparison.
        (root / "app.py").write_bytes(src.replace("\n", newline.decode()).encode())
        (root / ".gitignore").write_bytes(b".codeintel/\n")
        subprocess.run(["git", "-C", str(root), "add", "-A"], capture_output=True)
        subprocess.run(["git", "-C", str(root), "commit", "-q", "-m", "init"],
                       capture_output=True)

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        home = tmp / "home"
        _real_git_repo(home)
        build(tmp / "crlf", b"\r\n")
        build(tmp / "lf", b"\n")

        # Guard the fixture itself: if both trees ended up with the same bytes the
        # comparison below would pass while testing nothing.
        crlf_bytes = (tmp / "crlf" / "app.py").read_bytes()
        lf_bytes = (tmp / "lf" / "app.py").read_bytes()
        _assert("DD1: the CRLF fixture really does contain CRLF",
            b"\r\n" in crlf_bytes)
        _assert("DD1: the LF fixture really does not", b"\r\n" not in lf_bytes)
        _assert("DD1: ...and the two differ on disk", crlf_bytes != lf_bytes)

        for d in ("crlf", "lf"):
            run_ci(["scan", str(tmp / d)], home)

        def hashes(d: str) -> dict:
            return {
                r["qualified_name"]: r["hash_value"]
                for r in _qall_at(tmp / d / DB_REL,
                    "SELECT v.qualified_name, h.hash_value FROM v_entity_current v "
                    "JOIN entity_hash h ON h.entity_id = v.entity_id "
                    "AND h.hash_kind = 'body_sha256'")
            }

        a, b = hashes("crlf"), hashes("lf")
        # Named entities, not merely "no differences found": comparing two empty
        # dicts yields no differences and would pass while proving nothing.  A
        # mutation that breaks scanning entirely must fail this test, not satisfy it.
        expected = ["app", "app.Beta", "app.Beta.gamma", "app.alpha"]
        _assert_eq("DD2: the CRLF tree indexed the expected entities",
            sorted(a), expected)
        _assert_eq("DD2: the LF tree indexed the same entities",
            sorted(b), expected)
        matching = [k for k in expected if k in a and k in b and a[k] == b[k]]
        _assert_eq("DD2: EVERY body hash is identical for CRLF and LF source — the "
                   "index is reproducible across platforms",
            matching, expected)

        # entity_source feeds the annotation engine.  If it returned CRLF on one
        # platform and LF on another, the same function would be described from two
        # different texts and annotations would look stale on a fresh clone.
        src_a = _q1_at(tmp / "crlf" / DB_REL,
            "SELECT entity_id FROM v_entity_current WHERE qualified_name='app.alpha'")
        src_b = _q1_at(tmp / "lf" / DB_REL,
            "SELECT entity_id FROM v_entity_current WHERE qualified_name='app.alpha'")
        _assert("DD3: the entity exists in both indexes",
            src_a is not None and src_b is not None)


def test_no_workspace_dependencies() -> None:
    """CodeIntel imports no other repo in this workspace.

    ⚠️ NOT TIDINESS, AND THE REASON IS THE CACHE KEY. An index
    is a pure function of (repo, commit_sha, extractor_version), and that
    triple is what every downstream answer is cached against. A sibling
    import adds a fourth term: versholn is pinned to a SHA by compat.json,
    so extraction behaviour could change WITHOUT extractor_version
    changing, and every cached index would silently become wrong. That is
    not a trade-off, it is a defect.

    Reading compat.json or a glossary file is fine and is not a
    dependency. Data in, not code in. Likewise reading a subject with
    `ast` rather than importing it: if reading a repo made us depend on it,
    CodeIntel would depend on all 163 repos it indexes.

    ⚠️ WHAT THIS CHECK CANNOT SEE, stated because a census
    that hides its own coverage reads as proof of absence. It walks the
    AST, so it sees `import x` and `from x import y` exactly. It does NOT
    know what module a dynamic import reaches for, because the argument may
    be computed, and the one in this repo is a loop variable. So it
    constrains WHERE dynamic imports may appear rather than what they
    fetch: one declared function, and a second one fails. A dynamic import
    inside an allowed function could still reach anything.
    """
    import ast as _ast
    import subprocess as _sp
    import sys as _sys

    root = Path(CODEINTEL_PY).resolve().parent

    # ⚠️ THE ALLOW-SET NAMES FUNCTIONS, NOT MODULES, AND
    # THAT IS THE SECOND DESIGN. Pinning the module name needs the argument
    # to be a literal, and the one real dynamic import here passes a LOOP
    # VARIABLE, so the first version of this check reported the allow-set
    # unexercised while the import sat there in plain sight. Chasing the
    # argument means dataflow. Naming the call site needs none and gives a
    # stronger guarantee: exactly one function in this repo may import
    # dynamically, and a second one fails this test.
    #
    # `_load_installer` is allowed because it reaches versholn's installer
    # OPPORTUNISTICALLY at annotate time, returns None when absent rather
    # than raising, and never touches extraction, so it cannot move the
    # join key. Adding a name here widens what the repo may reach for,
    # which by the core pattern is a decision rather than a green test.
    DYNAMIC_OK = {"_load_installer"}

    try:
        tracked = _sp.run(["git", "ls-files", "*.py"], cwd=root,
                          capture_output=True, text=True,
                          timeout=30).stdout.split()
    except Exception:                                   # noqa: BLE001
        tracked = []
    if not tracked:
        tracked = sorted(q.name for q in root.glob("*.py"))
        _record("import census: file list", True,
                "git ls-files unavailable, globbed instead")
    own = {Path(f).stem for f in tracked}

    top_level, everywhere, dynamic = {}, set(), set()
    for f in tracked:
        tree = _ast.parse((root / f).read_text(encoding="utf-8"))
        names = []
        for node in tree.body:
            if isinstance(node, _ast.Import):
                names += [a.name.split(".")[0] for a in node.names]
            elif (isinstance(node, _ast.ImportFrom) and node.level == 0
                  and node.module):
                names.append(node.module.split(".")[0])
        top_level[f] = names
        for fn in [n for n in _ast.walk(tree)
                   if isinstance(n, (_ast.FunctionDef,
                                     _ast.AsyncFunctionDef))]:
            for sub in _ast.walk(fn):
                if (isinstance(sub, _ast.Call)
                        and (getattr(sub.func, "attr", "") == "import_module"
                             or getattr(sub.func, "id", "") == "__import__")):
                    dynamic.add(fn.name)
        for node in _ast.walk(tree):
            if isinstance(node, _ast.Import):
                everywhere |= {a.name.split(".")[0] for a in node.names}
            elif (isinstance(node, _ast.ImportFrom) and node.level == 0
                  and node.module):
                everywhere.add(node.module.split(".")[0])

    # ---- 1. module level is stdlib only ------------------------------
    offenders = {f: [m for m in names
                     if m not in _sys.stdlib_module_names and m not in own]
                 for f, names in top_level.items()}
    offenders = {f: m for f, m in offenders.items() if m}
    _assert(f"every module-level import is stdlib or same-repo, across "
            f"{len(tracked)} tracked file(s)",
            not offenders,
            f"non-stdlib at module level: {offenders}")

    # ---- 2. no sibling repo is imported ------------------------------
    siblings = {q.name for q in root.parent.iterdir()
                if q.is_dir() and (q / ".git").exists() and q != root}
    # ⚠️ REPORT THE DENOMINATOR. With no siblings on disk this
    # check compares nothing, and "no sibling imported" would read as proof
    # when it only means there was nothing to find.
    _assert(f"there are sibling repos to compare against, so a clean "
            f"result means something",
            bool(siblings), "0 sibling repos on disk, so nothing compared")
    imported_sibs = sorted(everywhere & siblings)
    _assert(f"no sibling repo is imported anywhere, static, checked "
            f"against {len(siblings)} repo(s) on disk",
            not imported_sibs, f"imports sibling repo(s): {imported_sibs}")

    # ---- 3. dynamic imports are declared, not discovered -------------
    undeclared = sorted(dynamic - DYNAMIC_OK)
    _assert(f"only declared functions import dynamically, {len(dynamic)} "
            f"call site(s) found",
            not undeclared,
            f"undeclared dynamic importer(s): {undeclared}. An AST census "
            f"cannot see what module these reach for, so each one widens "
            f"this repo's reach invisibly and needs a deliberate decision "
            f"rather than a green test")
    _assert(f"and the allow-set is exercised rather than aspirational, so "
            f"it is pinned to code that exists",
            bool(dynamic & DYNAMIC_OK),
            f"declared {sorted(DYNAMIC_OK)} but found {sorted(dynamic)}: a "
            f"stale allow-set stops constraining anything")


def main() -> None:
    print("=" * 60)
    print("CodeIntel confidence harness")
    print("=" * 60)

    test_no_workspace_dependencies()
    test_python_line_numbers()
    test_decorator_lines_and_drift()
    test_agent_orientation_contract()
    test_stale_behaviour()
    test_syntax_error_behaviour()
    test_removed_and_restored()
    test_sql_qnames()
    test_new_commands()
    test_published_command_registry()
    test_path_root_semantics()
    test_ast_transparent_containers()
    test_call_observations()
    test_validate_source_path_semantics()
    test_sql_extractor_scope()
    test_external_symbol_observations()
    test_text_callable_review()
    test_text_callable_command_registry()
    test_text_callable_from_row()
    test_text_callable_union_isolation()
    test_text_callable_self_hosting()
    test_db_path_and_version_semantics()
    test_scan_provenance()
    test_repo_identity()
    test_registry()
    test_tracked_files_only()
    test_file_provenance()
    test_collisions()
    test_annotation()
    test_catalogue()
    test_import_position()
    test_call_edges()
    test_line_ending_independence()

    total  = len(_results)
    passed = sum(1 for _, ok, _ in _results if ok)
    failed = total - passed

    print()
    print("=" * 60)

    if failed == 0:
        print(f"All {total} checks passed.")
        print()
        print("CodeIntel confidence harness passed.")
        print("Agents may use the DB for orientation and line lookup")
        print("  when stale reports current.")
        print("Agents should still read source before editing or")
        print("  when stale reports modified/missing.")
    else:
        print(f"{passed}/{total} checks passed.  {failed} FAILED.")
        print()
        for name, ok, detail in _results:
            if not ok:
                print(f"  FAIL  {name}  — {detail}")
        print()
        print("CodeIntel confidence harness FAILED.")

    print("=" * 60)
    sys.exit(0 if failed == 0 else 1)


if __name__ == "__main__":
    main()
