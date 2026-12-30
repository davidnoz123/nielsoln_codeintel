# AGENTS.project.md — nielsoln_codeintel

## What this repo is

CodeIntel is the method a repo uses to publish what its own code and its own
tests prove about it, so an agent working in another repo can act without
reading source.
It indexes many repos and answers questions across them.

The mission, stated in `subprojects/CODEINTEL_FACTORY.md`, is a software
warehouse: large amounts of software assembled from small, well-tested,
findable components rather than written again each time.
**The problem is findability, not duplication.**
Duplication is the symptom you get after failing to find the original.

---

## ⚠️ THIS REPO HAS NO DEPENDENCY ON ANY OTHER REPO HERE, AND THAT IS LOAD-BEARING

Not a preference.
A dependency on a sibling repo **corrupts the cache key**, which is the
foundation everything else sits on.

An index is a pure function of `(repo, commit_sha, extractor_version)`.
That is the cache key for every downstream answer.
A workspace dependency adds a fourth term: `versholn` is pinned to a SHA by
`compat.json`, so the extractor's behaviour can change **without
`extractor_version` changing**, and every cached index silently becomes wrong.

So:

| | |
|---|---|
| sibling repos | **never imported.** Not `versholn`, not `slate_tools`, not any other |
| module level | **stdlib only**, and keep it short |
| third party | function-local, optional, self-healing, and **never on the default path** |
| `compat.json`, `contract_glossary.json` | read as **files**. Data in, not code in |

The third-party rule preserves the property `FACTORY.md` Q1 calls gold: a
component whose reachable closure is stdlib-only leaves the compatibility space
entirely, with no pins, compatible with every combination forever.
Dependency weight is per-path, so a `torch` reachable only from the vector path
costs the default path nothing.

### ⚠️ PROVIDING A THIRD-PARTY PACKAGE IS BOOTSTRAP'S JOB, NOT THIS REPO'S

An earlier draft of this file said to define `_install_and_import` here and
duplicate versholn's twelve lines, on the grounds that importing versholn
would cost the cache key.
That was wrong twice, and the existing code already had it right.

It was wrong about the cache key, which is about **extraction**.
`anthropic` is reached on the annotate path, which cannot move
`(repo, commit_sha, extractor_version)`, so the rule does not reach it.

And it was wrong about the phase boundary.
`_load_installer()` is the pattern to follow: it tries to import versholn's
installer, returns `None` when unreachable, and the caller then falls back to a
plain import and finally to an error naming exactly how to supply the package.
Its docstring states the principle:

> CodeIntel does NOT hunt for versholn, run pip, or touch `sys.path`: that is
> bootstrap-layer work, and doing it here would invert the phase boundary.

So the rule is **opportunistic, never required**.
Use versholn's chokepoint if it is already importable, because it installs the
`compat.json`-pinned version.
Work without it.
Never add a hard dependency, and never duplicate bootstrap machinery here to
avoid one.

### ⚠️ AND NOTHING LARGE MAY INSTALL ITSELF ON A READ PATH

`AGENTS.base` describes self-healing imports, and its worked example is
`html2text`.
`torch` is a multi-gigabyte download.
An agent that types a search query must not trigger one.

Split by intent: a command whose whole purpose is vectors may install on
demand, because the user asked for vectors.
A read path **refuses with a named remedy** instead.

### A check, not a convention

`test_no_workspace_dependencies` in `codeintel_confidence.py` asserts three
things: every module-level import is stdlib or same-repo, no sibling repo is
imported anywhere, and only declared functions import dynamically.

It reports its own denominator, because with no sibling repos on disk a clean
result would mean nothing was compared rather than nothing was found.

⚠️ And it constrains **where** a dynamic import may appear rather than what it
fetches.
Pinning the module name needs the argument to be a literal, and the real one
here passes a loop variable, so the first version of the check reported its
allow-set unexercised while the import sat in plain sight.
Chasing the argument means dataflow.
Naming the call site needs none and gives a stronger guarantee: exactly one
function may import dynamically, and a second one fails the check.

A convention nobody checks is how a bare `import torch` sat in a function for
months on the one machine where torch happened to be installed.

---

## ⚠️ IT READS A SUBJECT. IT DOES NOT IMPORT ONE

The extractor walks a subject with `ast` and never imports it.

This is deliberate and it is why the tool can index anything.
One subject here is 26,000 lines with COM dependencies; importing it at
index-build time is unaffordable, and importing an arbitrary repo is unsafe.

It also dissolves an apparent cycle.
**Reading a repo as a subject is not depending on it.**
If it were, CodeIntel would depend on all 163 repos it indexes.
A consumer repo importing CodeIntel is the opposite direction and is the normal,
intended edge.

---

## Two layers, and only one of them is a cache

| Layer | Contents | Reconstructible? |
|---|---|---|
| **derived cache** | everything a scan extracts: entities, locations, hashes, call and symbol observations, extracted docstrings, witnessed claims | **yes**, a rescan reproduces it |
| **system of record** | AI-generated descriptions kept deliberately out of source, human corrections to them, approvals, asserted call edges | **no**, it exists nowhere else |

Wherever a note reasons "the DB is a derived cache, so losing it only costs a
rescan", that is scoped to the first layer.
For the second it is false, and the canonical dump is not insurance but the only
backup.

---

## ⚠️ THE CORE PATTERN — LOCKED

Direction of travel decides who may act.
It is not about *who* supplies a fact.

