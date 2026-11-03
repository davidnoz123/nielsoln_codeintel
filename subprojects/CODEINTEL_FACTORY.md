# CodeIntel and the software factory — what this is for

Status: **working document.**  The open questions below are being resolved one at
a time, in conversation.  Each is either OPEN (with my current assumption stated,
so a wrong assumption is visible rather than buried in code) or RESOLVED (with the
decision and its consequences).

Nothing here should be built on while it is still OPEN.

---

## 1. The mission

Large repos contain small pieces of genuinely good work — not merely working code,
but a considered *approach* to an automation problem.  Buried inside a large repo,
that work is effectively lost: unfindable, therefore unreusable, therefore rewritten
later and worse.

The goal is a software warehouse in which that never happens: large amounts of
software assembled from small, well-tested, findable components rather than written
again each time.

**The problem is findability, not duplication.**  Duplication is the symptom you get
after failing to find the original.

> ### EXTENDED 3 Nov 2026: the PRIMARY purpose is not in this section
>
> ⚠️ AND IT IS THE PRIMARY ONE, WHICH MAKES THIS AN UNUSUAL
> EXTENSION. Everything above is cross-repo reuse. The purpose that came
> first, and that the whole index was built to serve, is an agent working
> **inside one repo** using the index instead of grepping it.
>
> **The driver was price.** Recorded here because it is the reason the
> project exists and it was written down nowhere. GitHub and Microsoft
> moved Copilot from roughly 0.04 USD per prompt to per-token billing
> earlier in 2026, at a rate the author considered unreasonable. Per-prompt
> pricing makes an agent's grepping free; per-token pricing makes it the
> dominant cost. So the index exists to answer, cheaply and from a
> database, the questions an agent would otherwise answer by reading
> source.
>
> **Every measurement this project has is of THAT use case**, not of the
> federated one. Measured on an agent working on slate_tools, in
> slate_tools: ingested bytes down 69%, the share of agents that opened
> source down from 96% to none, `brief()` halving the number of calls, and
> one sentence of header text, the stopping rule, outperforming every
> structural change tried. The warehouse above has no measurements at all
> yet.
>
> **Three consequences for anyone reading this cold.**
>
> The ten `.codeintel/` directories in the workspace are not ten feeds into
> a catalogue. They are ten repos each indexed for **its own** agent. Read
> the other way they look like infrastructure for federation, which is how
> a full day was spent treating federation as the point.
>
> `orient` is the primary verb, not a lookup helper: *"agent-facing entity
> lookup, rich orientation information"* is the grep replacement, and it is
> the thing an in-repo agent calls first.
>
> And the surface ranks differently. `status` and `stale` matter most,
> because "is the index current for the file I am about to edit" is an
> in-repo agent's first question and a stale index is worse than none.
> `calls` is next, because "who calls the thing I am about to change" is
> the most expensive grep there is. Then `validate-source`, for "I have
> just edited, does the index still match". `catalogue`, `collisions` and
> `registry` are the secondary half.
>
> This also settles why codeintelx should merge in here rather than sit
> beside: the two were solving ONE problem, in-repo token cost, from two
> directions. Static extraction, and evidence from the subject's own tests.
> Not complementary by accident.

## 2. What the database is

This changed during design, and it changes much of what follows.

CodeIntel's index began as a **derived cache** — lose it, rescan, get it back
byte-for-byte.  It is about to stop being one.  Once it holds

* AI-generated semantic descriptions, deliberately kept *out* of the source, and
* human corrections to those descriptions, made while using a component in anger,

it holds things that exist nowhere else and cannot be recomputed.  It becomes a
**system of record**.

Git backs up the source.  Nothing yet backs up the semantics.  That is why the
canonical dump (roadmap step 5) is urgent, and why calling it "insurance" was wrong.

## 3. The tiers of text, and the trust that attaches to each

| Tier | What it is | Trust | Replaceable? |
|---|---|---|---|
| **extracted** | the docstring a human actually wrote in the source | faithful *by construction* — we copied bytes | yes, from git |
| **generated** | an LLM's claim about what the code does | may be trusted to **find** code, never to **believe** it | yes, for money |
| **curated** | a generated description a human *corrected*, having found it wrong while using the component | authoritative | **no** |

