# Review comment categories

An audit of what review comments on Spark PRs actually say — frank's own draft
findings on one hand, and real reviewer comments on the other — grouped into
categories, with a focused prompt for each and a note on which are better done
as a deterministic rule than an LLM pass.

The point: spend the model where humans spend their attention, and spend a
**rule** (not a token) where the answer is mechanical. Spark already runs
scalafmt/scalastyle, MiMa, and CI, so frank posting what those tools post is
noise the operator rejects one draft at a time.

## Corpus

- **Agent findings:** 44 draft findings across apache/spark (37), spark-upgrade
  (4), fighthealthinsurance (3), generated 2026-10.
- **Human comments:** 222 comments on 32 recent apache/spark PRs (169 inline,
  53 conversation), bots filtered. **Caveat:** recent Spark PRs are now heavily
  reviewed by an AI reviewer ("Omnigent on Databricks", requested by
  committers) whose inline comments follow a distinct **bold-lead + `Nit (P3)` /
  `Non-blocking (P2)`** house style. Those are counted separately from the
  clearly-human conversational comments below, because they inflate the
  "correctness" and "test" buckets well past what unaided humans write.
- **HyukjinKwon agreed-corpus (2026-10-22):** 431 inline review comments by
  HyukjinKwon on apache/spark PRs touched in the past month; 199 of them drew
  an agreement signal (a reply that says done/fixed/addressed/good point, or a
  👍). Those 199 are the ground truth for the second audit below — what a
  maintainer actually says that other people act on.

## What frank already has

`review/checks/` covers several categories: `coverage` (tests), `api_misuse`,
`pr_description`, `issue_link` (JIRA), `backport`, and `security*`. `copypasta`
(duplication) is its own backend. The gaps versus the human corpus —
correctness, concurrency/resource, edge-cases, comment-vs-code accuracy, and
design — are where reviewers spend the most effort; as of this writing they are
**implemented** as the checks `correctness`, `concurrency`, `edge-case`,
`doc-accuracy`, and `design` (enable via `llm_checks:` in project YAML). The
prompts below are those checks' prompts. The second audit added
`test-pinning`, `parity`, `config-docs`, and `error-framework`.
`test-runtime` asks what a changed test costs to run. It comes from Nicholas
Chammas's SPARK-62997 test-speed PRs rather than a corpus audit; see
[spark-test-runtime-review.md](spark-test-runtime-review.md).

---

## Category distribution

### Agent findings (44)

| Category | n | Notes |
|---|---|---|
| F. Duplication (copypasta) | 28 | ~all were cross-module false positives; now gated by directory distance |
| B. Concurrency / state | 3 | FHI stale closure, timer race, `externalRequestInFlight` |
| A. Correctness / logic | 2 | `registerSubqueries` not added to `runningSubqueries`; redundant `waitForSubqueries` |
| E. API / semantic brittleness | 2 | `indexOf` on a signature string; `rebind` assumes `HashPartitioning` |
| F. Simplification | 2 | simplify `isDatasetDataFrame`; `reduce` only matches `_ unionAll _` |
| E. Version / release targeting | 1 | configs versioned 4.4.0 vs upcoming 4.3.0 |
| I. Process | 1 | merge-conflict / rebase-needed |

Agent output was dominated by one broken mechanical check (copypasta) and a
thin tail of genuine correctness/concurrency findings — the opposite of the
human distribution.

### Human reviewer comments (clearly-human subset)