| Operation | Effect | Who may do it |
|---|---|---|
| add an edge, add a claim | *widens* the set | anyone. Static analysis, AI, runtime trace, human. No gate. The worst outcome is excess caution |
| resolve a call site, prune, promote a claim to a higher tier | *narrows* the set | **proposal only.** Requires human acceptance, or must be marked so every answer depending on it declares its own reduced soundness |

This fell out independently in three places: descriptions, reachability and
claim tiers.
It is the core pattern of the system, not a local precaution.

A consequence worth stating, because it is easy to get backwards: `witnessed` is
a narrowing, so it is **only ever assigned mechanically from a passing
assertion**, never inferred and never AI-assigned.
Detecting that a check is vacuous is a widening, so it needs no gate.

---

## Emit; never refactor

CodeIntel supplies evidence and emits exports.
It **never mutates a source repo**.
`FACTORY.md` Q1 settles this: reuse is by dependency during development and by
extraction at build time, and repo B is never carved up.

---

## The design documents are the authority, and they predate most sessions

Read them before redesigning anything.
Three documents in `subprojects/`, and between them they hold the mission, the
reachability keystone, the behavioural hash, the join key, the versholn boundary
and a set of questions already resolved:

| Document | Holds |
|---|---|
| `CODEINTEL_FACTORY.md` | the mission, tiers of text and trust, reachability, the core pattern, the behavioural hash, Q1 to Q9 |
| `CODEINTEL_AGENT_CONTRACT.md` | what agents may trust, what they must not, collisions, annotations, the catalogue |
| `CODEINTEL_VERSHOLN.md` | the versholn boundary, the join key, the two layers |

### Superseding an idea in them takes one of four verbs, not one

A document this old accumulates decisions that later turn out scoped rather than
wrong, and flattening them all to "deprecated" throws away the reasoning, which
is the expensive part.

| Verb | Means |
|---|---|
| `RESOLVED (measured)` | answered, and answered by measurement, which outranks a reasoned supersession |
| `SCOPED` | still true, but in a narrower domain than it claimed |
| `EXTENDED` | joined by an orthogonal axis rather than replaced |
| `SUPERSEDED` | no longer what we do |

Two rules about placement.
Record what the old idea got **right**, because a rule that selected a wrong
candidate for good reasons will select another one.
And put the note where someone looks for the **old** idea, never in a separate
changelog: a supersession nobody can reach is a deletion.

---

## ⚠️ `EXTRACTOR_VERSION` is a deliberate exception to the version rule

`AGENTS.base` says never embed version strings and always derive at runtime via
versholn.
`EXTRACTOR_VERSION` is hardcoded and managed by hand, on purpose.

Extraction behaviour changes independently of the repo's git state, and the join
key is worthless if it moves every time the commit count does.
It is a fourth version and it exists because the other three answer a different
question.
This is recorded here because it reads as a rule violation to anyone who checks.

---

## Two front doors, one engine

| Door | For | Shape |
|---|---|---|
| the CLI | humans, CI, build steps | `scan` and friends |
| `codeintel_<repo>.py` | agents | `python -c "import codeintel_<repo> as ci; ..."` |

The shim is a resolver with **zero logic**: it finds the engine and re-exports
the surface.
Its header is the only text many agents read, and the stopping rule lives there.

Keep both.
Do not let the shim reimplement anything, and do not let it mirror the CLI
command-for-command: what it exposes is a design statement about the intended
surface.

### ⚠️ A CLI surface is invisible to this tool's own extractor

`argparse` subcommands are not entities.
Functions are.
So the `python -c` door is what lets the engine document its own API, and a
capability reachable only through `argparse` cannot be described by the thing
whose job is describing capabilities.

---

## Branch state

`AGENTS.base` requires a `<major>.<minor>` release branch for the virtual-tag
system, and never `main`.
It also requires HEAD to match the upstream tip before a version string is
relied on, because the patch number counts first-parent commits on the branch.

This repo is on `0.1` and `origin/0.1` exists, so both are reachable here.

⚠️ CORRECTED 31 December 2026, and the paragraph that stood here was
right to warn.
It said the repo was on `codeintel-paths-versions-provenance`, which matches
neither pattern, and that versioning therefore did not work here.
Both halves were true when they were written.
The branch half was settled on 30 October 2026 by `82a0c72`, which created
`0.1` at that branch's tip, and the warning then went stale while carrying on
instructing every agent that read it.
The old branch is still present and still points at `82a0c72`, so it is fully
contained in `0.1` and holds nothing of its own.

⚠️ `main` is at `02f084e` from 6 July 2026 and is MEANT to be behind.
A release branch is merged into `main` when a release is ready, so a stale
`main` is the normal state here rather than something to repair.

---

## Testing

The suite must run from **here**.

An engine whose tests live inside one of its consumers is the one genuine cycle
in this design: the consumer then cannot be indexed without the engine's tests
running, and the engine cannot be trusted without the consumer present.

### It must be its own first subject

If CodeIntel cannot describe itself through its own surface, it cannot describe
anything.

This is a test that has already failed once and found a real defect.
Indexing the engine produced entities and **zero** witnessed claims, because the
assertion name was hardcoded to one repo's habit while the engine used its own.
A second subject that happened to share the habit would have passed by
coincidence and shown nothing.

So the honest check is not "does it work on another repo" but "does it work on
the repo whose conventions differ most".