Curated text is the most valuable text in the system.  It is produced at the moment
of maximum context — the code was in front of you and you had just been misled by it
— it accumulates slowly over months of real work, and no model can regenerate it.

**Therefore a regeneration pass must be structurally incapable of overwriting curated
text.**  Not "careful not to" — incapable.  When a body changes under a curated
description, the description becomes *stale*, not wrong: mark it, generate a
*proposal*, leave the curated text standing until a human accepts the replacement.
A regen that silently clobbers is data loss wearing the costume of a feature.

The same applies to the other irreplaceable data: TextCallable approvals
(`text_callable_review`) and drift acknowledgements.

> ### EXTENDED 30 Oct 2026: a second, ORTHOGONAL axis
>
> This table ranks text by **who said it**.
> A separate question is **what proves it**, and the two are perpendicular
> rather than competing: a `curated` description can be unwitnessed, and a
> witnessed claim has no author tier at all.
>
> | Tier | Witnessed by |
> |---|---|
> | `witnessed` | a passing assertion in the subject's own suite. The only evidence |
> | `summarised` | a docstring. Somebody's statement |
> | `extracted` | prose elsewhere. Somebody's statement, further from the code |
>
> Both axes survive the merge and neither replaces the other.
> Flattening them into one ranked list would make nonsense of both.
>
> ⚠️ BUT `extracted` COLLIDES, AND THE TWO MEANINGS SIT AT
> OPPOSITE ENDS OF THEIR RANKINGS. Here it is the MOST faithful tier,
> docstring bytes copied, faithful by construction. In the evidence axis it
> is the WEAKEST, a claim lifted from prose. One of the two has to be
> renamed before a single index carries both, or a reader will take the
> least reliable rows for the most.
>
> A consequence of the core pattern in section 5, worth stating because it
> is easy to get backwards: promoting a claim to `witnessed` NARROWS the
> caution set, so it is only ever assigned mechanically from a passing
> assertion, never inferred and never AI-assigned. Detecting that a check
> is VACUOUS widens, so it needs no gate.

## 4. The workflow it serves

You build repo A.  You search the warehouse and find repo B already does most of what
you need.  If B is short of something, you add it **to B** rather than forking or
copying.  If B's description turns out to be wrong, you fix the description.

Development *is* the honing process: every use of a component sharpens both the
component and its description.  versholn's SHA pinning is what makes this safe —
other consumers of B do not break the moment you extend it; they break when they
choose to upgrade, which is the right failure mode.

## 5. Reachability: the keystone

**The claim.** Compatibility, testing and dependency weight are all properties of the
*paths actually reached*, not of whole repos.  Python cannot be analysed soundly, but
it can be analysed *closely* — and where the analysis falls short, a human augments it.

### Why this works at all: `check_imports` is the enabling constraint

Ordinarily, reachability would say nothing about dependencies, because Python executes
imports eagerly at module import time: one `import requests` at the top of a module and
the dependency is real the moment you touch anything in that file.

versholn **bans module-level third-party imports** (`check_imports`).  Third-party
imports are therefore *function-local by policy*.  And so:

> the reachable subgraph determines the true dependency set.  A dependency is not real
> unless you call the function that imports it.

Depending on a forty-dependency host repo costs nothing if the code actually reached
inside it touches only the standard library.  The rule looked like a startup-cost
optimisation.  It is in fact the enabling constraint for the whole factory.

CodeIntel records imports in `import_observation`, each carrying the **module** it names
and the **position** it sits at — `module`, `class` or `function`.  `module` and `class`
both execute at import time; only `function` defers.  `codeintel check-imports` enforces
the rule from that table.

> **Corrected 2026-08-01.**  This section previously read *"CodeIntel already records
> function-local imports (`symbol_observation`) — the missing piece is a call graph."*
> That was true and badly misleading.  `symbol_observation` recorded function-local
> imports **and nothing else**: module-level imports were never captured at all, and it
> stored the *bound name* rather than the module, so `from pathlib import Path` recorded
> `Path` and lost `pathlib`.  An enforcing query written against it would have run green
> **vacuously**, over a table structurally incapable of holding a violation — and by the
> handoff ordering below, versholn's real lint would then have been deleted on the
> strength of that green.  A check that cannot go red is not a check; it is a false
> guarantee, and it would have removed the guard on the constraint this whole section
> calls the foundation of the factory.  Hence `check-imports` is mutation-tested: the
> harness plants a violation and requires the lint to catch it.

