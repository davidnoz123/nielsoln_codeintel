@AGENTS.md

⚠️ BEFORE ADDING ANY IMPORT: THIS REPO DEPENDS ON NO OTHER REPO HERE, AND
THAT IS NOT A PREFERENCE. An index is a pure function of
`(repo, commit_sha, extractor_version)`, which is the cache key for every
answer downstream. A sibling import adds a fourth term, because `versholn`
is pinned to a SHA by `compat.json`, so the extractor's behaviour can change
WITHOUT `extractor_version` changing and every cached index silently becomes
wrong.

The scope of that rule is EXTRACTION, which is what the cache key covers.
Providing a third-party package on the annotate path is bootstrap's job, so
`_load_installer()` is the pattern: try versholn's installer, return None if
it is unreachable, fall back to a plain import, then to an error naming how
to supply it. Opportunistic, never required, and never duplicated here to
avoid a dependency.

The rule, the read-path exception (nothing multi-gigabyte may install itself
because somebody typed a query) and `test_no_workspace_dependencies`, which
enforces all of it and states what it cannot see, are under "THIS REPO HAS
NO DEPENDENCY ON ANY OTHER REPO HERE" in `AGENTS.project.md`.

The design documents in `subprojects/` predate most sessions and several
questions in them are already resolved. Read them before redesigning
anything, and supersede an idea with one of the four verbs rather than
deleting it.
