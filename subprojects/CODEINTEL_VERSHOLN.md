# CodeIntel × versholn — boundary, join key, and roadmap

Status: living design note.  Records decisions already settled so they are not
re-litigated, and the ordered work that follows from them.

Companion documents:
- `CODEINTEL_AGENT_CONTRACT.md` — what agents may and may not trust.
- `CODEINTEL_FACTORY.md` — *what this is all for*: the software-warehouse mission,
  the reachability model, the behavioural hash, and the still-open design questions.
  This document (boundary, join key, roadmap) is the *how*; that one is the *why*.
- `versholn/VERSHOLN.md` — versholn's own documentation.

---

## 1. The two tools, in one sentence each

**versholn** owns *which code* — it pins every repo in the constellation to a
commit SHA and every PyPI package to a version (`compat.json`), clones them, and
puts them on the path.

**CodeIntel** owns *what is in that code* — it extracts entities, hashes them,
tracks freshness, and answers questions across the constellation.

`compat.json` is the **join key** between them.

---

## 2. The boundary is PHASE, not concern

This is the load-bearing decision.  versholn is not "the git tool" and CodeIntel
"the AST tool" — the line runs somewhere else.

versholn is really two libraries that grew into one file:

| Half | Contents | Runs when | May depend on |
|---|---|---|---|
| **Bootstrap runtime** | `bootstrap`, `importx`, `install_and_import`, `_clone_at_sha`, `_pip_install_from_compat`, `_prepend_path`, `_git`, `load_repo`, `version_info` | Before anything else exists.  Container start. | **stdlib only.**  Nothing. |
| **Offline tooling** | `check_imports`, `verify`, `check_ide_paths`, `doctor`, `setup`, `find_combos`, `latest_release_branch`, `branch_for_sha`, `checkout_branch`, `align_workspace` | On a dev box or in CI, against a workspace that already exists. | Anything, including CodeIntel. |

**CodeIntel must never become a bootstrap dependency.**  The bootstrap runtime is
what *puts CodeIntel on the path*; if it imported CodeIntel, nothing could boot.
Cutting by concern instead of by phase produces exactly that cycle.

Every crossover between the two tools lives in the **offline** half.  That is not
a coincidence — those are the parts that drifted out of versholn's actual job.
They are weeds (versholn predates CodeIntel), and the direction of travel is
one-way:

> **CodeIntel absorbs.  versholn sheds.  Nothing in CodeIntel is built to
> accommodate a versholn weed.**

When CodeIntel grows a capability, the versholn copy is **deleted**, not kept in
sync.

### Known weeds, to be removed as CodeIntel absorbs them

> ### SCOPED 2 Nov 2026: absorption reaches the OFFLINE half only
>
> The rule above is right and its reach was never stated. Applied to the
> bootstrap half it contradicts the constraint two sections earlier, that
> CodeIntel must never become a bootstrap dependency, because absorption
> creates exactly the cycle the phase boundary forbids.
>
> ⚠️ WHICH IS WHY `load_repo` APPEARS IN BOTH TABLES. It is
> not an open question about one function: it sits in the bootstrap half,
> so its row in this table is a category error. Bootstrap needs a repo's
> branch, SHA and dirty state to decide whether to clone or skip, and
> CodeIntel cannot supply that to it at any price.
>
> **The test for every weed: is it in the bootstrap half? Then it cannot be
> absorbed.** Audited:
>
> | Weed | Verdict |
> |---|---|
> | `check_imports` | absorbable. An offline lint that becomes a SQL query over the index |
> | `_stdlib_modules()` | absorbable. It serves `check_imports` |
> | `_git` / `load_repo` plumbing | **withdrawn from this table.** Bootstrap half |
> | hand-toggled `main()` | moot. TextCallable is gone and `PUBLISHED_COMMANDS` already is a command table |
>
> So both repos keep their own git plumbing, deliberately. CodeIntel has a
> full set already and does not use versholn's; they are different queries
> over the same tool for different phases, neither may depend on the other,
> and both are stdlib-only, so the duplication costs nothing and cannot
> drift in a way that matters. Declining a dependency is not absorbing a
> weed, which is the same conclusion `_install_and_import` reached.
>
> Measured while deciding: `load_repo` has ONE caller outside versholn and
> `version_info()` has one. The suspicion that `load_repo` was a
> widely-used runtime API, which would have made it obviously unabsorbable,
> turned out to be false. It is unabsorbable for the structural reason
> instead.

| versholn | Replaced by |
|---|---|
| `check_imports` — re-walks every `.py` with `ast` to find module-level imports | CodeIntel import observations (it already records *function-local* imports; it needs the module-level position).  The lint becomes a SQL query. |
| `_stdlib_modules()` | CodeIntel |
| `_git` / `load_repo` git plumbing | CodeIntel's `_find_git_root` / repo introspection |
| Hand-toggled `main()` (`# Toggle OPERATION in main() before each run`) | TextCallable (see §6) |

---

## 3. The join key: `(repo, commit_sha, extractor_version)`

A CodeIntel index for a repo is a **pure function** of:

- the repo's source at a given **commit SHA**, and
- the **extraction behaviour** of the scanner that built it.

That triple is the cache key for everything downstream.  It is why CodeIntel must
record the commit SHA it indexed — not merely the branch name, which it does
today.

### `EXTRACTOR_VERSION` — a fourth version, deliberately

We already separate three versions (see `CODEINTEL_AGENT_CONTRACT.md` §9b):
scanner, base schema, effective schema.  Caching needs a fourth:

**`EXTRACTOR_VERSION` is bumped only when extraction *output* changes.**

`SCANNER_VERSION` is too coarse to be a cache key — a CLI flag or a docstring fix
would invalidate the entire global cache for no reason.  A change to the AST walk
must invalidate it; a change to help text must not.

### Cacheability: only clean trees

A scan of a **dirty working tree** is not reproducible from a commit SHA.  Such an
index is perfectly valid locally, but it **must never be published** to a shared
cache — its key would be a lie.  CodeIntel therefore records, per scan:

- `commit_sha` — HEAD at scan time (`''` when not a git repo)
- `working_tree_dirty` — whether the tree had uncommitted changes
- `extractor_version` — the extraction behaviour that produced these facts

### The database is TWO layers, and only one of them is a cache