The missing piece for reachability remains a call graph good enough to make imports
transitive — but note that **first-party detection is not yet settled** (below).

### What a reachable set makes computable

From one query, given an entry point:

* **the true dependency footprint** — the union of function-local third-party imports
  over everything reachable.  That, and not the host's declared requirements, is what
  must be pinned;
* **the tests that matter** — those covering the reachable subgraph.  Repo B's 400
  tests are not the consumer's problem; the 20 covering what it reaches are;
* **extractability** — a component whose reachable closure is stdlib-only can be lifted
  out, or depended upon, for free.

### The safety property — LOCKED

> **The reachable set must be an OVER-approximation.  Where the analysis is unsure it
> must widen, never narrow.**

This follows from the admission that the analysis is imperfect, and from how the result
is used.  If reachability claims "these 20 tests suffice" and it *missed* an edge, the
product ships green on a path no test ever exercised — a silent failure, and the worst
kind, because the entire point was to trust the answer.

An over-approximation costs extra tests and a fatter pin set.  An under-approximation
costs correctness.  The errors are not symmetric, and Python offers many ways to
under-approximate: `getattr`, dynamic dispatch, registries, plugins, decorators, duck
typing.

Therefore every call edge records **how it was known**:

| Provenance | Meaning | Sound in which direction? |
|---|---|---|
| `resolved` | statically bound with confidence | — |
| `unresolved` | a call was seen but could not be bound; fallback is "could reach anything in the target module" | widens |
| `inferred` | an AI read the code and suspects this edge | widens |
| `observed` | the edge was seen to fire at run time | widens (see below) |
| `asserted` | a human supplied the edge | widens |

Any function containing dispatch the analyser cannot follow is flagged as such.  A
reachability query crossing an unfollowable call must widen (to the enclosing module) or
refuse to prune and say so.  **It may never quietly return a smaller answer than the
truth.**  This is the same ethos as `_read_peer_index`, which returns "cannot tell"
rather than guessing.

### THE CORE PATTERN: direction of travel decides who may act — LOCKED

The safety rule is not about *who* supplies a fact.  It is about **which way the fact
moves the reachable set**.

| Operation | Effect | Who may do it |
|---|---|---|
| **Add an edge** | *widens* the set | anyone — static analyser, AI, runtime trace, human.  **Fully automatic, no gate.**  The worst outcome is excess caution: more tests run, a fatter pin set. |
| **Resolve a call site** to a definite target set — collapsing the `unresolved` fallback from "anything in that module" to a finite list | *narrows* the set | **proposal only.**  Requires human acceptance, or must be marked such that every answer depending on it declares its own reduced soundness. |

An AI that continuously hunts for missing, obscure linkages and adds them therefore needs
**no gate at all** and can run forever: discovery of a *missing* edge is always a
widening.  The dangerous operation is the mirror image — pruning or resolving — and if a
model gets a resolution wrong, the pruned test set silently stops covering reality and
there is no symptom until production.

This is the same rule already reached for descriptions (§3): **AI proposes, human
accepts, tiers stay distinct.**  It has now fallen out independently in two places.  It
is the core pattern of the system, not a local precaution.

### Run-time observation: a fourth source of edges

versholn already *runs* the code — it boots environments and runs tests.  Call edges can
therefore be **observed**, not merely inferred.  This is empirical linkage, and it is the
same philosophy as empirically-recorded compat: do not derive it, watch it happen.  It is
the natural cure for the obscure dispatches no static analyser will ever follow.

The two sources compose rather than compete, because they fail in opposite directions:

* **static analysis over-approximates** — it may include edges that never fire, which is
  safe;
* **run-time observation under-approximates** — it *proves* an edge exists, but seeing no
  edge proves nothing, since only the exercised paths were observed.

Hence observed edges may **widen**, and may confirm a suspicion, but may **never narrow**.
*"We never saw it fire"* is not evidence that it cannot.

### The instrument: audit the static analysis against what actually loaded

