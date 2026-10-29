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

### ⚠️ `_install_and_import` is defined HERE, not imported from versholn

versholn has one and it is tempting.
Using it would be the first workspace dependency, acquired for twelve lines of
convenience, and it would cost the cache key.
Duplicate the twelve lines.

The two copies may legitimately diverge and neither needs to track the other:
versholn's serves bootstrap inside the constellation and can honour `compat.json`
pins, and this one serves one optional local path with no constellation to pin
against.
What this copy must never do is pretend to honour constellation pins.

### ⚠️ AND IT MUST NOT AUTO-INSTALL ON A READ PATH

`AGENTS.base` describes `_install_and_import` as self-healing, and its worked
example is `html2text`.
`torch` is a multi-gigabyte download.
An agent that types a search query must not trigger one.

Split by intent: a command whose whole purpose is vectors self-heals, because
the user asked for vectors.
A read path **refuses with a named remedy** instead.

### A check, not a convention

There is a sim asserting that every module-level import is stdlib and that no
sibling repo name appears anywhere in the import set.
It is three lines of `ast` and it defends the one property the cache model rests
on.
A convention nobody checks is how `import torch` sat bare in a function for
months on a machine where torch happened to be installed.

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

⚠️ This repo is currently on `codeintel-paths-versions-provenance`, which
matches neither pattern, so versioning does not work here yet.
It also carries commits that are not on any remote.
Settle both before relying on a version string from this repo.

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