Several decisions below (S5, S6, S11, and the §4 schema-break timing) were written
when the index was a **pure derived cache** — lose it, rescan, get it back
byte-for-byte.  That is no longer the whole story, and `CODEINTEL_FACTORY.md` §2
works it out in full.  The index now has two layers:

| Layer | Contents | Reconstructible? |
|---|---|---|
| **derived cache** | everything a scan extracts: entities, locations, hashes, call/symbol observations, extracted docstrings | **yes** — rescan reproduces it bit-for-bit |
| **system of record** | AI-generated descriptions kept deliberately *out* of source; human *corrections* to them; human/AI **asserted call edges**. TextCallable approvals were here until 2 Nov 2026; dropping them SHRANK this layer, which is the direction that makes the cache-key argument cleaner (see §6) | **no**: it exists nowhere else, and no rescan or model run reproduces it |

Wherever a decision here reasons "the DB is a derived cache, so losing it only
costs a rescan", read that as scoped to the **first layer**.  For the second layer
it is false: those records are irreplaceable, and the canonical dump (§4) is not
insurance but their **only backup**.  This is single-user, so the dump carries
approvals and curated data freely — no trust boundary to defend (`FACTORY.md` §2–3).

Note this *strengthens*, not weakens, the §4 argument for taking the schema break
now: the window in which the DB is cheap to restructure is closing precisely
because the authoritative layer is starting to fill.

---

### 3a. Line endings do not affect the key — verified, and now pinned

The join key claims an index is a pure function of `(repo, commit_sha,
extractor_version)`.  git's `core.autocrlf=true` — set on this machine, and the
Windows default — checks the **same commit** out as CRLF on Windows and LF on Linux,
so the bytes on disk differ by platform.  If a body hash followed the bytes, two
machines would disagree about one commit and the key would be false.

**Measured: they do not differ.**  Identical CRLF and LF sources produce identical
`body_sha256` for every entity.  The protection is layered, and unevenly:

* **functions and classes** are safe structurally — their `body_text` is rebuilt with
  `splitlines()` + `"\n".join(...)`, which discards the original endings;
* **the module entity is not.**  It stores the raw read, so it is kept
  platform-independent *only* by `read_text()`'s default `newline=None`, which
  translates CRLF to LF on the way in.  That is a Python default, not a stated
  decision.

A mutation to `read_bytes().decode()` breaks exactly the module entity's hash and
nothing else — which is how the asymmetry was found.  Harness suite **DD** pins it,
and the reliance is commented at the module record itself.  Anyone "tidying" that
read would otherwise break cross-machine reproducibility with no symptom on either
machine alone.

## 4. Distribution: reconstruct, don't rebuild

Goal: a fresh clone (or a container) should obtain its index by **download**, not
by scanning source.  At ~163 repos, cold-start scanning is not viable.

### Ship the text dump, never the binary

The transported artefact is a **canonical SQL/text dump**, not the `.sqlite`
file.

- Binary SQLite files diff and compress badly (page churn), and carry their
  schema version inside them — a fragment built by a different scanner is a
  landmine.
- A text dump is line-oriented, rsyncs and compresses well, and the **receiving
  end rebuilds with its own scanner at its own schema version**.  The SQLite file
  becomes a purely local cache and never a transport format.

### The dump MUST be canonical, or deltas are worthless

**Locked design constraint.**  A dump only rsyncs well if its content is stable
across rescans.  Today's autoincrement surrogate IDs are not: a rescan can
renumber every entity, so the whole dump churns even when the source did not
change, and you re-sync the world every time.

Therefore:

1. **Ordered by natural keys** — `(repo, branch, file_path, qualified_name)` —
   never by surrogate ID.
2. **Content-derived IDs, not autoincrement.**  An entity's ID must be a function
   of its identity, so that identical input yields a byte-identical dump.  The
   *function* is now decided: the **behavioural hash** (`FACTORY.md` §6.1) — a
   Merkle hash over the normalised AST and the hashes of a function's callees — **is**
   the content-derived ID.  Identity by behaviour, not by autoincrement.  (This is
   why the schema break waits for the call graph: the ID depends on it.)

This is a schema break.  It is taken **now** rather than later because the
authoritative layer of the database (`§3`, two layers) is still nearly empty — this
is the cheapest it will ever be, and the window is closing as generated and curated
semantics accumulate.  It touches every foreign key, so it is scheduled with the
dump work (§8, roadmap step 5), not before.

### Fragment granularity

The natural unit is **per-file**, keyed by file content hash — which composes
directly with the per-file hashing CodeIntel already does:

- a repo where 3 files changed reuses the cached fragments for the rest;
- an identical vendored file appearing in several repos shares **one** fragment
  globally.

---

## 5. The registry: read `compat.json`, do not invent a second one

CodeIntel needs to know the constellation to answer cross-repo questions.
`compat.json` already enumerates it (repo URL → pinned SHA, plus pip pins).

**Do not build a second registry.**

Open question, resolved by decision: versholn fetches `compat.json` over HTTP at
bootstrap.  CodeIntel runs offline and **must not do network I/O**.  It therefore
locates the compat record as a **local file**, via an explicit path argument or
environment variable, with a conventional fallback location.  Fetching is
versholn's job; reading is CodeIntel's.

Note: the registry is git-repo-keyed.  Non-git scans (which CodeIntel supports)
have no place in it and are simply absent — that is correct, not a gap.

---

## 6. TextCallable, and why versholn is its first customer

> ### SUPERSEDED 2 Nov 2026: the machinery is gone, the job is re-homed
>
> Measured before removing it: **414 candidates across 10 repos and 0
> approvals**, 0 review rows. Built, shipped, and never exercised once.
>
> The thesis below was not wrong. Its three jobs were each answered better
> elsewhere, and the zero is explained by the ordering: the registry was
> built before anything existed to invoke it.
>
> | Job | Where it went |
> |---|---|
> | discovery | the index. It describes 131 entities against this registry's hand-approved subset, with tiers, witnesses, refusal paths and an executed example |
> | export control | a tuple in code, reviewable in a diff. `codeintel_<repo>.py` already does exactly this, with a comment saying why it is listed rather than discovered |
> | the approval gate | **MCP's own `readOnlyHint` and `destructiveHint`**, so the client asks the human. The gate was never the missing piece; an invoker was |
>
> ⚠️ AND THE ONE PART THAT SURVIVED IT WAS THE PART NOBODY
> NAMED. `_check_signature_textish` is now
> `check_signature_representable`: the same analysis, asking whether a
> signature can cross a boundary, because JSON Schema admits the same
> scalars and refuses the same shapes as command-line text. Three-valued,
> and the third value is the point.
>
> What replaces the thesis: a repo marks a function `@exports(effect=...)`,
> read statically from the AST and never executed, and codeintel CHECKS it
> for suitability and EMITS the manifest. That keeps Q1's rule, emit and
> never refactor, and the manifest cannot drift from the code because it is
> derived from the index rather than hand-written.
>
> The hand-toggled `main()` in the table above therefore has nothing
> replacing it yet. An ordinary command table is enough and it is what
> PUBLISHED_COMMANDS already is.