The cheapest and sharpest form of run-time observation is to record, after a run, which
Python modules were **actually loaded**, and compare that against what the static analysis
predicted was reachable.

|  | Meaning |
|---|---|
| **loaded, but not predicted** | the analyser was wrong **in the dangerous direction** — something was imported that reachability said could not be reached.  This is the obscure-linkage alarm, and it is ground truth, not inference. |
| **predicted, but not loaded** | the over-approximation is loose here.  Harmless; informative about where pruning is leaving value unclaimed. |

Three properties make this the right instrument:

1. **It detects the only fatal error class.**  Over-approximation is merely expensive;
   under-approximation is fatal.  This catches under-approximation directly.
2. **It is nearly free.**  `sys.settrace` costs an order of magnitude in runtime.  Imports
   happen once and are cached, so observing them costs approximately nothing.
3. **It needs no gate.**  A linkage discovered this way is a *widening* signal, so by the
   core pattern above it may be applied automatically and continuously.

**Module granularity is the right granularity — not a limitation.**  You pin *packages*,
not functions.  Which means the dependency footprint **need not be derived from the call
graph at all**: run the product, record what loaded, filter to third-party, and that *is*
the true dependency set for the paths exercised.  Static reachability supplies the safe
upper bound; the module scan supplies the measured set.  The call graph earns its keep for
*test selection* and *extractability*, where function-level structure is genuinely needed.

**Use an import hook, not a `sys.modules` diff.**  A before/after diff yields a flat set.
An import hook (`sys.meta_path`) yields the same information *plus attribution* — which
module triggered which import — at the same negligible cost, since it fires only on
genuine, uncached imports.  One mechanism then serves three purposes: `check_imports`
enforcement, dependency footprint, and analyser audit.

### By-product: compat entries computed rather than curated

Loaded third-party modules + their installed versions + "the tests passed" **is a
compat.json entry**, generated as a side effect of the run that proved it — and it is
*minimal*, recording what was actually loaded rather than everything that happened to be
installed.  The empirical compat model currently depends on a human noticing that a
combination worked.  This produces the record automatically.

### Caveats to build in from the start

* **Harness noise.**  At exit, `sys.modules` contains pytest and everything it dragged in.
  The baseline must be taken *after* the harness loads and *before* product code runs, or
  every compat record is polluted with test-only dependencies.
* **Import is not use.**  A function-local import that ran but whose result was never used
  still appears.  Harmless for pinning; mildly misleading for reachability.
* **It stays an under-approximation.**  Only the exercised paths were seen.  Observed
  imports may widen and may confirm; they may **never** prune.

### Asserted and inferred edges are curated data

A human-supplied call edge — *"this registry dispatches to these three handlers"* — is
the same **kind** of object as a corrected description (§3): a judgment made with the
code in front of you, which no analyser can reproduce, which accumulates slowly, and
which a rescan must be structurally incapable of destroying.  Same tier, same
protection, same backup urgency.

### Consequence for the roadmap

Roadmap step 6 ("import observations, then delete versholn's `check_imports`") is not
mere cleanup — it removes the redundancy that makes the keystone computable.  But
"delete `check_imports`" must not be misread, and an earlier draft of this section did
misread it.

`check_imports` is **two things** wearing one name:

* **the rule** — "no module-level third-party imports."  This is the enabling constraint
  (above, and `VERSHOLN.md` §11).  It stays.  Forever.
* **the tool** — versholn's function that re-walks every `.py` with `ast` to *find*
  violations of the rule.  A lint.  This is the "weed" (`VERSHOLN.md:56`) step 6
  removes.

The roadmap deletes the **tool**, not the **rule**.  It is a *relocation of enforcement*,
not an abolition of it.  CodeIntel already parses every file and records imports; it
needs only to record each import's **module-level-vs-function-local position**, and then
the lint *becomes a SQL query* (`WHERE import_is_module_level AND module_is_third_party`)
over data it already collects.  versholn's separate `ast` re-walk is then pure
duplication, and "CodeIntel absorbs, versholn sheds" (`VERSHOLN.md:44`) deletes it.