| Category | Weight | Example |
|---|---|---|
| A. Correctness / logic | heavy | "`find` picks only the first matching key…"; "years after 9999 are valid, while both Scaladocs say 0001–9999; one has to change" |
| B. Concurrency / resource / memory | heavy (Spark) | "a spill can leave the reader holding more heap than before"; "this walks the whole queue in `heldCharge()` on every batch" |
| D. Test adequacy / coverage | heavy | "only read precision 7 is exercised end to end"; "these tests only show that *some* input batch was split" |
| G. Comment / doc / description accuracy | heavy | "the javadoc says a spill can come only between two batches, but nothing checks it"; "the PR description understates what this fixes" |
| C. Edge cases / null / NaN / overflow | medium | "what about NaN, does it also need special handling?"; "`getBatchBytes` can still overflow" |
| J. Design / alternative / cross-cutting | medium | "as an alternative to editing `private[spark]` state, copy to a temp file"; "does pushing shuffle below Union affect AQE skew-join?" |
| E. API / compat / version / config | medium | MiMa, legacy-flag interactions, config versioning |
| F. Duplication / dead code / simplification | medium | "drop the loop, the iterations are byte-identical"; "this line has been a no-op since SPARK-12324" |
| H. Style / naming / formatting nit | light | "nit: rename"; spacing — **mostly what scalafmt/scalastyle already enforce** |
| I. Process / workflow | light-medium | LGTM/+1, "resolve the conflicts?", "file a JIRA and reference it", "cc @x", backport description |

---

## Per-category prompts and rules

Prompts follow the `review/checks/` house style (focused "emit when / do NOT",
one–two-sentence body, fixed `category` in the title, JSON `{"findings": [...]}`
with `{schema}`). Each category also states whether part of it is **deterministic**
— doable with a rule instead of the model.

### A. Correctness / logic  *(LLM — the highest-value gap)*

Deterministic? **No** — this is the core judgement a model is for. (Narrow
slices like "unchecked `Option.get` / `.head`" overlap linters, but the general
case is semantic.)

```
You are checking whether this pull request's change is logically correct —
whether it does what the PR says and preserves the invariants of the code it
touches. This is the comment a maintainer makes when the code will produce a
wrong result, miss a case, or break an assumption the rest of the system relies
on.

Emit a finding when:
- The change yields an incorrect result for some reachable input
- It breaks an invariant or contract the surrounding code depends on
- A condition is inverted, off by one, or matches only the first of several cases
- It silently changes behavior the PR did not intend to change

Ground every finding in the diff: name the input or state that triggers it and
the wrong outcome. If you cannot name a concrete case, do not emit it — a
speculative "this might be unsafe" is noise. Do NOT comment on style, tests,
docs, or performance. One or two sentences; no patch.
Set category to "correctness". Return {"findings": [...]} matching {schema}.
```

### B. Concurrency / resource / memory  *(LLM — the second gap, huge on Spark)*

Deterministic? **Rarely.** A few idioms are rule-checkable (a lock acquired and
not released on an exception path, an unclosed `AutoCloseable`), but reasoning
about heap held across batches or spill accounting is not.

```
You are checking this pull request for concurrency and resource-management
problems: memory held longer than intended, leaks, spill/accounting mistakes,
and thread-safety. On a data-processing engine these are where correct-looking
code fails under load.

Emit a finding when:
- Memory, a buffer, or a resource is held across a boundary it was freed before
  (a batch, a row group, a task), or freed twice, or not at all
- Memory accounting tells the manager a different amount than is actually held
- A field read or written from more than one thread has no synchronization, or a
  lock is acquired on a path that can return/throw before releasing it
- A listener or callback can run before the thing it cleans up has stopped

Name the sequence of events that triggers it (which thread, which batch, which
error path). Do NOT emit a generic "could have a race"; if you cannot trace the
interleaving, skip it. One or two sentences; no patch.
Set category to "concurrency". Return {"findings": [...]} matching {schema}.
```

### C. Edge cases / null / NaN / overflow / boundaries  *(LLM, with a deterministic slice)*

Deterministic? **Partly.** Integer-overflow idioms (`a * b` on `int` widened
late), unchecked `.get()/.head`, and missing-NaN in float comparisons are
pattern-matchable and a good candidate for a linter-style pre-pass; whether a
given boundary *matters* is the model's call.

```
You are checking this pull request for unhandled edge cases: null, NaN,
empty/one-element collections, numeric overflow, min/max boundaries, and
special values (epoch, 'today', year 9999).

Emit a finding when:
- A value that can be null/NaN/empty reaches code that assumes it is not
- An arithmetic expression can overflow its type before it is widened or checked
- A boundary (first, last, zero-length, max precision) is reachable and handled
  wrong or not at all
- A special or sentinel value is folded or compared in a way that changes meaning

Name the specific input and what goes wrong. Do NOT list edge cases that the
code or an existing guard already handles. One or two sentences; no patch.
Set category to "edge-case". Return {"findings": [...]} matching {schema}.
```

