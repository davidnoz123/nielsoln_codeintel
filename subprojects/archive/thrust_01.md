> **ARCHIVED — COMPLETED.**
>
> This is the original specification for items 1–3 (truthful version reporting,
> `validate-source` repository/branch scoping, and repository-local database-path
> selection), together with its regression tests.
>
> **Implemented in commit `0592f4d`** ("Fix DB path, schema-version and repo/branch
> bugs; record scan provenance"). The regression tests it asked for live in the
> confidence harness (`codeintel_confidence.py`); the database-path rules it fixed
> are described in the agent contract (`CODEINTEL_AGENT_CONTRACT.md` §9a) and the
> repo-identity work it began is carried forward in `CODEINTEL_VERSHOLN.md`.
>
> The trailing note ("before proceeding to items 4–6…") is superseded: the roadmap
> now lives in `CODEINTEL_VERSHOLN.md` §8, and item 4 (`collisions`) shipped in
> commit `81b1a38`. Kept for provenance; not a live work item.

---

Yes—please fix items 1–3 first, but keep the patch narrowly scoped and preserve all existing behaviour unless that behaviour is the bug being corrected.

The intended storage model is:

* each repository normally owns its own `.codeintel/codeintel.sqlite`;
* the union-query layer opens several repository-local databases for cross-repository queries;
* `--db_path` is an explicit override for tests, migrations, automation, or unusual layouts, not an invitation to consolidate repositories into one shared database.

Please implement the following.

## 1. Make version reporting truthful

Do not merely change every version string to the highest migration version.

Distinguish clearly between:

1. the CodeIntel program/scanner version;
2. the embedded base-schema version;
3. the effective database schema version represented by applied migrations.

Prefer deriving the effective schema version from the migration ledger rather than maintaining another manually synchronized constant.

Update `status` so it reports these values accurately, and update the module docstring so it does not contradict the implementation.

Please decide and document what should happen when:

* there is no migration ledger;
* migrations are registered but pending;
* a migration has failed;
* the database contains applied migrations newer than the running scanner understands.

## 2. Fix `validate-source` repository and branch selection

`validate-source` must not locate a source file using only its relative `file_path`.

Resolve the source path to its repository root and branch, then find the corresponding `git_repo`, `git_branch`, and `source_file` rows.

The lookup should effectively be scoped by:

* repository root;
* branch name;
* repository-relative file path.

Do not silently select the first matching row.

Return a clear error when:

* the repository is not represented in the selected database;
* the branch is not represented;
* the file has not been scanned on that branch;
* the lookup is unexpectedly ambiguous.

This fix should remain correct even when one database contains historical or test data for more than one repository or branch.

## 3. Make repository-local database selection consistent

The normal default for a scan should be the database beneath the detected repository root of the scan target:

`<repo-root>/.codeintel/codeintel.sqlite`

It should not depend on the caller’s current working directory.

For example:

`python codeintel.py scan /projects/repo-a`

should use:

`/projects/repo-a/.codeintel/codeintel.sqlite`

even when the command is launched from another directory.

When `--db_path` is explicitly supplied, use that path exactly.

For example:

`python codeintel.py scan /projects/repo-a --db_path /tmp/repo-a-test.sqlite`

should use only `/tmp/repo-a-test.sqlite`.

Please propagate database selection consistently through `scan` and any other commands that still bypass `_resolve_db_path()` or call `_open_db()` with an implicit fixed default.

The implementation should preserve the one-database-per-repository architecture. Do not change `scan` to write all repositories into a central database. The existing union connection remains the mechanism for querying multiple repository databases together.

It may be useful to separate the concepts explicitly:

* resolve the repository-local default database for commands that have a source or repository target;
* resolve the current-directory default only for database-only commands that have no repository target, if that behaviour is still required;
* honour an explicit `db_path` in all cases.

Please avoid making path behaviour depend accidentally on where `codeintel.py` itself is installed.

## Regression tests

Add tests that fail on the current implementation and pass after the fix.

At minimum, cover:

1. `status` reports the scanner version, embedded schema version, and effective applied migration version truthfully.

2. Pending and failed migrations are represented accurately by `status`.

3. Two repositories containing the same relative path, such as `utils.py`, do not confuse `validate-source`.

4. Two branches of the same repository containing the same relative path do not confuse `validate-source`.

5. Running:

   `python codeintel.py scan /path/to/repo`

   from outside that repository creates or updates:

   `/path/to/repo/.codeintel/codeintel.sqlite`

   and does not create `.codeintel/codeintel.sqlite` beneath the caller’s working directory.

6. Running:

   `python codeintel.py scan /path/to/repo --db_path /tmp/custom.sqlite`

   creates and uses only `/tmp/custom.sqlite`.

7. Commands using a custom path do not accidentally create or mutate either:

   * the repository-local default database; or
   * the current-working-directory default database.

8. Two separately scanned repository-local databases can still be opened together by `CodeIntelDbUnionConnection`, confirming that the changes preserve the union-query model.

Please run both existing test suites plus the new regression tests.

Before proceeding to items 4–6, show me:

* a concise explanation of the final database-path rules;
* the code diff;
* the new tests;
* all test results;
* any compatibility changes visible to existing command-line users.