**The one real risk is an enforcement gap during the handoff.**  If versholn's lint is
deleted before CodeIntel's query exists and runs in CI, nothing checks the invariant in
between, and a stray module-level import can creep in and silently break the per-path
dependency model.  So the ordering is load-bearing:

> **First** CodeIntel records module-level position and the enforcing query runs green in
> CI; **then** versholn's copy is deleted.  Never the reverse.

**Green is necessary but not sufficient — the query must also be able to go red.**  See
the correction above: the ordering guard is satisfiable vacuously, and was.  Before
deleting versholn's lint, require both that `check-imports` passes on the repo *and*
that it fails on a planted violation.

### OPEN: what counts as first-party?  — blocks deleting versholn's lint

`check-imports` exempts three things: relative imports, the standard library, and the
repo's own **top-level** module names.  Run across the workspace, seven of nine repos
pass; the two failures expose that the third exemption is too narrow, in two distinct
ways:

* **A sub-package on `sys.path`.**  `geo_tools` reports `app` seven times.  `app` is its
  own code — `roof_overlay_prototype/app/` — but it is not a *repo-root* entry, so the
  top-level-names test does not see it.  It becomes importable because that directory
  lands on `sys.path` at run time.
* **A sibling repo.**  `geo_tools` reports `versholn`.  versholn is first-party to the
  *constellation* and is the bootstrap every repo is expected to import; it is simply
  not first-party to `geo_tools`.  `Workspace` already knows every repo's top-level
  names — `collisions` computes exactly that — so the constellation-wide answer is
  available and unused here.

Both are **over**-reports, so the lint fails safe: it cannot silently pass a real
violation.  But a lint with known false positives cannot be put in CI, and CI adoption is
the precondition for deleting versholn's copy.  Settle first-party scope — repo-root
only, repo-wide, or constellation-wide — before that handoff.

## 6. The behavioural hash — why the static call graph is load-bearing

The call graph is not merely an optimiser for test selection.  It carries three loads:

1. **Behavioural (clean/dirty) hashing** — a function's hash depends on the hashes of its
   callees.  This is what makes staleness *propagate*.
2. **Debuggability** — a queryable, human-augmentable linkage graph.
3. **Export** — dynamically extracting a reachable set of code from a repo for
   production/distribution (§6.4).

### 6.1 The hash

    h(f) = H( normalised_body(f), h(callee₁), h(callee₂), … )

A Merkle DAG over the call graph.  Change a leaf, and every transitive caller goes dirty,
precisely and automatically — which is what targets description regeneration and test
re-runs at exactly the functions whose behaviour actually moved.

`entity_hash` already carries a `hash_kind` column (`body_sha256`, `signature_sha256`), so
this slots in without a schema change to the table.

**This also settles the schema break.**  The behaviour hash *is* the content-derived ID
that §4 of `CODEINTEL_VERSHOLN.md` wanted.  Identity by behaviour, not by autoincrement.

### 6.2 Cycles — must be designed in, not discovered

Recursion and mutual recursion make a naive Merkle hash undefined.  Condense **strongly
connected components**: hash each SCC as a *unit* — over the sorted normalised bodies of
its members, plus the hashes of the edges leaving the SCC — and give every member that
hash.  The condensation is a DAG, so the recursion terminates.

### 6.3 Normalise before hashing

If the hash is taken over raw body text, then a `black` run, a comment fix, or a local
variable rename dirties the function, cascades to every transitive caller, and bills an
LLM re-description of most of the warehouse.

**The hash must be over a normalised AST** — formatting and comments stripped.  What
counts as behaviour-preserving is a real decision to be made deliberately (are docstring
edits behavioural?  local names?), not inherited by accident from `str.encode()`.

### 6.4 Over-approximation is safe here, but it is *expensive* — and that is the economic
case for the assertion layer

A spurious *dirty* is safe: you regenerate something that did not need it.  The locked rule
(§5) survives intact.

But the cost is real.  An `unresolved` call site whose fallback is "could reach anything in
that module" makes the caller's behaviour hash depend on **the whole module**.  Any
unrelated edit anywhere in that module dirties the caller — and cascades upward through
every transitive caller above it.  *One* unresolved dispatch in a hot path can dirty half
the warehouse on every commit.