TextCallable's thesis: **any function whose signature can cross a text boundary
is already a CLI command and an MCP tool** — no decorator, no registration, no
manifest.  The `textish` analysis is the static gate; the body/signature hashes
are the freshness gate (a signature change makes an agent's *call* wrong; a body
change means the call still type-checks but the function may now do something
else — hence both).

versholn is the ideal first customer, and proves the thesis on real code rather
than a fixture:

- Its offline functions are **already textish** — `doctor(repo_root: str | None)
  -> list`, `check_imports(repo_root: str | None) -> list`, `verify(...)`,
  `setup(..., pat: str | None)`.  String-ish arguments, JSON-representable returns.
- It **has no CLI framework** — you currently hand-edit `main()` to choose an
  operation.  TextCallable gives it one for free, without touching its source.

### Two things that must be fixed before this scales

1. **Repo-qualified naming.**  `_try_invoke_text_callable` resolves an approved
   callable by **bare function name in this module's `globals()`**.  With many
   repos, two `run()`s collide and the *wrong code executes*.  The bootstrap
   qnames are likewise hardcoded as `codeintel.*`, which only resolves when
   `codeintel.py` sits exactly at a repo root.  Both are the same bug: a flat
   namespace over a polyrepo world.
2. **Callable ≠ safe.**  `textish` proves a function *can* be called; it proves
   nothing about whether it *should* be.  `def rm_tree(path: str) -> str` is
   perfectly textish.  Per-function approval will not survive thousands of
   candidates — the review queue becomes a rubber stamp.  Approve **coarsely**
   (repo/module), warn **finely**: derive a factual risk tier from
   `symbol_observation` (does this function reach `subprocess`, `os`, `shutil`,
   `requests`, `open`?).  That is a checkable observation, not purity analysis —
   which is undecidable and must not be attempted.

**Discovery is not authorisation.**  The index says a tool exists and how to call
it.  It must never be the thing that says an agent *may* call it.

---

## 7. What versholn already decided — read this before designing anything

`VERSHOLN.md` contains substantial prior design for how this data evolves.  Several
things CodeIntel was about to invent **already exist there**.  Do not build a second
one of any of these.

| Prior art | Where | Consequence for CodeIntel |
|---|---|---|
| **Repos are keyed by git remote URL**, never by short name — "URLs are globally unambiguous"; short names create dual-representation collisions | `VERSHOLN.md:322` | **CodeIntel cannot currently join to `compat.json` at all.**  It identifies a repo by `repo_slug = git_root.name` (a *directory name*) plus a local path.  Neither is a stable global identity.  See §9-A. |
| **`vshn://` + `$ref` indirection** — any value may be replaced by `{"$ref": "vshn://chunks/…"}`, explicitly designed local-first and remote-ready ("a future resolver can fetch from S3, git LFS — zero schema change") | `VERSHOLN.md:125-165` | This **is** the fragment-reference scheme §4 needs.  CodeIntel dump fragments resolve through `vshn://`.  Do not invent a parallel scheme. |
| **"Dirty repos excluded"** from compat promotion | `VERSHOLN.md:42` | Identical to the `tree_state == 'clean'` cacheability rule already implemented in §3, arrived at independently.  The two tools already agree on the invariant. |
| **`versholn.toml`** per-repo manifest: describes graph *shape*; compat provides *versions* | `VERSHOLN.md:603-662` | Its `[deps]` are hand-declared.  CodeIntel records imports, so it could **derive** them.  Opportunity, not conflict — parked (§9-P3). |
| **Compat promotion pipeline** (runs → promotion → compat), deferred "until a second consumer exists" | `VERSHOLN.md:40-44, 480-487` | CodeIntel is plausibly that second consumer.  Parked (§9-P4). |

### Live landmine in versholn's compat handling

`compat.json` **schema 2 is double-booked, and `bootstrap()` never checks the
schema field at all.**

- `VERSHOLN.md:333-369` reserves `schema: 2` for **two** features: `$extends` and
  `pip`, and states "Neither … is implemented yet."
- Reality: **`pip` shipped.**  The live `versholn_db/compat.json` is `"schema": 2`
  with a `pip` section, and `_pip_install_from_compat` implements it.  The doc is
  stale.
- **`$extends` did not ship**, and shares the same slot.  A compat record using
  `$extends` therefore declares `schema: 2`, is consumed happily, and **silently
  inherits nothing**.  No error.
- `bootstrap()` reads `repos` and `pip` and **ignores `schema` entirely**, so a
  `schema: 3` record written by a newer versholn is silently consumed by an older
  one.

This is the **same bug class as CodeIntel's from-the-future database** — a newer
artefact consumed by an older reader with no guard, failing open instead of loud —
which CodeIntel now refuses (§ Agent Contract 9b).  versholn needs the same guard.

Also unresolved: `VERSHOLN.md:367` says `pip` must be installed at **image build
time** ("avoids heavy pip installs during Cloud Build on every deploy"), but
`_pip_install_from_compat` is called from `bootstrap()` — i.e. at **container
startup**, precisely what the doc says to avoid.  See §9-B.

---

## 8. Roadmap

Ordered by dependency.  Each step is useful on its own.

1. ~~**Record scan provenance**~~ — DONE.  `commit_sha`, `tree_state`,
   `extractor_version` on `scan_run`.
2. ~~**Repo identity = git remote URL**~~ — DONE.  `git_repo.remote_url`, normalised
   (ssh/scp/https spellings converge) and **credential-stripped** — versholn injects
   a PAT into clone URLs, and the index is a shared, published artefact.
3. ~~**Read `compat.json` as the repo registry**~~ (§5) — DONE.  `codeintel registry`
   joins the workspace to the compat record by remote URL, and reports each repo as
   in sync / off-pin / not indexed / not cloned / not pinned.
