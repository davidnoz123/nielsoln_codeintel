# CodeIntel Agent Contract

A concise guide for agents using the CodeIntel DB. Intended to replace large
chunks of `AGENTS.md` later.

## 1. Purpose

CodeIntel is an **orientation and freshness layer**, not a replacement for
reading source before editing. It helps agents locate code quickly and judge
whether stored facts are current. It does not model program behaviour.

## 2. Standard agent workflow

Before doing broad source-file reads, agents should normally run:

```
python codeintel.py status
python codeintel.py stale
python codeintel.py orient <name>
python codeintel.py drifts
```

## 3. What agents may trust when the DB is fresh

When `stale` reports current, agents may trust these from CodeIntel:

- `qualified_name`
- `entity_type`
- `file_path`
- `start_line` / `end_line`
- `language`
- `detection_method`
- `signature`
- `docstring`
- open drifts

A `file_path` is only meaningful together with its repository and branch: two
repositories, or two branches of one repository, may each hold a `utils.py`.
Agents must not look an entity up by relative path alone.

## 4. What agents must not assume from CodeIntel alone

- full implementation logic
- call graph
- imports
- side effects
- dead-code status
- behavioural correctness
- current source when stale / modified / missing

## 5. When agents must read source

- before editing
- when `stale` reports modified or missing
- when extraction failed
- when reasoning about control flow, imports, side effects, or behaviour
- when CodeIntel output is ambiguous

> ### SCOPED 30 Oct 2026: the fourth bullet only
>
> Four of these five stand untouched.
> The fourth, "when reasoning about control flow, imports, side effects, or
> behaviour", now holds for text in the `generated` tier and NOT for a claim
> the subject's own suite witnesses.
> Where a passing assertion proves a behaviour, reading the source re-derives
> what is already proved.
>
> Still true in every case: before editing, when `stale` reports modified or
> missing, when extraction failed and when the output is ambiguous.
>
> ⚠️ AND THIS SCOPING IS ITSELF A NARROWING, so by the core
> pattern in FACTORY section 5 it needs a human gate rather than being
> adopted because a measurement is attractive. Telling an agent it need not
> read source shrinks the caution set, and the worst case is not excess
> caution but a wrong action taken confidently. It is recorded here as
> accepted on 30 Oct 2026 by the repo owner, and any answer that leans on it
> must say so.
>
> Section 14's "read the source before relying on it" needs no scoping: it
> was already bounded to generated descriptions when written.

## 6. Token-saving rule

Use CodeIntel to **narrow** source reads, not to **eliminate** source reads
entirely.

## 7. Maintenance rule

After changing `codeintel.py`, run:

```
python codeintel_confidence.py
```

After changing repo source files, run:

```
python codeintel.py scan .
```

## 8. Git policy

Commit this contract file to git.

Do not commit generated runtime databases by default:

```
.codeintel/codeintel.sqlite
```

## 9. Path model

`git_repo.root_path` is the root used for all repo-relative paths.

`source_file.file_path` is the stable relative path used for entity lookup,
stale checks, and vanished-file detection.

| Scan type | root_path | source_file.file_path |
|---|---|---|
| Git repo root | git root | `relative/to/git/root.py` |
| Git subdirectory | git root | `subdir/file.py` (relative to git root, not subdir) |
| Single git file | git root | `path/to/file.py` (relative to git root) |
| Non-git directory | scan directory | `file.py` (relative to scan directory) |
| Non-git single file | file's parent directory | `file.py` |

Subdirectory scans only check files under that subdirectory's prefix for
vanished-file detection.  Files outside the prefix are never marked removed
by a subdirectory scan.

### 9a. Database location

Each repository owns one database:

```
<repo-root>/.codeintel/codeintel.sqlite
```

The database is chosen from the **scan target's** repo root, not from the
caller's current working directory.  `python codeintel.py scan /projects/repo-a`
uses `/projects/repo-a/.codeintel/codeintel.sqlite` no matter where it is
launched from.