So resolving a call site does not merely prune tests: **it stops the hash cascade.**  It
converts a recurring bill into a one-off assertion.  This is the strongest economic
argument yet for the AI-maintained linkage layer — and it means the *granularity of the
`unresolved` fallback* matters a great deal.  "Anything in that module" may be too brutal;
something narrower but still sound is worth designing.

### 6.5 TWO hashes, not one — LOCKED

| Hash | Closure over | Decides |
|---|---|---|
| **behaviour** | your code only | whether a generated **description** is stale |
| **environment** | behaviour hash + the pinned versions of every third-party module in the reachable set | whether a **test result** — and therefore a **compat entry** — still holds |

Upgrading `requests` 2.31 → 2.32 does **not** change what your function does, so it must
not invalidate its description.  It **does** invalidate "the tests passed."

Collapse the two and you either re-describe the world on every dependency bump, or you go
on trusting a test result that a dependency bump has quietly invalidated.

### 6.6 Export is a build artifact, not a source refactor

Computing the closure from an entry point and emitting only that code is **tree-shaking**.
Repo B is never carved up: it stays exactly as it is, you *depend* on it during
development, and at production time you emit a distribution containing only the reachable
closure — with a minimal dependency footprint by construction.

The over-approximation rule lands exactly right here: an over-approximated export is merely
**fat**; an under-approximated one is **broken at run time**, missing code, in production.

---

# Open questions

## Q1. Reuse by dependency, or reuse by extraction?  — **RESOLVED: the fork was false**

**Both, at different times.**  Depend during development; extract at build time (§6.6).
The same call graph does both, and repo B is never carved up.

Two supporting facts, from §5 and §6:

* dependency *weight* is per-path, not per-repo — `check_imports` guarantees third-party
  imports are function-local, so an unreached dependency is not a real dependency;
* a component whose reachable closure is stdlib-only **leaves the compatibility space
  entirely** — no pins, compatible with every combination forever.

CodeIntel's job is to supply the evidence (reachable closure, dependency footprint,
extractability), and to *emit the export*.  It never mutates a source repo.

Consequently the earlier sub-question — "should CodeIntel ever move code?" — is answered:
**no.**  It emits; it does not refactor.

Two readings of the mission, and they build different factories.

* **By dependency.**  Repo B stays where it is and grows by accretion as consumers
  need more of it.  Over time the large repos slowly *become* libraries.  Reuse is a
  pin plus an import.
* **By extraction.**  The warehouse actively *harvests* good components out of their
  host repos into small dedicated ones.  "Buried in a large repo" is a condition to
  be cured, not merely indexed around.

My current assumption: **by dependency** — because "I add what I need to repo B"
describes growing B in place, not lifting code out of it.

Why it matters: extraction makes CodeIntel a *refactoring* tool that must track
provenance of moved code, and makes the component boundary a first-class object.
Dependency makes it a *discovery* tool over repos as they stand.  Nearly everything
downstream differs.

## Q2. Who is the catalogue's user?  — OPEN

A human at a prompt, or an AI agent mid-build deciding what to reuse?

The existence of TextCallable suggests the latter is the real target.  If so, the
interface must be structured, ranked and token-cheap, and must state what may and may
not be trusted — which means **the agent contract stops being documentation and
becomes the product**.

> ### RESOLVED (measured) 30 Oct 2026: an AI agent mid-build
>
> Measured on cold subagent trials against a repo's own contract index.
> The agent, not the human, and the conditional above therefore fires: the
> agent contract IS the product.
>
> Three figures decided it.
> An agent's fifteen retrieval calls produced 8,197 tokens of content while
> the agent spent 66,016, so 87% of the bill was context re-sent across
> turns, which makes **turns** the unit of cost rather than answer size.
> Ingested bytes fell 69%, and the share of agents that opened source fell
> from 96% to none.
> That last figure moved on **one sentence** of header text telling an agent
> when it had enough and could stop, which outperformed every structural
> change tried.
>
> ⚠️ The caveat, recorded because it undermines the strongest of
> the three. "87% was re-sent context" counts GROSS tokens. Under prompt
> caching, re-sent context is cheap and the turns-are-the-bill conclusion
> weakens considerably. The ingested-bytes and source-reading figures hold
> either way; the turn arithmetic needs re-measuring against BILLED tokens
> before it is leaned on.
>
> What this does not answer is Q3, and the two were always linked: an agent
> that finds a component still has to compose it. The most reproduced
> failure in the trials was neither finding nor understanding but ORDERING,
> where agents called a verb before its precondition.