### D. Test adequacy  *(LLM — already exists as `coverage`)*

Deterministic? **The trigger, yes; the judgement, no.** "Source changed but no
test file in the diff" is a cheap gate that decides whether to *run* this check;
whether the present tests actually reach the change is semantic (already how
`coverage.py` works — keep it, this is the single best-covered gap).

### E. API / compatibility / versioning / config  *(mostly deterministic)*

Deterministic? **Largely.**
- **New config `version()` vs the current dev version** → rule: parse the
  `version("X.Y.Z")` on added `buildConf` entries, compare to the repo's current
  `version.sbt` / pom version; flag a mismatch. (This is the live "4.4.0 vs
  4.3.0" finding — make it a rule, not an LLM guess.)
- **Binary/source compatibility** → MiMa already does this; don't duplicate.
- **Public API surface changes** → rule: an added/removed `public`/`def` in a
  non-`private[spark]` file is worth surfacing deterministically.

LLM only for "this *semantically* breaks a caller's expectation" (→ `api_misuse`,
which exists).

### F. Duplication / dead code / simplification  *(split)*

Deterministic? **Duplication: yes** — `copypasta` backend (now directory-distance
gated). **Dead code / no-op: partly** — an added line that can't execute (after
`return`, a `<script src>` body, a default re-applied) is rule-checkable in the
obvious cases. **"This is now redundant given the other change": LLM.**

Implemented as the `simplification` check (third audit, 2026-10-22): the
redundancy-created-by-this-change cases above, plus the patterns the
Dongjoon-Hyun corpus added — the lockstep edit (the PR had to change the same
rule in two places), the hand-rolled copy of a utility the project already
has, the forward-only wrapper, duplicated state, and recomputed values.

```
You are checking whether code this pull request adds is redundant: a block that
duplicates existing logic, a line that has no effect, or a loop/branch whose
iterations are now identical. Do NOT restate the duplication-detector's output;
look for redundancy created by THIS change.

Emit a finding when:
- Added code is made unreachable or a no-op by the surrounding change
- A loop or branch now has identical iterations/arms after the change
- The change leaves two copies of logic that have to be kept in sync

Say what makes it redundant. Do NOT propose extracting a shared helper for code
that is merely similar. One or two sentences; no patch.
Set category to "simplification". Return {"findings": [...]} matching {schema}.
```

### G. Comment / doc / PR-description accuracy  *(LLM — a real gap)*

Deterministic? **No** (it is a prose-vs-code semantic mismatch), except the
narrow case of a comment citing a symbol/line that no longer exists. Note:
`pr_description` covers the PR body; this adds in-code scaladoc/comment drift,
which is one of the largest human buckets.

```
You are checking whether the comments, scaladoc/javadoc, and claims this pull
request adds or leaves in place actually match the code. Reviewers flag this
constantly: a doc that promises a guarantee the code does not enforce, a comment
describing the old behavior, a PR description that overstates the fix.

Emit a finding when:
- A comment or doc states a behavior/guarantee the adjacent code does not provide
- A comment describes code that the change has since altered (stale comment)
- The PR description claims a fix or scope the diff does not deliver

Quote the mismatch: what the text says vs. what the code does. Do NOT ask for
more comments where none are missing; do NOT comment on wording style. One or
two sentences; no patch.
Set category to "doc-accuracy". Return {"findings": [...]} matching {schema}.
```

### H. Style / naming / formatting  *(DETERMINISTIC — frank should NOT emit)*

Deterministic? **Yes, and owned by other tools.** Spark enforces scalafmt,
scalastyle, and Python formatters in CI. A model "nit: rename / spacing / unused
import" is pure noise the operator rejects. **Rule: suppress this category
entirely** (it is already an anti-pattern class; keep it suppressed). The only
naming comment worth making is semantic ("this name says X but it does Y"),
which belongs under G, not here.