4. ~~**`codeintel collisions`**~~ — DONE.  The first real cross-repo query: qualified
   names and top-level module names appearing in more than one repo.  Directly serves
   versholn, whose flat `sys.path` (`_prepend_path` per repo) means two repos with
   a top-level `utils.py` **silently shadow each other**.  Also a prerequisite for
   repo-qualified TextCallable naming (§6).

   Two things worth knowing about the implementation:

   * It distinguishes **shadowing** from **merging**.  A top-level `utils.py`
     (module) or `pkg/__init__.py` (regular package) claimed twice means the first
     repo on the path wins and the second's code is *unreachable*.  A `tests/`
     directory with no `__init__.py` is a namespace package: both repos' copies
     *merge*.  Reporting both as "collision" without saying which would tell an
     agent that something is wrong but not what would happen.
   * It is the first consumer of `CodeIntelDbUnionConnection`, which was until now
     unwired (§9-Withdrawn).  Every cross-repo query must scope each peer database
     to **one branch** — `v_entity_current` is not branch-scoped, so a database that
     has seen two branches reports the repo colliding with *itself*, and a name that
     lives only on a stale branch is reported as colliding with a live one.  The
     branch scoped to is the one the head scan indexed, so `collisions` and
     `registry` can never disagree about what a peer contains.  Shared by both
     queries as `_HEAD_BRANCH_CTE`; this is the same class of bug that
     `validate-source` had (§9-A) and any future cross-repo query will have it too.

5. **Canonical dump / import** — natural-key ordering (§4), fragments referenced via
   `vshn://` (§7).  **Reclassified: a DISTRIBUTION artifact, not a backup, and not
   urgent.**  Backup and distribution are different jobs (see the sequencing note).
   Backup is a plain binary file copy, needs no code, and has nothing to protect yet
   (the authoritative layer is empty today).  The canonical *text* dump earns its keep
   only for the 163-repo download and cross-schema reconstruction — which is not
   near-term — so it rides with step 8, where the content-derived ID (S6 = the
   behavioural hash) already exists.  Do **not** build it next.
6. **Import observations, then delete `check_imports`** from versholn (§2).
   **SUBSTRATE SHIPPED** (schema 1.10.0, extractor 2.1.0): `import_observation` records
   every import with the **module** it names and its **position** (`module` / `class` /
   `function`), and `codeintel check-imports` enforces the rule from it, exiting non-zero
   so CI can gate on it.  Class-body imports count — a class body runs at import time, so
   exempting it would let the rule be evaded by indentation.

   Building it corrected a false premise in `FACTORY.md` §5: the old `symbol_observation`
   data held function-local imports **only**, and stored the bound name rather than the
   module, so the enforcing query would have run green over a table that could not contain
   a violation.  **Deleting versholn's lint on that green would have left the enabling
   constraint unguarded.**  `check-imports` is therefore mutation-tested, not merely
   tested.

   **Still blocking the deletion:** first-party scope is unsettled — the lint currently
   over-reports a repo's own sub-packages and its sibling repos (`FACTORY.md` §5, "OPEN:
   what counts as first-party?").  It fails safe, but a lint with known false positives
   cannot go in CI, and CI is the precondition for the handoff.
   "Delete" relocates the *lint*, not the *rule*: the ban on module-level third-party
   imports is the enabling constraint and stays (see `CODEINTEL_FACTORY.md` §5).  Once
   CodeIntel records each import's module-level-vs-function-local position, the lint
   becomes a SQL query.  **Ordering is load-bearing — stand the new guard up before
   taking the old one down:** first CodeIntel's enforcing query runs green in CI, *then*
   versholn's `ast` re-walk is deleted.  Never the reverse, or nothing checks the
   invariant in the gap and a stray module-level import silently breaks per-path
   dependency footprints.

### The factory arc (steps 7+), from `CODEINTEL_FACTORY.md`

The mission — a software warehouse where good buried code is findable, therefore
reusable (`FACTORY.md` §1) — needs an arc the original roadmap did not name.  Ordered
by dependency; detail lives in the factory doc, not duplicated here.

7. **Static call graph + reachability** (`FACTORY.md` §5).  The keystone.
   **INCREMENT 1 SHIPPED** (schema 1.11.0, extractor 2.2.0).  `call_edge` turns call
   SITES into call EDGES, each carrying **how it was known** — the five provenances of
   §5.  `codeintel calls <name> --direction in|out` queries it.  On this repo: 793
   resolved (357 same-module, 322 builtin, 91 self-method, 23 nested) and 1198
   unresolved.

   Three things built in from the start, each because the alternative fails silently:

   * **Curated edges survive rescans.**  Regeneration is scoped to
     `provenance IN ('resolved','unresolved')`, so `asserted` and `inferred` edges — the
     same kind of object as a curated description — cannot be destroyed by a rescan.
     Mutation-tested: widening that DELETE makes CC7 fail.
   * **The empty answer never reads as proof.**  `--direction in` with no results prints
     that it is a LOWER BOUND, not evidence of being uncalled.  This is the
     `PUBLISHED_COMMANDS` case: a dispatch table maps commands by *reference*, so no call
     site names them and a tree-shaker trusting "uncalled" would delete every command in
     this CLI.
   * **Unresolved is recorded, never dropped.**  An edge that cannot be bound keeps its
     call text and is flagged `widens=1`.  Dropping it is the one unrecoverable error.

   **Terminology clash to know about:** `call_observation.confidence='observed'` means
   "seen in the source"; `call_edge.provenance='observed'` means "seen to FIRE at run
   time".  Opposite ends of the trust scale, same word.

   **Not yet built:** the reachability query itself (transitive closure with the
   widening rule), the run-time load audit, and any way to *add* asserted edges from the
   CLI — today they must be inserted directly, which is fine for a human but blocks the
   AI edge-hunter §5 describes.  Enables the
   behavioural hash (8), the true per-path dependency footprint, test selection, and
   export (P1).  Carries the *core pattern*: **widening the reachable set is free and
   automatic; narrowing needs a gate** (`FACTORY.md` §5).  Includes the human/AI
   **asserted-edge** layer (authoritative data, §3) and the **run-time load audit**
   that catches under-approximation cheaply.
