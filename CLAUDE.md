@AGENTS.md

⚠️ BEFORE ADDING ANY IMPORT: THIS REPO DEPENDS ON NO OTHER REPO HERE, AND
THAT IS NOT A PREFERENCE. An index is a pure function of
`(repo, commit_sha, extractor_version)`, which is the cache key for every
answer downstream. A sibling import adds a fourth term, because `versholn`
is pinned to a SHA by `compat.json`, so the extractor's behaviour can change
WITHOUT `extractor_version` changing and every cached index silently becomes
wrong.

So `_install_and_import` is defined HERE rather than taken from versholn,
which has a perfectly good one. Duplicating twelve lines is the price of the
cache key. The rule, the third-party read-path exception (`torch` must never
auto-install when somebody types a query) and the sim that enforces all of
it are under "THIS REPO HAS NO DEPENDENCY ON ANY OTHER REPO HERE" in
`AGENTS.project.md`.

The design documents in `subprojects/` predate most sessions and several
questions in them are already resolved. Read them before redesigning
anything, and supersede an idea with one of the four verbs rather than
deleting it.