### I. Process / workflow  *(DETERMINISTIC)*

Deterministic? **Yes — these are mechanical and frank already does several.**
- Merge conflict → `ensure_conflict_draft` (exists).
- Missing JIRA link / ticket → `issue_link` (exists).
- Backport description alignment → `backport` (exists).
- LGTM / "resolve conflicts" / "cc @x" / "ok to test" → **not review findings**;
  these are approvals, routing, and CI chatter, handled by the merge-intent and
  merge-readiness queues, not by emitting a comment.

No LLM prompt — if a process signal isn't one of the existing rules, it isn't a
draftable finding.

### J. Design / alternative approach / cross-cutting impact  *(LLM — hardest, high value)*

Deterministic? **No.** This is the "have you considered…" / "does this interact
with X subsystem?" comment. Gate it to touched-area experts via project
`review_guidance`, and keep it rare — a wrong design comment is expensive.

```
You are considering whether this pull request's approach has a problem its
author may not have weighed: a simpler or safer alternative, or an interaction
with another part of the system that the diff does not account for.

Emit a finding ONLY when:
- There is a concretely simpler/safer way to achieve the same result, named
- The change interacts with a specific named subsystem (e.g. AQE, the catalog,
  checkpointing) in a way the PR does not address

This is the rarest and most expensive comment to get wrong. If you are not
confident and specific, emit nothing. Pose it as a question a senior reviewer
would ask, naming the subsystem or the alternative. One or two sentences; no patch.
Set category to "design". Return {"findings": [...]} matching {schema}.
```

---

## Summary: where to spend the model vs. a rule

- **Rules (no LLM):** H (style — suppress), I (process — existing checks +
  queues), E-version (config version vs dev version — new rule), F-duplication
  (copypasta backend), the *trigger* for D.
- **LLM, already built:** D (coverage), E-semantic (api_misuse), G-PR-body
  (pr_description), security.
- **LLM gap checks (now implemented):** `correctness` (A), `concurrency` (B),
  `edge-case` (C), `doc-accuracy` (G-in-code), `design` (J) — matching where
  human reviewers on Spark actually spend their attention. Enabled on
  apache/spark; each was verified live to fire on a planted bug and to return
  an empty array on a clean PR. The second and third audits added
  `test-pinning`, `parity`, `config-docs`, `error-framework`, and
  `simplification` (F).

---

# Second audit: the HyukjinKwon agreed-corpus (2026-10-22)

431 inline comments by HyukjinKwon on Spark PRs in the month to 2026-10-22;
199 drew an agreement signal — a non-author reply saying done / fixed /
addressed / good point / applied, or a 👍 on the comment. Those are the
comments that changed the PR, so they are the ones worth automating. Rough
weights (comments can fit two buckets; the percentages are of the 199):

| Bucket | Weight | New check | Example pattern |
|---|---|---|---|
| The test doesn't pin the change | ~40% | `test-pinning` | "if the guard were reverted, every test would still pass"; "no test reaches the recursive arm"; "the assertion only checks `isDefined`, so a wrong-but-defined tree passes"; "every value is null, so a swapped lookup is invisible"; "the only covering test is skipped in Connect mode" |
| Semantic correctness | ~18% | (existing `correctness`) | "only a bare float attribute is exempt — `f > 1.5` is analyzed as `cast(f AS DOUBLE)`"; "counts the fraction twice for pre-1970 datetimes" |
| Comment/doc vs code | ~13% | (existing `doc-accuracy`, prompt sharpened) | "read literally, this says the opposite of what the test checks"; "the docstring cites `BasePandasGroupExec.resolveArgOffsets`, no such class exists"; "'otherwise' reads as the opposite of the code" |
| Concurrency / resource / process lifecycle | ~8% | (existing `concurrency`) | "this wait can block forever when run on the writer thread itself"; "a SIGKILLed launcher runs no shutdown hook, so the worker orphans" |
| Dual-surface parity | ~5% | `parity` (new) | "the classic Py4J converter still drops `fold`, so classic and Connect disagree on the repeated hour"; "the parity suite skips `test_checkpoint`"; "JDK parity claim — `Double.toString` is shortest-digit only on JDK 19+, Spark runs 17" |
| Config ↔ docs / versioning | ~4% | `config-docs` (new) | "user-facing conf missing from `docs/configuration.md`"; "`.internal()` conf the docs tell users to set"; "since-version should be 4.4.0, this ships first in branch-4.x" |
| Error-framework hygiene | ~2% | `error-framework` (new) | "removes the last caller of `_LEGACY_ERROR_TEMP_3152` but leaves the entry in error-conditions.json"; "a client mistake maps to `INTERNAL_ERROR`" |
| Suite hygiene / placement / drive-by diff | ~5% | none (style; the anti-patterns own it) | "move the test next to its fixture"; "restore the blank line so the guide diff only adds the note" |