8. **Behavioural hash + the two-hash split** (`FACTORY.md` §6).  A Merkle hash over the
   call graph; SCC-condensed for cycles; taken over a *normalised* AST.  This *is* the
   content-derived ID (S6), so it upgrades the step-5 dump to its canonical,
   rsync-optimal, reuse-by-hash form.  **Two hashes** — behaviour (staleness of a
   *description*) and environment (staleness of a *test result / compat entry*).
   Q8/Q9 in the factory doc **must be settled before the first hashing pass runs.**
9. ~~**Semantics schema + generation pass**~~ (`FACTORY.md` §3) — **SUBSTRATE SHIPPED**
   (schema 1.9.0; commits `110ccab`, `e2acaf6`, `1167fe0`, `c4ed27b`).  Built: the
   `entity_annotation` table and `v_entity_annotation_current` view; the tiers
   (generated / curated — extracted docstrings already existed as `entity_text`);
   provenance (engine, engine_version, source body hash); a regeneration policy
   **structurally incapable of overwriting curated text** (enforced + tested); the
   incremental, resumable `annotate` command; a pluggable engine (deterministic offline
   **stub** for tests, real **claude** for descriptions) reached through versholn's
   `install_and_import`; and credentials via a git-ignored `locals.txt`.  Agents consume
   it under `CODEINTEL_AGENT_CONTRACT.md` §14.

   **Two things are deliberately deferred to their proper step, not skipped:**
   * *Dedup is inert for now.*  The dedup key is `(signature, params, calls, body-hash)`,
     which within one repo is unique per function — so "describe an identical body once,
     globally" does **not** fire yet.  It becomes real under the behavioural hash (8,
     name-normalised within-repo) and the cross-repo fragment store (§4).  Built so both
     are a change of key, not of structure.
   * *Staleness is single-function.*  `is_current` tracks this body only; a callee change
     that leaves this body untouched is not yet detected — the transitive behavioural
     hash (8) closes that.  Honestly recorded in the contract so agents don't over-trust
     a fresh description.

   Remaining before this step is *fully* done: swap the dedup key to the behavioural
   hash (rides on 8); source the model-version pin from compat.json rather than
   installing unconstrained.