## Q3. Reuse by calling, or reuse by copying?  — OPEN

If an agent finds a component, does it take a dependency on that repo, or paste the
code?  Pinning and TextCallable both point at *calling*.  Calling across 163 repos
means a real dependency graph — and it is why "who already depends on B?" becomes a
routine question, which CodeIntel cannot answer today (the agent contract explicitly
forbids trusting the call graph, §4).  That is what roadmap step 6 (import
observations) is really for.

## Q4. What does "hypertested" mean operationally?  — OPEN, **and promoted**

Originally listed as a side concern.  It is not: **it is the foundation the version
model stands on.**

versholn records combinations of versions *observed to work* — it does not solve
constraints, it remembers successes.  That is strictly better than a solver (declared
version ranges are conservative fiction, and solvers reject far more than reality does),
but it is only as good as what "works" *means*.  If "works" means "it imported and did
not crash on the one path I happened to run", a compat entry records very little.

**"Works" must mean "the tests passed."**  And per §5, the tests that must pass are those
covering the **reachable subgraph**, not the host repo's whole suite.

CodeIntel records **nothing** about tests today: not their existence, not their coverage,
not whether they pass.  So the index cannot currently express either the single most
important property of a reuse candidate, or the evidence underwriting a compat entry.

Open: does "works" already mean "tests passed" in practice, or is it looser today?

## Q5. Scale and cost of the generation pass.  — OPEN

How many functions across the ~163 repos?  It decides whether the generation pass is a
weekend or a serious budget.  Content-hash deduplication helps a great deal (an
identical helper vendored nine times is described once), but real numbers are needed
before proposing a model.

## Q6. Languages.  — OPEN

Python and SQL are what the extractors handle.  Is the warehouse Python-only, or is
that merely where it started?

## Q7. Are all repos yours to write to?  — OPEN

The "add it to B" workflow assumes yes.  If some repos are third-party or read-only,
the factory needs a different answer for those.

## Q8. The two-hash split.  — OPEN, and cheap now / expensive later

§6.5 proposes **two** hashes rather than one:

* **behaviour** — closes over your code only.  Decides whether a generated *description*
  is stale.
* **environment** — behaviour + the pinned versions of every third-party module in the
  reachable set.  Decides whether a *test result*, and hence a *compat entry*, still holds.

The argument: bumping `requests` 2.31 → 2.32 does not change what your function *does*
(so its description stands), but it certainly invalidates "the tests passed."  Collapse
the two and you must either re-describe the warehouse on every dependency bump, or go on
trusting a test result that a bump has quietly invalidated.

Confidence is reasonably high — but this is exactly the kind of decision that is cheap
today and very expensive to unpick once a hundred thousand functions have been hashed one
way.  **Decide it deliberately before the first hashing pass runs.**

Sub-question: are two enough?  A third — an *interface* hash over the signature alone —
would let a caller distinguish "my callee's guts changed" (retest me) from "my callee's
contract changed" (my own description may now be wrong too).

## Q9. Normalisation: what counts as behaviour-preserving?  — OPEN

The hash must be taken over a **normalised AST**, not raw body text (§6.3), or a single
`black` run cascades through the call graph and bills an LLM re-description of most of the
warehouse.

But *what* to normalise away is a judgment with teeth:

| Change | Behaviour-preserving? | Current position |
|---|---|---|
| whitespace / formatting | yes | strip |
| local variable rename | yes | strip (α-rename locals to canonical positions) |
| docstring edit | yes — and if descriptions live in the DB, the source docstring is not even the artefact | strip |
| **comment edit** | yes at run time — **but comments carry the considered approach** (§1).  If comments are ever indexed, a comment change becomes *semantically* meaningful while remaining behaviourally inert | **unresolved** |

That last row exposes the real question: **are the behaviour hash and the
description-staleness hash the same hash at all?**  Behaviour is what the code *does*.  A
description is what the code *means* — and meaning can move when behaviour does not.  If
they diverge, that is a third hash, not a tweak to the first.