The headline: the dominant agreed comment is not "add a test" but **"the test
you added does not pin the change"** — revert-survival, wrong-path coverage,
vacuous assertions, skipped modes. The `coverage` check asks whether a test
reaches the new path; `test-pinning` asks whether the suite fails when it
should. They are separate passes on purpose.

The four new checks follow the existing house style (emit-when / do-NOT, one–two
sentence body, fixed category in the title, `{"findings": [...]}` with
`{schema}`). `config-docs` and `error-framework` inject the project's
`review_guidance` (the versioning and error-framework conventions are
project-specific); `test-pinning` injects `test_expectations`; `parity` is
guidance-free (the surfaces are named in the diff).

## Live watch (2026-10-22) and what it changed

The four checks, the glm-5.2-max reviewer (GLM-5.3 is not on any endpoint this
box reaches; 5.2-max is the newest GLM cursor-agent offers), and the judge were
watched on apache/spark #59298 and #59403 end to end. What the watch caught:

- **A dead reviewer read as clean.** codex's login 401s; it retries, prints the
  error to stderr, exits 0 with no stdout — and was recorded as an `ok` review
  with no findings on every PR. Exit-0-with-no-stdout now raises: the prompt
  requires "Review completed" or finding blocks, so silence is a failed run,
  and the auth-failure advice names the fix.