10. **The catalogue** — cross-repo discovery search.  Two increments:
    * ~~**10a. Thin skeleton**~~ — **SHIPPED.**  `codeintel catalogue <query>` searches
      names, signatures and extracted docstrings across the union, ranked, with each
      hit labelled by its repo's trust state.  Agents consume it under
      `CODEINTEL_AGENT_CONTRACT.md` §15.  The interface it settles — cross-repo query
      → ranked results → a published weight table → an explicit trust contract — is
      what 10b reuses without rework.  Honest limit, stated in the payload itself:
      weakest exactly where the problem is hardest (a buried gem is buried *because*
      you don't know its name), which is what 10b fixes.

      Two things worth knowing about the implementation:

      * It arrived with a structural change that outlives it.  Everything CodeIntel
        knows about *other* repos now lives on two classes, `PeerRepo` (the facts about
        one repo) and `Workspace` (the set, the compat join, and the union connection).
        Before, the same knowledge had three incompatible shapes — an untyped dict with
        an optional `error` key, a `(repos, skipped)` tuple, and a dict mutated in place
        with a `status` string — so **every new cross-repo query had to re-derive repo
        eligibility**, which is exactly how the second one would have gone wrong.  Facts
        are now stored raw and every conclusion (`is_queryable`, `is_reproducible`,
        `is_pinned`, `status`) is a derived property, so a new query can ask a different
        question of the same facts without inventing a parallel vocabulary.
      * Cross-repo commands are `@staticmethod` on `Workspace`, **not** `@classmethod`.
        `PublishedCommandRegistry.from_mapping` pairs a command with its aliases by
        `id()`, and every access to a classmethod builds a fresh bound-method object
        with a different `id` — so a classmethod in `PUBLISHED_COMMANDS` would silently
        register each alias as a separate command.  Verified empirically before relying
        on it.
    * **10b. Rich — the mission payoff.**  The same interface, now searching **generated
      descriptions** (step 9).  Slots in as another `text_kind`; no rework.
11. **Export / tree-shaking** (P1) and **`similar`** (P5) — both far easier once the
    call graph (7) and catalogue (10) exist.

### Sequencing note — RESOLVED

Both decisions are made.

* **Dump: no split; deferred.**  The premise that forced a split — "the irreplaceable
  layer needs a backup now" — is false twice over.  (1) **Backup ≠ canonical dump.**
  A backup restores this index, this machine, this schema version: that is
  `sqlite3 .backup` / `VACUUM INTO` / a scheduled binary copy — zero code, available
  today.  The canonical *text* dump is a *distribution* artifact (rsync deltas,
  cross-schema reconstruction) and that need is not near-term.  (2) **Nothing is at
  risk yet** — the authoritative layer is empty (verified: 0 approvals, 0 generated or
  curated text, no asserted edges), and the content-derived-ID dump (step 8) lands
  *before* the generation pass (step 9) that first fills it.  So: a plain binary backup
  now; the canonical dump rides with step 8; it is **not** the next build.
* **Catalogue: thin now, rich later.**  Ship the thin skeleton (10a) next — it is free,
  useful on well-named code, and validates the interface the expensive rich version
  (10b) will reuse without rework.  Labelled honestly as *not* the mission deliverable:
  it cannot find the gems whose whole problem is being unsearchable by name.

**Net effect on order:** the near-term build was **10a (thin catalogue)**, not step 5.
Backup becomes a one-line operational habit.  The dependency arc 7→8→9→10b→11 is
unchanged.  **10a is now shipped**, which settles **Q2**: the catalogue's user is an
AI agent mid-build, with a human text mode alongside.  The payload is structured,
ranked and token-cheap, states its own limits, and labels the trust of every hit —
so, as Q2 predicted, the agent contract stopped being documentation and became the
product (`CODEINTEL_AGENT_CONTRACT.md` §15).  Q3 (reuse by calling vs by copying) is
demoted from a blocker to a *filter*: copying is fine from a local-only repo, calling
needs a remote and a pin, and both are answered from the same `PeerRepo` facts.

**Next: step 7 (static call graph), with a concrete case for it.**  Running the tool
on its own repo, `catalogue`/call observations correctly answered "who calls these
five functions?" — but asking who depends on `collisions` returns **zero**, because
`PUBLISHED_COMMANDS` maps `"collisions": collisions` as a *reference*, not a call, and
the walker sees nothing.  A tree-shaker built on today's observations would delete
every command in this CLI as dead code.  That is `FACTORY.md` §5's under-approximation
measured from the inside, and it is why step 7 needs both the **asserted-edge layer**
(someone declares that a dispatch table makes its values reachable) and the **run-time
load audit** — a purely static walk cannot see a dispatch table, and dispatch tables
are how this program works.

### Independent of the above

- **Two versholn bugs.**  `_pip_install_from_compat` (`versholn.py:313`) and
  `install_and_import` (`versholn.py:136`) both decide "already installed?" with a
  *presence* check (`find_spec` / a successful import) and **ignore the pinned
  version entirely**.  `compat.json`'s pins are therefore honoured only on a cold
  environment and are silently advisory on any warm one — the reproducibility
  guarantee failing open, in the tool whose whole purpose is reproducibility.
  Fix: compare `importlib.metadata.version()` against the spec and reinstall on
  mismatch.  Additionally, a **strict mode** where `install_and_import` *raises*
  rather than installing, so a missing `compat.json` entry is caught instead of
  being papered over by a silent runtime pip install.
- **`pywin32`-class packages** need a process restart after install; surface that
  as a clear error rather than an opaque `ImportError`.

---

## 9. Decision register

The point of this section is that an idea appears here **once**, with a status, so
it stops competing for attention.  Nothing is "rotten" — but several things were
raised in discussion and never written down, which is what made them feel like
noise.

### Open — needs a human decision

These are the only genuine forks.  Everything else below is already settled or
deliberately parked.

**9-A. ~~Repo identity: adopt the git remote URL.~~ — RESOLVED, implemented.**
`git_repo.remote_url` is now the global identity.  Spellings converge
(`git@host:o/r.git`, `ssh://…`, no-`.git`, trailing slash, mixed-case host all
normalise to one canonical URL), and **embedded credentials are stripped** —
versholn injects a PAT into clone URLs, and the index is a shared, copied,
published artefact into which a token must never be written.  `repo_slug` and
`root_path` remain, for local convenience only.

**9-B. ~~Build time or container startup?~~ — WITHDRAWN.  A false choice.**
Superseded by §10.  The answer is neither: **download and unpack, never pip-install.**
The image becomes a *warm cache*, so "build-time install" degrades to "warm the
cache" and "runtime install" degrades to "handle a cache miss" — two branches of one
lookup, not competing strategies.  Determinism comes from the lockfile, speed from
the cache, correctness from startup verification.

### Settled — do not re-litigate

| # | Decision | Rationale |
|---|---|---|
| S1 | Boundary between the tools is **phase, not concern** | §2.  Cutting by concern makes CodeIntel a bootstrap dependency, and then nothing can boot. |
| S2 | CodeIntel absorbs; versholn sheds.  The weed is **deleted**, not kept in sync | §2 |
| S3 | `compat.json` is the registry.  **No second registry.** | §5 |
| S4 | `vshn://` + `$ref` is the fragment-reference scheme.  **No parallel scheme.** | §7 — already designed, already remote-ready |
| S5 | Ship the **text dump**, never the binary SQLite | §4 |
| S6 | Dump is **canonically ordered by natural keys**, with **content-derived IDs** — and the content-derived ID **is the behavioural hash** (`FACTORY.md` §6.1), not a separate scheme | §4 — without this, a rescan renumbers everything and the whole dump churns |
| S7 | `EXTRACTOR_VERSION` is separate from `SCANNER_VERSION` | §3 — a docstring fix must not invalidate a global cache |
| S8 | Only a **clean tree at a named commit** is cacheable | §3; versholn independently agrees (`VERSHOLN.md:42`) |
| S9 | TextCallable is **inference of universal callability**, not declared entry points | §6 — the `textish` gate is the point |
| S10 | **Discovery is not authorisation** | §6 |
| S11 | Writes are **refused** on a from-the-future or failed-migration DB; reads (esp. `status`) always work | Refusal protects the DB; for the **derived layer** (§3, two layers) it costs only a rescan.  For the **authoritative layer** it protects the irreplaceable — refusal, plus the dump as backup, is what stops a bad migration eating curated data |
| S12 | `_spec_satisfied` returns True/False/**None**; on None, defer to pip | Reimplementing PEP 440 is a large source of silent wrongness |
| S13 | versholn needs a **compat schema guard** (same bug class as S11) | §7 — `$extends` is double-booked on `schema: 2` and `bootstrap()` ignores `schema` entirely |
| S14 | **Download and unpack; never pip-install** at runtime.  The image is a warm cache, not a source of truth | §10 — packages become the same shape as repos: materialise a pinned immutable artefact onto `sys.path` |
| S15 | Materialisation mode is **derived from the wheel tag**, not chosen.  Overrides are exceptions and must carry a `reason` | §10 — the mode is a property of the package, not a preference.  Hand-maintained per-package knobs rot. |
| S16 | **compat is a promotion record**: exact `==` pins, **transitively complete**, **hashed**, **per-platform** | §10 — pinning only direct deps does not make "this exact set was tested" true |
| S17 | **Resolution happens at promotion time; runtime only materialises** | §10 — matches versholn's existing model (promoted from completed runs, dirty repos excluded) |
| S18 | "Modify" in the API means **stage a change + re-exec**, never mutate a running interpreter | §10 — a loaded module's version cannot be safely swapped in-process; Python has no safe unload |
| S19 | The **dependency recipe** is a sound over-approximation from static imports; computed/non-literal specs are **flagged**, never guessed | §10 — safe because the error direction is benign: over-include wastes disk, under-include raises ImportError |
| S20 | `install_and_import` is a **chokepoint**: verify the spec on **every** call, cache hit or not | §11 — a cache hit means "do not re-import", not "do not re-check".  Today it silently resolves cross-repo clashes as first-caller-wins. |

### Parked — deliberately not now

Recorded so they are not mistaken for open questions.

| # | Idea | Why parked |
|---|---|---|
| P1 | **Release bundles / tree-shaking** — pull only the code a deployment needs into one file per language | **Promoted from parked to designed.**  Its caution was exactly right and is now the formal model in `FACTORY.md` §5–6: over-approximate the reachable set (widen when unsure, never narrow), and the error direction is benign — an over-approximated export is merely *fat*, an under-approximated one is *broken in production*.  Export is a **build artifact, not a source refactor** (`FACTORY.md` §6.6, Q1): repo B is never carved up; you depend on it in development and emit its reachable closure at build time.  Still not *built*, but no longer blocked on an undecidable question — blocked on the call graph (roadmap step 7). |
| P2 | **Three-tier lazy freshness** (repo HEAD sha → file mtime/size → entity body hash) | Designed, not built.  Key asymmetry: lazy verification is sound for **hits**, unsound for **misses** — a stale index can answer "no, that doesn't exist anywhere," which for a reuse tool is the failure mode that matters.  Report index staleness in the result. |
| P3 | **Derive `versholn.toml` `[deps]`** from CodeIntel import observations instead of hand-declaring them | Opportunity, not conflict.  Wait for step 6 (import observations). |
| P4 | **CodeIntel as versholn's "second consumer"**, unblocking the deferred compat-promotion pipeline | `VERSHOLN.md:487` defers promotion until a second consumer exists.  Revisit once steps 3-5 land. |
| P5 | **Structural hash** (AST shape with identifiers stripped) for near-duplicate detection → `codeintel similar` | **Reframed by `FACTORY.md`:** `similar` is *dedup*, which is the consolation prize you get *after* failing to find the original — the primary problem is findability, so the **catalogue (step 10) comes first**, and near-duplicate detection is far easier once it exists.  Moved to roadmap step 11.  Can reuse `_HEAD_BRANCH_CTE`. |
| P6 | **TextCallable risk tiers** from `symbol_observation` (does this function reach `subprocess`/`os`/`requests`?) | Needed before TextCallable scales past per-function approval.  Not before repo-qualified naming (step 4). |
| P7 | CodeIntel hygiene: latest-`entity_location` subquery duplicated 6×; `approve`/`reject` twins; 200-line functions | Real, but pure hygiene.  Do it when touching those files anyway. |
| P8 | `status`/`stale` re-SHA256 every tracked file | Fine at one repo, unpleasant at 163.  Subsumed by P2's mtime tier. |

### Withdrawn — previously advised, now known wrong

| Claim | Correction |
|---|---|
| "`CodeIntelDbUnionConnection` and the TextCallable registry are ~600 lines of dead code — cut them" | **Wrong.**  The union connection is the keystone of the polyrepo thesis; TextCallable is the product.  They were unwired, not dead — and as of step 4 the union connection is no longer even unwired: `collisions` is its first production consumer. |
| "Replace TextCallable with explicit entry-point extraction (argparse/MCP decorators)" | **Wrong** — that is the boring version.  Inferring universal callability from the signature is the better idea. |
| "Measure the tokens `orient` saves versus reading the file" | Wrong yardstick.  It measures the case where the index is least valuable.  At 163 repos the query is not *expensive* to answer by reading — it is **impossible**.  Measure reach and latency. |
| "Invocation must be out-of-process per repo (dependency conflict)" | Withdrawn.  versholn's ban on module-level third-party imports (`check_imports`) makes module import cheap and side-effect-free, and one pinned version set removes the conflict by fiat.  In-process invocation is viable.  Out-of-process remains the **escape hatch** for the one repo that cannot conform. |

---

## 10. Package materialisation

Supersedes the build-time-vs-runtime question (§9-B), which was a false choice.

### Download; do not install

`pip install` conflates five things.  At runtime you want exactly one of them:

| Step | Wanted at runtime? |
|---|---|
| dependency **resolution** | No — resolve once, at promotion time |
| network **fetch** | Only on a cache miss |
| **unpack** | **Yes — this is the whole job** |
| script/entry-point generation | No (TextCallable replaces console scripts) |
| `setup.py` execution | No — arbitrary code, at startup, in production |

So the runtime operation is: **fetch an immutable artefact, unpack it, put it on
`sys.path`.**  No resolver, no pip, no side effects.

That is **exactly what versholn already does for repos** (clone at SHA → prepend
`sys.path`).  Packages and repos therefore become the same shape: materialise a
pinned, immutable artefact onto the path.  One model, one mechanism, and it
inherits the same laziness — a package can be materialised only when a code path
actually needs it.

### The image is a warm cache, not a source of truth

- The image ships an **unpacked wheelhouse** — a cache, not an installation.
- Startup materialises what the recipe calls for:
  - cache **hit** → add to `sys.path`.  Near-zero cost, no network.
  - cache **miss** → download the wheel, unpack it.  The existing "graceful
    fallback", now the *same* code path rather than a special case.
- The lockfile is authoritative in both cases.  The image can never disagree with
  the compat record, because the image makes no claims — it is prewarmed storage.

Determinism comes from the **lockfile**; speed comes from the **cache**;
correctness comes from **verification at startup** (`_spec_satisfied` /
`_installed_version`, already implemented).

### Per-package mode: derive it, do not choose it

The materialisation mode is a **property of the package**, not a preference — and
the wheel filename already states it:

| Wheel tag | Mode | Why |
|---|---|---|
| `py3-none-any` (pure Python) | **materialise** — unzip + `sys.path` | A wheel is a zip; `zipimport` can even load it directly. |
| `cp311-…-manylinux…` (binary) | **materialise to a directory** | Extension modules (`.so`/`.pyd`) need a real file on disk; the dynamic linker cannot load them from a zip. |
| post-install steps / native libs (**pywin32**) | **install** + re-exec | Genuinely needs pip, and cannot be imported by the process that installed it. |

**Default = derived from the wheel tag.  Override only for exceptions, and every
override carries a `reason`.**

Per-package knobs are how config files rot: 163 repos × N packages × modes,
hand-maintained, is a swamp within six months.  Derive the 95 %; make the API
report every override *and its reason*, so drift stays visible.

```json
"pip": {
  "httpx":   { "version": "==0.27.2" },
  "pywin32": { "version": "==306", "mode": "install",
               "reason": "post-install step; not importable in the installing process" }
}
```

`importlib.metadata` still works without pip, **provided** the wheel is unpacked
*including* its `<pkg>-<ver>.dist-info/` directory onto `sys.path` — the metadata
finder scans `sys.path` entries for `.dist-info`.  So the existing version
verification keeps functioning unchanged.

### "Exact set tested" — what the promotion record must actually contain

compat is a **promotion record**: *this exact set was tested*.  Pinning only direct
dependencies does not make that claim true — `httpx==0.27.2` still lets `httpcore`,
`anyio`, `h11` and `certifi` float.  To be honest, the pip section must be:

1. **Transitively complete** — the full resolved closure, not only what was named.
2. **Hashed** — `sha256` per wheel, so a mutated or yanked artefact is caught
   rather than silently swapped.
3. **Per-platform** — a wheel is valid for one (Python version, platform, ABI)
   triple.  Prod-on-Linux and dev-on-Windows need two locks.  **Dropping pip means
   inheriting this problem; pip currently hides it.**

Therefore the pip section is **generated by a resolve step at promotion time**, not
hand-written — which is exactly versholn's existing model: promoted from completed
runs, dirty repos excluded (`VERSHOLN.md:40-44`).  **Resolution is a promotion-time
activity; runtime only materialises.**

### The recipe: only what will actually run

The set of packages to materialise can be computed from CodeIntel's import
observations rather than being the union of every repo's dependencies.

This is dependency tree-shaking, and — unlike *source* tree-shaking (§9-P1) — it is
**safe, because the error direction is benign**: over-include a wheel and you waste
disk; under-include one and you get an `ImportError`.  You cannot get silently
wrong *behaviour*.

Rules:

- **Sound over-approximation.**  Every third-party import in every module of the
  repos in the graph.  **No reachability analysis** — undecidable, and forbidden by
  the agent contract.
- **Flag the undecidable.**  `install_and_import(name_from_config)` — a computed,
  non-literal spec — means the closure *cannot* be guaranteed.  Say so explicitly.
  A recipe that looks complete but isn't is the failure mode to avoid.
- Versholn's laziness sharpens this: because imports live *inside* functions, a
  missing dependency does not fail at startup — it fails at 03:00 when that function
  first runs.  Enumerate statically and materialise up front.

### The API

Plain functions with string/dict signatures — i.e. **textish**, so they become CLI
commands *and* MCP tools for free once TextCallable works (§6).  No API framework is
needed; the API is a by-product.

**Query** (live, cheap, always safe): what is materialised, from where (cache hit /
download / preinstalled), who requested what, what clashed, which overrides are in
effect and why.

**Modify — with a hard limit.**  *You cannot swap a loaded module's version in a
running interpreter.*  References are held, C extensions are already linked, and
Python has no safe unload.  So "modify" can only ever mean **stage a change to the
plan, then re-exec** (`os.execv(sys.executable, [sys.executable, *sys.argv])`).

That is not a workaround — it is the same mechanism that lets a container change its
git SHA and restart to pick up new code, and it is what makes pywin32-class packages
(which cannot be imported by the process that installed them) a *supported operation*
rather than an apology.

Sharp edges for re-exec: PID 1 and signal handling; draining in-flight requests;
scale-to-zero means the next cold start redoes materialisation anyway.

---

## 11. The chokepoint

`check_imports` **statically forbids module-level third-party imports**.  Therefore
*every* third-party import in the constellation is funnelled through
`install_and_import`.  That is a designed-in property, and it makes that one function
the most valuable unexploited surface in versholn.

At that single point, at runtime, you can see:

- **who is asking** — walk the stack to the first frame outside versholn, map its
  file to a repo.  Requesting repo → module → function.
- **what they require** — the `package_spec` string.  This is the **ground truth** of
  what a repo needs.  `compat.json` is not the requirement; it is the *resolution*.
  The requirements live in the call sites.
- **which mode we are in** — `_bootstrap_state` is populated only by `bootstrap()`,
  so a container can take a wholly different path (verify, materialise, record,
  refuse) from local dev (install on demand).  The signal already exists.
- **clashes, with attribution** — repo A requires `httpx>=0.25`, repo B requires
  `httpx<0.24`.  Not a mystery to debug: an event to report, with both call sites
  named.

That last point is what makes the **one-global-version-set** assumption *verifiable*
rather than merely assumed.  That assumption is what allows in-process TextCallable
invocation across many repos (§6); the chokepoint is what tells you when it breaks,
and who broke it.

### Live bug: the cache hides exactly the clash it should catch

```python
cache_key = f"__pip__{import_name}"        # spec is NOT part of the key
if cache_key in _importx_cache:
    return _importx_cache[cache_key]       # ...and is never re-checked
```

Repo A calls `install_and_import("httpx>=0.25")`.  Repo B later calls
`install_and_import("httpx<0.24")` — hits the cache, and is **silently handed A's
module**.  An incompatible requirement between two repos resolves to "first caller
wins", in silence.

**A cache hit means "do not re-import".  It must not mean "do not re-check".**
Verify the incoming spec against the already-loaded version on every call.

### Static and dynamic: a division of labour

| | Sees | Blind to |
|---|---|---|
| **CodeIntel** (static) | every `install_and_import` call site and literal spec, across all repos, without executing anything — clashes computable constellation-wide | computed/non-literal specs; cannot know what actually runs |
| **versholn** (runtime, chokepoint) | the calls that really happened, with real stacks | only paths that were exercised |

Diffing them is informative in both directions:

- **static ∖ runtime** — declared but never requested: dead dependencies, or
  untested code paths.
- **runtime ∖ static** — requested but not statically visible: a computed spec.
  The chokepoint *catches* precisely what the static analysis admits it cannot see.

**CodeIntel says what is declared; versholn says what is real; neither pretends to be
the other.**

Requests are worth **recording**, not merely checking — `runs.jsonl` and receipts
already exist.  An observed, repo-attributed dependency-request log is exactly the
evidence base the deferred compat-promotion pipeline needs (`VERSHOLN.md:487`).

---

## 12. Standing principles

- **Trust is the product.**  The moment CodeIntel asserts something an agent can
  disprove by reading the source, the agent stops trusting *all* of it.  Every
  feature is judged by: *can this ever be confidently wrong?*
- **State checkable facts, or fail loudly.**  Never be silently wrong.
- **Precise-or-silent for orientation; over-inclusive-or-fail-loudly for
  bundling.**  These are opposite error directions.  A wrong orientation fact
  costs a wasted read; a wrong deployment bundle costs an outage.  Do not let a
  bundler's appetite for a call graph drag the index into modelling behaviour.
- **Narrow the read; do not replace it.**  The index's job is to make reading
  targeted, not to substitute for it.
- **The database is a derived cache.**  It is gitignored and rebuildable.  That is
  why hard refusals (failed migrations, from-the-future schemas) are cheap and
  correct: the remedy is delete-and-rescan, which costs a rescan, not your work.