Commands with no repository target (`status`, `find`, `orient`, `drifts`,
`stale`, `map`) anchor on the repo root enclosing the cwd.

`--db_path` overrides this everywhere and is used exactly as given.  It exists
for tests, migrations, automation, and unusual layouts.  It is **not** an
invitation to consolidate repositories into one shared database — scanning never
does that.  Cross-repository queries are served by `CodeIntelDbUnionConnection`,
which opens several repository-local databases read-only.

### 9b. Schema versions

Three distinct versions exist; `status` reports all three:

| Value | Meaning |
|---|---|
| `scanner_version` | the CodeIntel program version |
| `schema_version_base` | the version of the embedded base schema |
| `schema_version_effective` | the schema the database actually has, derived from the applied rows of its migration ledger |

Only the effective version describes a given database.  It is read from the
ledger, never from a constant.

A database carrying migrations this scanner does not know about was written by a
**newer** CodeIntel.  Reads are allowed and degrade visibly; **writes are
refused**, because an older scanner cannot populate columns it does not know
exist and would write silently-blank rows.  The same refusal applies when
migrations have failed.  The database is a derived cache: the remedy is to
upgrade `codeintel.py`, or delete the database and rescan.

## 10. Call observations

CodeIntel records **observed call expressions** found inside Python
function/method/nested-function bodies.  These are stored in
`call_observation` and readable via two views:

- `v_call_observation_current` — **use this for orientation**: shows only
  observations from the most recent scan of each caller entity, and only for
  active entities.  Always prefer this view when narrowing source reads.
- `v_call_observation` — full history across all scan runs.  Useful when
  you need to compare across scans, but contains stale observations from
  previous scans alongside current ones.

What call observations are:
- factual AST observations of call syntax present in source at scan time;
- linked to the enclosing function/method entity as the `caller`;
- classified by `call_kind`: `name_call`, `attribute_call`, `self_call`,
  `super_call`, or `unknown_call`.

What call observations are **not**:
- guaranteed resolved callees — the `callee_entity_id` column does not exist
  in this version;
- dynamic binding analysis — Python method dispatch is not modelled;
- exhaustive across all entity types — module-level and class-body calls are
  not recorded in this version; only function-like entities
  (`python_function`, `python_method`, `python_nested_function`) produce
  call observations.

Agent guidance:
- use `v_call_observation_current` to **narrow** which source functions to read
  before editing call sites;
- use `v_call_observation` only when cross-scan history is needed;
- do **not** assume a call observation proves that a specific callee entity
  is always invoked at runtime;
- always read source before editing call behaviour.

## 11. SQL extractor scope

The SQL extractor is a lightweight SQLite DDL orientation extractor, not a
general SQL parser.  Agents may use it to locate simple
`CREATE TABLE` / `CREATE VIEW` / `CREATE INDEX` objects and simple table
columns, but must read SQL source directly before editing or reasoning about
complete SQL semantics.  Unsupported SQL constructs (triggers, stored
procedures, DML, vendor-specific syntax) may be ignored rather than modelled.

## 12. External symbol observations

CodeIntel records a deliberately narrow set of Python symbol observations in
`symbol_observation`, readable via:

- `v_symbol_observation_current` — use this for current orientation;
- `v_symbol_observation` — full cross-scan history.

This feature is designed for token efficiency.  It records interface and
external-coupling signals that may help agents avoid broad source reads.

In this version, symbol observations include parameters, explicit global and
nonlocal declarations, function-local imports, reads of names not locally bound
in the function, and writes/deletes to explicitly declared global/nonlocal
names.

Ordinary local variable traffic is intentionally not recorded.  Local binders
may be collected internally only to suppress noise.  Agents must still read
source before editing or reasoning about implementation details, local
dataflow, or runtime binding semantics.

## 13. Cross-repo name collisions

`collisions` answers the question §3 raises: two repos may each hold a `utils.py`,
so which name belongs to whom?  Every repo root is on `sys.path`, so the repos
share one top-level namespace.

Agents may trust:

- **which** repos claim a top-level name, and whether the name **shadows**
  (a module or a regular package — the first repo on the path wins, and the
  others are simply never imported) or **merges** (a namespace package — every
  repo contributes);
- which qualified names are defined in more than one repo.

Agents must not assume:

- **which** repo wins a shadowed name.  That is decided by `sys.path` order at
  runtime, which CodeIntel does not observe.  It reports that a name is
  contested, never who takes it.
- that a clean report means no collisions exist.  It means none exist **among
  the indexed repos**.  Unindexed repos are listed under `skipped`, and an agent
  reasoning about reachability must read that list, not just the collision list.

Each repo is scoped to the branch its head scan indexed — the same branch
`registry` reports on.  A name that exists only on some other branch of a peer
is not a collision, because nobody can import it.

## 14. Semantic annotations (generated and curated descriptions)

CodeIntel stores descriptions of a function and of each of its arguments, produced
by `annotate`, in `entity_annotation` and read via `v_entity_annotation_current`.
These are the semantic layer the reuse catalogue searches.  They may live nowhere
in the source — a generated description is deliberately not written back to the code.

Two tiers, with different trust:

- **generated** — an AI's claim about what the code does.  **Trust it to FIND code,
  never to BELIEVE it.**  It is inferred, and can be confidently wrong; the model
  sees the function's own body, signature and the *names* it calls, but **not the
  callee bodies**, so anything depending on a callee is a guess (a good engine says
  so rather than inventing).  Use a generated description to shortlist; read the
  source before relying on it.
- **curated** — a human correction of a generated description.  Authoritative.  It is
  irreplaceable and a regeneration pass is structurally incapable of overwriting it.

Freshness — trust `is_current`:

- `is_current = 1` — the description was written from the body the entity currently
  has.
- `is_current = 0` — the body changed since; the description is **stale, not wrong**.
  A generated one will be refreshed by the next `annotate`; a curated one is left
  standing for a human to re-confirm.

Staleness is currently **single-function**: it tracks whether *this* body changed.
A callee changing without this body changing is not yet caught — that awaits the
transitive behavioural hash (`CODEINTEL_VERSHOLN.md` §8, `FACTORY.md` §6).  Until
then, treat a fresh generated description as "current as of this function's own
text", not "current as of everything it transitively calls".

## 15. The catalogue — cross-repo discovery search

`codeintel catalogue <query>` searches every indexed repo in the workspace at once
and returns ranked definitions.  This is roadmap step 10a, the **thin** version.

**What a hit is.**  A definition that existed in that repo's index at the commit
named in `repo_indexed_sha`.  That is all.  It is **not** a claim that the code
works, is tested, is reachable, or is safe to call — CodeIntel knows none of those
(§4 still applies in full).  Read the source before depending on anything found here.

**What it searches, and therefore what it cannot find.**  Names, signatures, and
docstrings the author wrote.  Well-named code is found well.  A function that is
badly named *and* undocumented is invisible here no matter how good it is — which
is precisely the buried gem the mission is about.  Step 10b closes that by searching
generated descriptions (§14); the interface does not change.  The `limits` array in
the JSON payload states this at the point of use, so an agent reading only the
response still learns it.

**Ranking is published, not magic.**  `weights` gives the score table and every hit
carries `matched_on`.  An agent that disagrees with the ranking can re-rank from the
same fields rather than guessing what the score meant.

**Trust is reported per hit, and narrowing is opt-in:**

- `reproducible: true` — that repo's index came from a clean tree at a known commit,
  so anyone else fetching that commit sees the same code.
- `reproducible: false` — indexed from a modified working tree.  The definition may
  exist on one machine only.  Still returned by default, because widening a result
  set is free; pass `--trust reproducible` to exclude them, which is a narrowing
  claim and therefore explicit.

**Repos that could not be searched are always reported** in `skipped`, never dropped.
A catalogue that quietly omitted half the workspace would make "no results" read as
proof there is nothing to find.  Likewise `summary.truncated` declares anything
`--limit` withheld; the true count is always in `summary.matched`.