- **The worker's own INFO log never reached the log file.** `python -m
  franktheunicorn.worker.runner` runs the module as `__main__`, whose logger
  sits outside the `franktheunicorn` hierarchy and inherits the root WARNING
  level — every startup verdict, per-reviewer outcome, and cycle summary was
  dropped. Fixed with an explicit logger name.
- **Review context was dead on Spark.** `per_file_token_cap` skipped any file
  over the cap whole — on a monorepo that is every interesting file (types.py
  is ~10x the cap), so `full_file_context` was 0 chars; the llm_checks path
  never passed `repo_path` at all; and the import resolver had no candidate
  path for Spark's `python/pyspark` layout. Over-cap files now contribute a
  window around the diff's hunks (padding shrinks first — the changed lines
  are the point), over-cap imports contribute their head, and the checks get
  the same context as the main pipeline. On #59298 that took the checks from
  0 to ~6K chars of changed-region context plus ~22K of first-party imports.
- **The judge's tier-A re-ask had no cap.** qwen3.8-27b routinely answers only
  the first comment of a batch; the unruled tail is re-asked one-on-one at
  ~the batch call's cost each, and on a bad PR that is most of the batch.
  `judge.max_reask` (default 5) now bounds it; past the cap an unruled finding
  is kept, since silence is never a rejection.
- **Division of labour, confirmed.** The deep cross-file findings (the classic
  `DatetimeConverter` still using `time.mktime`, so classic and Connect
  disagree on the repeated DST hour) came from the checkout-reading agents
  (grok found it, at the exact spot); the diff-level checks own the
  diff-visible categories. A sibling 3600 lines outside the excerpt window is
  not a qwen-with-a-diff finding — the parity prompt still asks for it (naming
  the file and symbol is exactly the corpus's comment), but in practice the
  model only delivers when the diff itself shows both surfaces; everything
  past the window is the agent lane's job.

---

# Third audit: Dongjoon-Hyun and holdenk agreed-corpora (2026-10-22)

Same method, two more reviewers, one question each time: what do they catch
that frank does not?

## Dongjoon-Hyun (282 PRs, 1907 inline comments, 1249 agreed)

His agreed volume is 6x HyukjinKwon's and spreads differently. The bulk maps
onto the checks the second audit built (test-pinning, doc-accuracy, parity,
semantics all confirm at scale), with three things frank did not have:

| Bucket | Weight | What it actually is | Disposition |
|---|---|---|---|
| "Not earning its keep" | ~18% | Not style nits — the comment names a specific redundancy: a condition the change made always-true, a wrapper that only forwards, a hand-rolled copy of a utility the project already has (`Uninterruptibles.awaitUninterruptibly`, the suite's own fixture), state duplicated with a sibling, a rule the PR had to edit in two places, a value recomputed per call | **`simplification` check (new)** — category F of the original audit, drafted in this doc but never implemented until two corpora asked for it |
| CI-matrix test portability | (inside test buckets) | A test that passes the default job and fails a scheduled one: non-ANSI mode, Connect-only packaging, Janino message wording under the JDK-backend build, a `pyspark.zip` guard that skips in every CI job, branch-default confs on backport | **`test-pinning` emit-case (new bullet)** — name the configuration axis and the dependence |
| Parallel bookkeeping | (inside build/parity buckets) | `pom.xml` dependency added but `dev/sparktestsupport/modules.py` not; a Python module added to classic `setup.py` but not the connect client's packaging list, so the Connect-only CI job fails; a workflow calling a secret the referenced workflow no longer declares | **`parity` emit-cases (new bullets)** — build/packaging files are dual surfaces too, and so is "handle X the way the sibling handles the analogous case" |
| Released-config behavior change | (inside config bucket) | "this conf shipped in 4.2.0 and this PR changes what it does" — a user who enabled the old behavior sees silent change | **`config-docs` emit-case (new bullet)** |
| Unbounded silent waits | (inside semantics bucket) | "This wait has no time bound, ignores interrupts, and logs nothing" | **`concurrency` emit-case (new bullet)** |
| Misleading names | (inside nit bucket) | A local helper named like a sibling method it must NOT be used interchangeably with; a format-agnostic comment naming a bloom-specific hash | **`doc-accuracy` emit-case (new bullet)** — a name is text; if it says X and the code does Y, that is a doc mismatch |

Cross-PR interactions ("this copy and #59332's are no longer the same class",
"merge order with #59282, still open", "this spot now conflicts with master")
are real in his corpus but need cross-PR state a per-PR check does not have;
the merge-conflict rule and the backport check own the mechanical slices.
Not automated; noted here so the next audit does not re-discover them.

## holdenk (35 PRs, 24 inline comments, 7 agreed)

Small corpus, hers by design — frank is modeled on her voice, and the
`REVIEWING_GUIDANCE` already carries several of her patterns (release
targeting, string-conf validation, config-vs-param, deferral with a JIRA).
What it added:

- **Definition drift** — "numeric is 'an unknown numeric type' here but the
  tightest of them elsewhere; that changes the logic needed in both
  functions." The same term defined two ways, the change follows one. →
  `parity` emit-case.
- **Graceful degradation that doesn't degrade** — "we're going to warn and
  then throw a hard error, but we just want to warn and keep going." →
  `correctness` emit-case.
- Confirmation at n=1 of the value of everything else: her one comment on
  #59403 is the `ArrowAggregatePythonExec` parity gap (Hyukjin's corpus found
  the same one), handled her way — non-blocking, follow-up JIRA filed so it
  is not lost.
- One of her comments ("add a test for the executor path") is signed
  *Generated with assistance of franktheunicorn* — she is already posting
  frank's drafts on PRs, which makes closing these gaps self-reinforcing.

## What changed in the checks

- New: `simplification` (registered, known-listed, category word, tested).
- Sharpened prompts, each pinned by a test so a rewrite cannot drop it:
  `test-pinning` (CI-matrix portability), `parity` (bookkeeping files,
  analogous-case handling, definition drift), `config-docs` (released-config
  behavior change), `correctness` (warn-and-keep-going), `concurrency`
  (unbounded silent waits), `doc-accuracy` (misleading/shadowing names).

Watching the new check live caught two transport bugs in the checks path,
both now fixed and tested:

- **Empty completions read as clean checks.** llm.apache.org's qwen3.8 (served
  with thinking mode) intermittently returns HTTP 200 with no content — the
  same prompt succeeds and fails across calls. `parse_llm_response("")` gave
  zero findings and the check recorded `ok`: a check that never answered read
  as "the PR is fine". An empty completion now gets one retry
  (`_metered_call_with_retry`, also used by `pr-description`'s own LLM call)
  and then a loud failure. `max_tokens` on the backend was raised to 8192 for
  thinking headroom.
- **Monster diffs made the check prompt unanswerable.** #58978's diff alone
  is 400K chars; the checks' prompts were unbounded and mostly came back
  empty. The diff is now capped for the PROMPT path only (~120K chars
  budgeted against the built context, with a marker telling the model what it
  did not see) — the `scan()` checks and draft creation keep the full diff,
  because a security pre-filter that reads the diff must not be handed a
  truncated one, and the diff is re-parsed per finding for code context,
  where the marker would break the parse. (A first cut capped before
  dispatch and did exactly both of those things; the cross-review caught it.)





## Why the checks went quiet, and candidate-first (2026-11-25)

Two weeks of apache/spark reviews: every code-review check ran on ~585 PRs and
returned findings on 0-4% of them (correctness 12 PRs, concurrency 5, edge-case
12, security 0) while the main review returned findings on ~40%. There were no
parse failures and no empty completions — the model was answering
`{"findings": []}`. Replaying the exact prompts against gemma4-26b:

| Variant | Result on 5 PRs that drew 5-27 inline comments from other reviewers |
|---|---|
| As shipped (full ~119K prompt) | 0 findings, every check, 0.5-3s per call |
| One file, 20K diff, no prior comments | 0 findings, 0.3-0.8s — not a size problem |
| `response_format` off | concurrency 3/3 on one PR, 0 elsewhere |
| "analysis" field before findings | reasons, then talks itself out of every finding |
| **candidates, then rule each out** | findings on most PRs, 5-30s per call |

A sub-second answer to a 30K-token prompt is the model taking the exit the
prompt offered ("If the change looks correct, return an empty findings
array"). The candidate list showed the second failure: it names the real
problem (a field written by `send` and read by a kill thread with no lock) and
"rules it out" by quoting the code's own comment ("used from one thread at a
time") — the claim a reviewer is there to check.

What changed (`review/checks/candidates.py`):

- A check with `candidate_first = True` loses its empty-array exits and must
  list 3-6 candidates (`where`, `trigger`, `outcome`, `ruled_out_by`) before
  its findings. A candidate with no quoted line against it, or with only a
  comment or docstring quoted against it, is promoted to a `nit` finding
  unless a model finding within 5 lines covers it; an outcome that dismisses
  itself ("so this is safe") is not promoted.
- The judge now screens check findings too, once per PR across all checks.
  Calibration and the judge took 23-27 raw findings per PR down to ~4.
- `agent_runs["check:<name>"]["candidates"]` records how many candidates a
  check considered, so `findings: 0, candidates: 4` (looked, ruled each out)
  reads differently from a check that never engaged.
- When a diff is truncated, source files go first, then docs/config, then
  tests (`tests_first` reverses that for `coverage` and `test-pinning`).
  Diffs are in path order, so `python/` tests used to push
  `sql/core/src/main` past the cap.

New checks, for what reviewers on recent Spark PRs raise and no check owned:

- `performance` — per-row / per-batch cost the base branch did not pay, a
  value rebuilt on every access inside a loop, new default-on work, a round
  trip or heavy import moved onto a hot path.
- `compat` — restart from a checkpoint or state an earlier release wrote, a
  legacy flag a touched path ignores, existing callers getting a different
  exception or result, mixed-version client/server.
- `failure-path` — catch scope widened or narrowed against the base branch,
  a cancellation surfacing as a failure, a timeout that cannot fire, cleanup
  missing or doubled on the failure path.
- `doc-accuracy` gained three cases: wording that is true now and backwards
  after merge ("master", "before this change"), user docs dropping a
  condition the code or its error message states, and doc examples that do
  not produce what the text says.

A second pass over the same comments found five more buckets no check owned,
each now a candidate-first check:

- `type-semantics` — widening, precision/scale, a representation (compact vs
  wide) that holds only for the tested values, time-zone conversion collapsing
  instants, types inferred from values (an empty list), type flags such as
  null-intolerant that disagree with the code.
- `plan-rules` — a change aimed at a shape an earlier batch already rewrote,
  a node trait a later rule reads left at its default, work moved to another
  phase (an error at optimization time, a strict val evaluated per copy).
- `platform` — another supported OS (Windows `select` on a pipe), a platform
  limit reachable in a reused worker, state inherited from the parent process.
- `observability` — a log written at a level that is off by default, a metric
  that counts replaced or retried work, a listener created on a query thread.
- `build-wiring` — a new test or example no module map runs, an entry point
  not registered beside its siblings, a CI step picking up another job's env.

`test-pinning` also gained "the assertion depends on a setting the test does
not pin" (a second flag, a default this PR changes, a timeout-derived bound).

Spark's example config now also enables `test-pinning` (the largest bucket in
both review audits), `simplification`, `config-docs`, `parity` and
`error-framework`, which were written for it and never turned on.

Cost: a candidate-first check takes 10-30s instead of under a second, and the
gateway allows 4 calls in flight per key, so a PR's check pass now takes
minutes rather than seconds. Trim `llm_checks` per project if that matters
more than recall.

## Throughput: reviewing a day's PRs in a few hours (2026-11-26)

The gateway key's limits (from LiteLLM's response headers on llm.apache.org):
4 requests in flight, 120 requests/minute, and **500K tokens/minute counting
cached prompt tokens**. A burst over the token limit is answered 429 with a
60s Retry-After, which is why a 25-check pass on a large PR took 130-190s.
The token budget, not latency, sets how many PRs a day frank can review:
Spark runs ~80-125 distinct PRs and ~120-180 main reviews a weekday.

| Change | Effect (measured) |
|---|---|
| Check instructions after the PR, one fence nonce per PR, one warm-up call per diff scope | second and later checks reuse the prefill: 0.6s instead of 3.5s on a 40K-token PR |
| Compact candidate protocol (comment and severity on the candidate; no second findings array; 2-4 candidates) | ~700 → ~280 output tokens per check |
| `max_tokens_per_minute: 450000`, synced from `x-ratelimit-api_key-remaining-tokens` | zero 429s back to back, where there had been four 60s stalls |
| `diff_scope = "source"` for code-behaviour checks | tests are 57% of Spark diff bytes; a 50K-char PR went from ~556K to ~356K check tokens |
| Regex gates (`checks/diff_gates.py`) for config-docs, error-framework, plan-rules, platform, observability, build-wiring | ~1.9 checks skipped per PR over 30 PRs, no wrong skips against the PRs where reviewers raised those categories |
| `issue-link` not asked when there is no linked issue | one ~20K-token call per such PR |
| Input fingerprint per check (prompt + PR text + changed lines of its scoped diff) | a rebase, or a push that touches only files a check does not read, re-records the run without asking |

At ~350-450K tokens for a typical PR and ~800K for one at the prompt cap,
the 450K/minute budget reviews a typical Spark PR in about a minute, so a
weekday's reviews fit in roughly two to three hours of gateway time, less
with re-reviews served from the fingerprint.

Bundling three checks into one call was measured and not adopted: it cut
tokens 3x but the model answered for only one or two of the three checks,
and dropped findings a separate check made reliably (the Windows `select`
one on PR 60873).
