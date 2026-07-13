# CodeIntel × versholn — boundary, join key, and roadmap

Status: living design note.  Records decisions already settled so they are not
re-litigated, and the ordered work that follows from them.

Companion documents:
- `CODEINTEL_AGENT_CONTRACT.md` — what agents may and may not trust.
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

---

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
   of its identity, so that identical input yields a byte-identical dump.

This is a schema break.  It is taken **now** rather than later because the
database is a derived cache with no external consumers — this is the cheapest it
will ever be.  It touches every foreign key, so it is scheduled with the dump
work (§7 step 4), not before.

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

## 7. Roadmap

Ordered by dependency.  Each step is useful on its own.

1. **Record scan provenance** — `commit_sha`, `working_tree_dirty`,
   `extractor_version` on `scan_run`.  Small, and everything below depends on it:
   without the SHA there is no join to `compat.json` and no cache key.
2. **Read `compat.json` as the repo registry** (§5).
3. **`codeintel collisions`** — the first real cross-repo query: qualified names
   and top-level module names appearing in more than one repo.  Directly serves
   versholn, whose flat `sys.path` (`_prepend_path` per repo) means two repos with
   a top-level `utils.py` **silently shadow each other**.  Also a prerequisite for
   repo-qualified TextCallable naming (§6).
4. **Canonical dump / import** — content-derived IDs, natural-key ordering (§4).
5. **Import observations, then delete `check_imports`** from versholn (§2).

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

## 8. Standing principles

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
