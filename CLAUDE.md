# CLAUDE.md

This file provides context for Claude Code when working on the franktheunicorn codebase.

## What Is This Project?

franktheunicorn is a local-first AI code review assistant for open-source maintainers. It monitors PRs across multiple projects, triages them by relevance, drafts review comments in the operator's voice, and learns from corrections. It's the third generation of a line of review tooling that started with [holdensmagicalunicorn](https://github.com/holdenk/holdensmagicalunicorn) (~2012) and [predict-pr-comments](https://github.com/franktheunicorn/predict-pr-comments) (~2018).

This is **not a hosted service**. It's a tool you clone, configure, and run locally. State lives in SQLite under `data/` and config YAML in `config/active/`.

## Architecture Overview

- **Framework:** Django (not FastAPI). Django was chosen for admin interface, ORM, and the operator's familiarity.
- **Frontend:** htmx + minimal vanilla JS. No SPA frameworks. No React. No npm build step.
- **Database:** SQLite first-class (`data/frank.sqlite3`). Postgres optional via `DATABASE_URL`.
- **Worker:** Separate daemon process that polls GitHub and runs the review pipeline. Communicates with the dashboard via shared SQLite. Resumable — safe to kill and restart.
- **LLM backends:** Anthropic (primary: Sonnet, reasoning: Opus, fast: Haiku). Pluggable — configured in YAML.
- **External data:** Dual-path for every source (API + HTML scrape). Both paths implement the same interface, return the same types, and have parallel test suites.
- **Rate limiting:** `pyrate-limiter` with SQLite bucket backend. Adaptive GitHub client reads `X-RateLimit-Remaining` headers.
- **Test execution:** Containers (rootless Docker, `--network=none`, resource-capped). Optional Firecracker support.
- **Config:** YAML files in `config/active/` (gitignored). Examples in `config/examples/`. Per-project profiles, global operator config.

## Project Structure

```
src/franktheunicorn/
  core/              # Django models, config loading, shared types
    management/
      commands/      # Django management commands + CLI entry points
  scoring/           # Interest scoring, moderation flags, blame analysis,
                     #   collaborator detection, custom scoring functions.
                     #   areas.py matches a PR against the project's
                     #   review_areas_of_interest: an entry is a sentence
                     #   (prompt text only) or a mapping with paths /
                     #   keywords / title_keywords / labels / weight /
                     #   auto_review (config.models.AreaOfInterest). Pure and
                     #   deterministic, no model: paths by signals.path_matches,
                     #   keywords case-insensitively at the start of a word.
                     #   One match feeds four things — the area_of_interest
                     #   signal, PullRequest.areas_of_interest (written by the
                     #   poller's routing step, so relabel_prs refreshes it;
                     #   the badges, the Areas of Interest tab and the digest
                     #   read it), the "this PR touches…" block in the review
                     #   and agent-CLI prompts, and, only for an area that
                     #   sets auto_review, the review gates.
                     #   merge_readiness.py is the "Almost Ready to Merge"
                     #   queue: which open PRs probably deserve an LGTM or a
                     #   merge right now. Not a PullRequest.queue value — it
                     #   cuts across the moderation queues and is filtered on
                     #   merge_readiness_verdict ("ready" / "flaky-ci" / "").
                     #   The poller fetches reviews + check runs onto the row
                     #   (review_states, ci_checks — approval_count and
                     #   ci_status existed before and nothing ever wrote
                     #   them); classify_ci splits a failing run into red vs.
                     #   "probably a flake" per check (name prior blended with
                     #   CICheckHistory); evaluate_merge_readiness is pure and
                     #   lists blockers and reasons so the detail page can say
                     #   why. Learning is transparent, not a model: every
                     #   button press is a MergeReadinessFeedback row with the
                     #   PR's feature tokens; a dismissal rate per token docks
                     #   similar PRs, a reason code that recurs three times
                     #   becomes a blocker, "the CI failure is real" counts
                     #   against the check, and a rebase we asked for that
                     #   went green confirms a flake. Candidates re-poll
                     #   hourly (a check finishing never bumps updated_at).
                     #   attention.py is who has looked at a PR and who has
                     #   been asking: one pure read of the issue comments and
                     #   reviews a refresh already fetched (poller.
                     #   _sync_attention; no model, no call of its own unless
                     #   readiness, the CI-failure pass and merge intent are
                     #   all off, and none at all with both tabs off). A
                     #   reviewer event is a comment or submitted review by a
                     #   person who is not the author or a bot; an ask is an
                     #   author comment that reads as a request for eyes
                     #   ("gentle ping", "PTAL") or @-names somebody, quotes
                     #   and code stripped first. A reviewer event answers
                     #   every ask before it, so the row keeps only the
                     #   unanswered ones (author_ask_count, author_first/
                     #   last_ask_at, the latest few in attention_detail)
                     #   beside reviewer_comment_count / reviewer_last_
                     #   activity_at. Two "To review" tabs filter on them
                     #   against the clock at page load, so a PR ages in with
                     #   no refresh and neither is a PullRequest.queue value:
                     #   "Small & Old" (small_old_q: at most max_lines
                     #   changed, opened min_age_days ago, no reviewer event
                     #   in quiet_days) and "Asking for Review"
                     #   (seeking_review_q: min_asks unanswered, the first
                     #   min_wait_days old). attention_read_at is NULL until
                     #   both reads succeeded on one refresh and both tabs
                     #   leave such a row out: "not looked yet" must never
                     #   render as "never reviewed". Thresholds are the
                     #   operator's (attention: in operator.yaml), not the
                     #   project's.
  review/            # Multi-backend LLM review pipeline, finding generation,
                     #   tone guard, anti-pattern matching, deduplication
                     #   (auto_poster.py is present but not wired — see
                     #    "Auto-posting" under Important Design Decisions)
                     #   zombie.py is the closed-PR follow-up: walk a project's
                     #   closed-but-unmerged PRs newest-first (one listing call
                     #   per 100, by `created` desc so PR numbers descend and the
                     #   lowest number examined is a resumable cursor, plus an
                     #   `updated`-sorted catch-up pass so a stale bot closing a
                     #   two-year-old PR last night is still seen), keep those
                     #   that name a JIRA ticket that is not closed, and ask the
                     #   model two questions separately — does the ticket still
                     #   make sense, did the fix — plus what the fix needs to land
                     #   today. One ZombieAssessment per PR, created `unassessed`
                     #   *before* the model is asked so the Zombie Queue tab shows
                     #   what was found even with no backend or no budget; the LLM
                     #   budget is then spent newest-first across everything
                     #   unassessed, which is what makes a run bounded and the
                     #   backlog finish. The PR rows go in with state=closed and
                     #   queue="zombie" — the one queue whose members are not open
                     #   PRs, so index()'s state filter is per tab. Dismissing
                     #   keeps the row (a re-scan skips any PR that has one), the
                     #   assessment and an OperatorAction. Never automatic: the
                     #   scan_zombie_prs sweep (targetless, bulk) is queued by the
                     #   tab's button or `manage.py find_zombie_prs --queue`;
                     #   assess_zombie_pr (per PR, interactive) is the detail
                     #   page's Re-assess. Needs the project's jira.enabled +
                     #   jira.server — without them there is no way to tell an
                     #   open ticket from a closed one, and that is the question.
                     #   ci_failure.py is the "CI Failures" queue: for an open PR
                     #   whose CI is red on its current head, say what broke and
                     #   whose problem it is, and draft one conversation comment
                     #   telling the author what to do. Not the merge-readiness CI
                     #   reading (scoring/ci_analysis.py asks "is this red run a
                     #   flake, so the PR is mergeable anyway", only for PRs
                     #   somebody approved); this asks "what should the author do"
                     #   and has no approval or green-CI gate in front of it.
                     #   A job is not a check: on Spark a PR carries one check,
                     #   `Build`, standing for a workflow run in the contributor's
                     #   *fork* (update_build_status.js), so the unit is the failed
                     #   job of that run (ForgeClient.get_commit_check_failures) —
                     #   and a root cause is not a job: nine jobs dead on one
                     #   compile error is one finding naming nine jobs. Three
                     #   layers, first answer wins: rules (project ci_failure.rules,
                     #   then the built-in Spark table keyed on build_and_test.yml's
                     #   job and step names, then a short generic one), the base
                     #   branch, and one model call per PR for what is left. A
                     #   rule-explained PR costs no model call. What the model
                     #   and rules read: each failed job's log excerpt cut at
                     #   the last `##[error]` (what follows is cleanup) with
                     #   JVM WARN/INFO chatter dropped, *and* its annotations —
                     #   GitHub's only record of a runner that died or a job
                     #   stopped at its time limit. A test reporter's check run
                     #   (Spark's `Report test results`) lists among a run's
                     #   jobs with no steps; it is `reporter`, its annotations
                     #   are every failed test of the run, and log-less jobs of
                     #   that run fold into its finding. A `run_wide` rule
                     #   (no previous sha, sync conflict) does the same for
                     #   log-less jobs at its step. Logs are spread one per
                     #   distinct failed step before a second of any. The model returns a
                     #   category, cause and fix per root cause, never the comment:
                     #   compose_comment assembles it, so the greeting and sign-off
                     #   are the project's and a log line cannot become the text.
                     #   One CIFailureAssessment per PR, pinned to head_sha and
                     #   created `unclassified` before anything is fetched; the tab
                     #   is not a PullRequest.queue value — CIFailureAssessment.
                     #   queue_q() reads the PR's live head and ci_status, so a push
                     #   or a green re-run drops a row with nothing to clean up.
                     #   Three tabs over those rows, all in the "To review" group,
                     #   split on CIFailureAssessment.lane (lane_for, written with
                     #   the findings). "CI: Real Failures" (ci-failures): one
                     #   real, setup or unknown finding, and every row not
                     #   classified yet. Of the rest, "CI: Bad Base" (ci-bad-base)
                     #   when a finding is pre-existing, else "CI: Likely Flakes"
                     #   (ci-flakes). A bad-base panel reads the cited branch-CI
                     #   incidents live (base_state: red / fixed / unknown) and
                     #   offers "Ask for a rebase" (compose_rebase_request, posted
                     #   through the normal Post path and its live re-read) and
                     #   copyable `gh pr update-branch` commands (rebase_commands).
                     #   A resolved incident a row already cites for this head
                     #   still explains it on re-classification — the text
                     #   becomes "green again, rebase now" — so the base going
                     #   green does not send the row off to be re-explained.
                     #   ci_failure.enabled gates only the per-cycle pass (database
                     #   work: sync rows, queue classify_pr_ci at bulk priority, up
                     #   to max_per_run); the tab's "Find failing PRs" and the
                     #   per-PR button are their own consent. Posting re-reads the
                     #   PR live first (open, same head, still red). Learning is the
                     #   CICheckHistory ledger: a posted "flake"/"your change"
                     #   comment, or a dismissal with "it's a flake" / "it's real",
                     #   counts for or against that job. Rule order is cause-first
                     #   (rules_for): Spark sync/infra/download/JDK-API signatures,
                     #   then compile, then the per-step lint table; `late` rules
                     #   (hangs, aborted suites, UI tests, old client, a plain
                     #   cancel) run only after the test layer, which takes the
                     #   failed tests off the log or the reporter's suites
                     #   (failure_tests) and asks: is that test in the PR's diff
                     #   (pr), or failing on other authors' PRs this week
                     #   (flake)? The GitHub client also reads through a stale
                     #   `Build` mirror to the fork run.
                     #   "Merge base in + comment" (update-branch, needs maintainer
                     #   edits on a fork) is offered only when every finding is a
                     #   flake or pre-existing; opening a row live-checks for a
                     #   push since the failed run; `classify_ci_failures
                     #   --reclassify-all` / the tab's "Re-classify all" re-queue
                     #   every pending row after a rules change.
                     #   rounds.py is re-review rounds: what a second, third,
                     #   tenth review of one PR may add. A ReviewRound is one
                     #   review of a head the previous round did not see (two
                     #   passes over one head share it; a gate-declined push is
                     #   not a round). Every finding gets a frozen ref when first
                     #   filed — tier letter off its severity then (B critical,
                     #   M important, L the rest) plus a per-PR sequence — by
                     #   apply_round_policy, which runs over whatever is
                     #   un-numbered at the end of process_pr (and lazily from
                     #   the PR page), so all five draft-creating paths are
                     #   covered without knowing about rounds. The same pass
                     #   holds what the round may not add: past max_full_rounds
                     #   (3) only critical is filed; in a re-review round below
                     #   it, a new finding under late_min_severity on code
                     #   unchanged since the last round. "Unchanged" is read off
                     #   the two rounds' diffs (hashes of their added lines on
                     #   the ReviewRound row), not git — a rebase makes every
                     #   line new to `git diff old..new`. Held = kept,
                     #   is_auto_suppressed with held_reason, released by
                     #   Approve; Force Run Agents holds nothing. run_followup
                     #   (task review_followup, one call per re-review round
                     #   with open earlier findings) marks each fixed / declined
                     #   / open; "declined" only for a posted finding, "fixed"
                     #   leaves line_finding_q and the post selection, Reopen is
                     #   sticky, and a reviewer raising a fixed finding again
                     #   puts it back (resurface, from both dedup gates). The
                     #   sequence's high-water mark is PullRequest.
                     #   finding_seq_high, since Regenerate deletes drafts. round_summary is the PR page's panel, including
                     #   the "yours to decide" line once the cap is passed with
                     #   a B or M still open.
                     #   precision.py is the finding-precision report (/precision/):
                     #   per source, category, tier and round, ruled precision
                     #   (kept over kept + rejected in the queue) beside blind
                     #   precision from /precision/audit/, which shows a random
                     #   finding of any status — held and fixed included — with
                     #   no source, severity, confidence or status, and stores
                     #   the verdict as a FindingAudit. Measurement only: it
                     #   flags a source, the operator edits llm_checks.
                     #   fork_setup.py is the "Fork Setup" queue: an open PR whose
                     #   CI never ran. Two sides. The author's fork: on Spark the
                     #   `Build` check is written `action_required` ("PR build
                     #   setup requires attention", update_build_status.js) when
                     #   the fork has no usable build_main.yml run, and which of
                     #   Spark's two generic reasons it is (or neither) is read off
                     #   the fork — workflow state (`disabled_fork` until the owner
                     #   presses "I understand my workflows"), the PR branch
                     #   (`master` is skipped by build_main.yml), the fork's runs
                     #   for the head (skipped / startup_failure / exists but not
                     #   linked yet), and whether the branch has the workflow file
                     #   (an old branch doesn't, so: rebase). diagnose() is pure,
                     #   first answer wins; a project with no known fork workflow
                     #   (fork_setup.build_workflow, Spark profile default) quotes
                     #   the check's own title/summary instead. Upstream: runs from
                     #   a first-time contributor's fork waiting for approval
                     #   (list_runs_awaiting_approval, one listing per project per
                     #   sweep), each marked with whether its workflow file is on
                     #   the base branch — one that isn't came from the PR, which
                     #   is what to read before approving. One ForkSetupAssessment
                     #   per PR pinned to head_sha; needs_author /
                     #   needs_maintainer drive the tab (queue_q), and a sweep
                     #   re-reads a diagnosed row when either side's evidence
                     #   moves (a run starts or stops waiting, the setup check
                     #   comes or goes). covers_ci_failure — an author problem
                     #   and no other red check — is ForkSetupAssessment.covers_q,
                     #   which the CI Failures queue and its candidate pass
                     #   exclude: no log to explain. A setup check beside a
                     #   failing test leaves the PR in both tabs.
                     #   Forge reads only, no model, so fork_setup.enabled (the
                     #   per-cycle scan_fork_setup sweep) defaults on; the tab
                     #   button sweeps every project. Post re-reads live (open,
                     #   same head, setup check still there); Approve re-lists
                     #   live and approves only what still waits on that head.
                     #   comment_cleanup.py takes a comment the operator posted
                     #   from either tab back down once it no longer applies: the
                     #   head moved past posted_sha, CI passed on that commit, or
                     #   (fork setup) no action_required check is left. Only the
                     #   stored forge_comment_id, only on an open PR, only after a
                     #   live read; the retract_stale_comments sweep (bulk, every
                     #   10 minutes while one is up) and the post buttons call it.
                     #   branch_ci.py is "Branch CI": CI on the projects' own
                     #   branches, for the maintainer — master plus the active
                     #   release lines (branch_patterns, active_within_days).
                     #   The unit is a *series* (BranchCISeries: one workflow,
                     #   one branch, one event — push or schedule), not a
                     #   commit: Spark's per-branch nightlies run on master and
                     #   say in the workflow name which branch they built
                     #   ("Build (branch-3.5, ...)", tested_branch), so a
                     #   master commit's red checks often say nothing about
                     #   master. A series whose newest verdict is red opens a
                     #   BranchCIIncident; its next green run resolves it
                     #   (cancelled/skipped are no verdict). The dig runs from
                     #   the same sweep: the first red run's failed jobs
                     #   (get_workflow_run_failures), the suspects (a compare
                     #   for a push series, a time window on the tested branch
                     #   for a scheduled one, each with its files), the CI
                     #   Failures rules for *what* (ci_failure.rules_for, setup
                     #   rules skipped), score_suspects' log-path / failed-suite
                     #   overlap for *who*, CICheckHistory for flakes, "the same
                     #   sha was green before" for nothing-landed, and one
                     #   model call per incident for what is left — a culprit
                     #   sha the model names must be one of the suspects. The
                     #   alert (alerts/service.py, branch-ci-failure / -recovered)
                     #   waits for the dig or a first failed attempt, so the
                     #   email names the culprit. Into the CI Failures queue:
                     #   ci_failure.classify reads open_breakages for the PR's
                     #   base branch, and a failure the incident explains (same
                     #   job, or a failed suite both logs name) becomes
                     #   base-broken with rule "branch-ci:<pk>" — never naming
                     #   the culprit, which is the maintainer's lead, not text
                     #   for a comment on somebody else's PR; a dig re-queues
                     #   the pending drafts it explains (requeue_affected). The
                     #   sweep is the targetless scan_branch_ci at bulk
                     #   priority, queued from every main-thread turn when a
                     #   project is due (runner._schedule_branch_ci; is_due
                     #   remembers a sweep that found nothing in memory, or it
                     #   would be due every minute). branch_ci.enabled defaults
                     #   on: forge reads, conditional, plus one model call per
                     #   *new* breakage — rare, and the reason the feature
                     #   exists. GitHub only; other forges log and skip.
                     #   branch_bisect.py proves the culprit: check out commits
                     #   in the incident's range and re-run *only the failed
                     #   part* in the test runner's container (run_command: the
                     #   offline build cache, --network=none). plan_targets
                     #   picks, per failure, first answer wins: a project rule
                     #   (branch_ci.bisect.commands), then on Spark the failed
                     #   suite as `build/sbt '<project>/testOnly <Suite>'`
                     #   (project read off the suite module's pom.xml
                     #   artifactId), the PySpark module via run-tests
                     #   --testnames (after build_command), the module that
                     #   stopped compiling (<project>/Test/compile), the lint
                     #   step's script; then pytest node ids anywhere. One
                     #   target per failure, deduped by command, so nine jobs
                     #   dead on one compile error are one compile. bisect_target
                     #   reproduces at the bad end first (a pass is
                     #   "not-reproduced", stop), tries the dig's culprit and
                     #   its parent (2 runs when the dig was right), then
                     #   binary-searches the first-parent chain; a build that
                     #   fails, a timeout or an exit without the failure in the
                     #   output is SKIP (git bisect skip), never blamed, and the
                     #   last green commit is re-run only when the answer rests
                     #   on it. One BranchCIBisect row per run, rewritten after
                     #   every step. "confirmed" (culprit failed, parent passed,
                     #   both here) is the one verdict that changes the
                     #   incident (confidence "confirmed", kept across a
                     #   re-dig) and raises branch-ci-bisected. The sweep
                     #   queues one automatic bisect per project at a time
                     #   (bisect_branch_ci, bulk); the incident page's button is
                     #   interactive. Gated on tests.enabled and Docker, which
                     #   are the opt-in, so bisect.enabled defaults on.
  backends/          # Forge clients (GitHub, Gitea, GitLab) + posters
  personalities/     # Reviewer voice loader (markdown personalities)
  security/          # Security-report triage pipeline (CVE lookup,
                     #   malicious-prompt detection, sandboxed POC runs).
                     #   duplicates.py answers the other dedup question: the CVE
                     #   check asks whether the *public record* has this, that
                     #   asks whether *your backlog* does — which is the one that
                     #   bites at volume, since a scanner archive emits one
                     #   finding per site and a missing check in a shared helper
                     #   arrives as six findings against six callers. Local
                     #   string comparison weighted across title/paths/body, no
                     #   model calls (500 reports is 125,000 pairs). It writes a
                     #   link plus the reasoning that produced it and never sets
                     #   status="duplicate" — that is a verdict and verdicts are
                     #   the operator's. `manage.py find_security_duplicates`
                     #   backfills reports that predate the feature, dry-run by
                     #   default.
                     #   queue.py is the only door onto WorkerCommand queueing,
                     #   for PR commands as well as triage — every path goes
                     #   through it, never straight to WorkerCommand. It owns
                     #   two policies: in-flight dedup (a partial unique
                     #   constraint per target, so a double-click is one run)
                     #   and priority (PRIORITY_INTERACTIVE for the dashboard
                     #   buttons, PRIORITY_BULK for ingest/import — the worker
                     #   claims by -priority then created_at, so a click does
                     #   not wait behind a bulk import's backlog). One command
                     #   crosses the lanes: classify_pr_ci is queued in bulk by
                     #   the CI-failure pass, and a click on a PR already in that
                     #   batch promotes the pending row instead of being told
                     #   "already queued". zip_import.py bulk-imports an archive
                     #   of reports (management command + dashboard upload);
                     #   triage is opt-in there regardless of auto_triage,
                     #   since a backlog is one NVD lookup + two LLM calls
                     #   per report. scan_archive.py is the scanner-bundle
                     #   path inside it: one report per *finding* rather than
                     #   per file, with the archive's patches, cross-reference
                     #   manifests and per-finding rollup sections
                     #   de-normalised onto the matching finding, and
                     #   SecurityReport.priority read off the archive's own
                     #   ranking so rows (and triage commands) are created
                     #   highest-first.
                     #   sheet_sync.py is the collaboration path: export the
                     #   backlog as CSV, review it in a shared spreadsheet
                     #   (Google Sheets or anything else) with whatever ACL the
                     #   project already trusts, import the edits back. No
                     #   Google integration on purpose — the Sheets API needs a
                     #   Cloud project, an OAuth client and a consent screen
                     #   configured by hand before one row moves. Writes back
                     #   only five columns, refuses a row whose report changed
                     #   after the export rather than picking a winner, and
                     #   escapes every cell against spreadsheet formula
                     #   injection (report titles are attacker-supplied).
                     #   verifier.py answers the other question about a report —
                     #   not "is this plausible" (triage) but "is it actually in
                     #   my code". Puts a coding agent in a checkout and has it
                     #   read the source, once per active branch, because a hole
                     #   real on master may be gone from branch-4.0 and still
                     #   shipping in branch-3.5. One SecurityVerification row per
                     #   (report, branch). Uses a checkout distinct from the
                     #   review pipeline's, since it checks out release branches
                     #   and leaves them there. Off by default
                     #   (security_triage.verifier.enabled) and never automatic:
                     #   a full agent run per branch is real money, so it needs a
                     #   button press or an explicit --verify / checkbox at
                     #   import. Borrows an agent_cli_reviewers entry for the CLI
                     #   and remote config rather than describing the box twice.
                     #   fix_agent.py is the one-click fix: a button press launches
                     #   a Cursor cloud agent (httpx POST to /v1/agents — no SDK
                     #   dependency, fire-and-forget is one call) with the patch
                     #   and description inlined (a cloud VM can't see local
                     #   PATCHES dirs), instructions to scrub security-saying
                     #   wording, and a push of an innocuously-named branch to the
                     #   operator's fork. The row tracks agent/run ids and the
                     #   branch; a refresh reads the run's git.branches and
                     #   `git ls-remote` on the fork (catches hand-pushed branches
                     #   too). recheck.py is the batch sibling: one cloud agent
                     #   per project walks the last month of commits against the
                     #   untriaged backlog and writes a per-report verdict
                     #   (still-valid / likely-fixed) — a triage-order pointer,
                     #   never a close. The launch is in-request; the waiting is
                     #   the poll_security_rechecks worker command.
                     #   branch_scan.py does both of those questions with git and
                     #   no agent, which makes it cents and, for the second one,
                     #   proof rather than a guess. match_fix_branches fetches
                     #   origin and ties a branch to every report lacking one by
                     #   matching CVE ids, scanner finding ids and cited paths
                     #   against branch names and commit messages — every branch
                     #   origin has, not select_branches' version branches, since
                     #   a fix lives on a topic branch, and merge commits
                     #   included, since on GitHub flow the CVE is named in the
                     #   merge and --no-merges hid every message signal there is.
                     #   Only two signals write fixed_in_branch: the CVE id in a
                     #   branch NAME, and a branch frank pushed itself. A CVE
                     #   *mentioned* in a commit does not — reverts and regression
                     #   tests name CVEs they don't fix. An auto-tie sets
                     #   branch_match_applied, which operator_has_ruled
                     #   deliberately does not count (otherwise a heuristic
                     #   silently retires an untriaged report and the UI calls it
                     #   operator-ruled) and which the verdict form clears when the
                     #   operator types their own branch over it. Clearing the
                     #   field is the rejection, and the sweep remembers it.
                     #   scan_already_fixed reverse-applies each report's proposed
                     #   patch: git apply --check -R succeeds only if the change is
                     #   already in the tree, so it writes the same recheck_status
                     #   column the cloud agent does with recheck_method saying
                     #   which answered ("agent" / "git"), and "unclear" when the
                     #   patch neither applies nor reverse-applies — which never
                     #   overwrites an existing verdict, since a non-answer must
                     #   not replace a paid one. Only git exit 0 and 1 are answers;
                     #   128 is "couldn't parse a patch" and is skipped, not
                     #   reported as "the code moved". The branch checked comes from
                     #   fix_base_branch or, for the whole imported backlog,
                     #   fix_agent.base_branch_for off the archive name.
                     #   SecurityReport.confirmed_branch_q / has_confirmed_branch is
                     #   the name for "a branch somebody vouched for" — three
                     #   readers mean that and each had spelled it as "the field is
                     #   non-empty", which after the auto-tie silently suppressed the
                     #   version map and the verifier and shrank the CVE-no-branch
                     #   worklist. That queue deliberately keeps machine ties (it is
                     #   the operator's worklist) while recheck.untriaged_by_project
                     #   deliberately drops them (it is deciding whether to spend a
                     #   cloud agent). Two targetless worker commands at bulk
                     #   priority (match_security_branches, scan_security_fixed) —
                     #   a 300-branch walk in the interactive lane would park the
                     #   lane that exists so a click doesn't wait behind bulk work.
                     #   fix_landed.py answers the follow-up for a report that HAS
                     #   a branch: is its commit an ancestor of master or a release
                     #   line (git merge-base --is-ancestor), or in a release tag
                     #   (git tag --contains) — proof, not a guess. Ref resolution
                     #   in order: the fix agent's recorded sha, the branch on
                     #   origin, the fork branch's upstream PR (one GitHub lookup —
                     #   a squash merge's merge commit survives where the branch
                     #   tip does not), then the operator's fixed_in_branch free
                     #   text ref by ref. A mainline branch name there is the
                     #   degenerate case — ancestry of a branch against itself is
                     #   a tautology — and comes back indeterminate, which is what
                     #   recheck.launch_fix_landed_recheck (kind="fix-landed", same
                     #   poll) is for. Verdicts land in fix_landed_* — the machine's
                     #   evidence, kept separate from the sheet's
                     #   fix_merged_upstream, the branch_match_* split again. Two
                     #   never-overwrite rules: indeterminate only fills an empty
                     #   slot (a non-answer must not replace a paid verdict), and
                     #   released is terminal (tags do not un-happen). Because it
                     #   is terminal, only a FINAL release tag answers it:
                     #   release_tags.py (Magpie's prev_tag rule, plus
                     #   -incubating) reads v3.5.0 as final, and a namespaced or
                     #   prefixed tag as one only under the project's
                     #   release_tag_prefix / release_tag_pattern. Any other tag
                     #   containing the commit (an RC, an unrecognised scheme)
                     #   still proves it published: merged, never not-merged.
                     #   introduced.py lists releases by the same rule. The worker
                     #   commands are check_fix_landed (per report, interactive)
                     #   and check_fixes_landed (targetless sweep, bulk).
                     #   agent_source.py is the "which agent wrote this" scope.
                     #   SecurityReport.source_agent is blank for a person and a
                     #   normalised name ([a-z0-9._-], so "Claude Code" ==
                     #   "claude-code") for another agent's output, set at import
                     #   (upload box, --agent, paste form) or after, per archive
                     #   or per report (detail page; admin normalises too). The
                     #   malicious-prompt pre-filter stamps its own reports
                     #   franktheunicorn-prefilter.
                     #   A scope is all / none / any / <name>; the three keywords
                     #   are reserved as names. It filters the list, its tab counts
                     #   and the CSV export, and every bulk button posts it in a
                     #   hidden field — including the four git sweeps, whose worker
                     #   commands carry kwargs["agent_scope"] and dedup on "an
                     #   in-flight sweep already covers this scope" — and the cloud
                     #   rechecks record SecurityRecheckRun.agent_scope so a wider
                     #   press launches only what no live run covers. Narrowing is
                     #   safe and widening isn't: a scope that doesn't parse is
                     #   refused by every button, the export and the worker, never
                     #   read as "all". The ✓ Confirm / Re-verify button
                     #   (security_reverify) queues the git version map for every
                     #   open report in scope, and with depth=agent the deep
                     #   verifier, least recently attempted first
                     #   (verifier.reverify_candidates), keeping at most
                     #   MAX_BULK_VERIFY verifications queued or running.
                     #   cve_api.py is the ASF CVE process service client
                     #   (cveprocess.apache.org, from security-vulnogram PR #252):
                     #   allocate an id, read the CVE 5 record, push the advisory.
                     #   Bearer tokens are pasted per-session into the CVEAPIToken
                     #   table (hours-lived, never env vars, never rendered back),
                     #   scoped per PMC per operation; the PMC comes from the
                     #   project config's cve_process_pmc. Three response shapes
                     #   are real: trusted allocation is a plain-text id,
                     #   untrusted is an HTML flash page (async via security@),
                     #   and an expired token is a 302 to /users/login, not a 401
                     #   — so no query strings (originalUrl exact-match) and
                     #   follow_redirects=False throughout. cve_advisory.py builds
                     #   the CVE 5 JSON from a report: a fresh skeleton mirrors
                     #   the allocate route (cveMetadata PUBLISHED but CNA_private
                     #   RESERVED — prefer CNA_private when reading state), a merge
                     #   preserves everything else and replaces only title,
                     #   descriptions, affected and references. No fabricated
                     #   CVSS; the operator's affected_versions sentence goes in
                     #   as-is.
  curator/           # Textual TUI for curating voice datasets from
                     #   historical comments (used to seed fine-tuning;
                     #   not part of the live review path)
  fine_tuning/       # Axolotl pipeline + evaluator. Optional v2 install
                     #   extra; not imported on the live review path.
  magpie/            # Pinned Apache Magpie integration: magpie-pin.yaml is
                     #   the lock (one upstream commit, a sha256 per vendored
                     #   file, the pinned Python tools), vendored/ holds
                     #   upstream skill text copied with a provenance header
                     #   and read via vendored_text() as prompt material, and
                     #   sync.py backs `manage.py magpie_sync` (--check is the
                     #   offline CI gate, --sync regenerates, --bump re-pins).
                     #   Nothing here fetches a floating ref; see
                     #   docs/magpie-integration.md for what is borrowed, why,
                     #   and how each piece reaches the remote agent host.
  data_access/       # Dual-path data fetchers (API + scrape)
    github/          #   PRs, diffs, reviews, blame, users
    jira/            #   Ticket fetch + cache (v1.5)
    mailing_list/    #   Archive search (v1.5)
    discourse/       #   Forum search (community context, v1.5)
    discord/         #   Discord search (API-only, v1.5)
    perplexity/      #   Web search via Perplexity (v1.5)
    sentry/          #   Production-error context (v1.5)
    develocity/      #   Test history off a Develocity server
                     #   (develocity.apache.org) as flake evidence: which
                     #   test classes failed in a branch's own CI builds, in
                     #   how many of the builds that ran them. API
                     #   (/api/tests/containers, needs an access key) or the
                     #   public Tests dashboard's JSON (/tests-data/top,
                     #   undocumented: an answer that does not parse is an
                     #   error, never an empty report). history.branch_history
                     #   is the one door: gated on the project's
                     #   `develocity.enabled` (off by default, on in the Spark
                     #   sample), one read per project+branch per
                     #   cache_minutes, None on any failure. Read by
                     #   ci_failure's test layer (a failed suite the PR did
                     #   not touch that also failed on the base branch:
                     #   rule develocity-flaky, or develocity-broken when it
                     #   never passed in >= 3 builds) and shown as a count
                     #   line in the ci_failure and branch_ci model prompts.
                     #   Incomplete by nature (sbt scans only, recent builds
                     #   only): absence is never "stable", and nothing reads
                     #   it that way.
    dependencies/    #   PR dependency-change detection
    package_registry/ #  Changelog/release-notes lookup for deps
    email_inbox/     #   Security report ingestion via IMAP
  worker/            # Background worker, job scheduling, priority queue
  dashboard/         # Django views, templates, htmx endpoints
  digest/            # Email digest generation and sending
  config/            # YAML schema validation, project/operator config loaders
tests/
  core/
  scoring/
  review/
  data_access/
    github/
      fixtures/      # Saved API responses + HTML pages for testing
  worker/
  dashboard/
config_examples/     # Example YAML configs for solo-maintainer + team-lead personas
```

## Key Abstractions

### ReviewFinding (not "comment")

The core unit of work is a `ReviewFinding`, not a GitHub comment. Findings are generated by the agent, edited/approved/rejected by the operator, and only become GitHub comments when posted. This separation enables dedup across backends, batch posting, and feedback tracking independent of GitHub state.

### DataFetcher (dual-path)

Every external data source implements both `fetch_via_api()` and `fetch_via_scrape()` behind a unified `fetch()` interface. Contract tests verify both paths produce identical output. When modifying or adding a data source, you must implement both paths and add tests for both.

### Anti-Pattern (core learning)

The anti-pattern list is the primary feedback mechanism — not a side feature. Anti-patterns are injected into LLM prompts, visible in the dashboard, and auto-suggested from rejection patterns. When adding features that generate findings, ensure they check anti-patterns before surfacing.

## Coding Conventions

### Python
- Python 3.12+. Use modern syntax: `match`, `|` for union types, f-strings.
- Type hints on all public functions. `mypy` strict mode.
- `ruff` for linting and formatting. Line length 100.
- Avoid `Any` types. Prefer `dataclass` or Pydantic models for structured data.
- No `print()` — use `logging` or Django's `logger`.

### Django
- Models live in `core/models.py`. One models file, not per-app.
- Views use function-based views with htmx, not class-based views.
- Templates use Django template language, not Jinja2.
- No Django REST Framework — htmx endpoints return HTML fragments.
- Use `django.db.models.JSONField` for flexible structured data.
- Migrations should be squashed before major releases.

### Testing
- `pytest` + `pytest-django`. Target **90%+ coverage** — enforced in CI.
- `factory_boy` for model fixtures. DRY test data — never duplicate factory definitions.
- `responses` or `httpx-mock` for HTTP mocking.
- No test reaches a git remote or the install's own clones: the root `conftest.py` sets `GIT_ALLOW_PROTOCOL=file` (git refuses `https`/`ssh` at once) and points `FRANK_REPOS_DIR` at an empty scratch directory. Build the repositories a test needs under `tmp_path`, and stub `_ensure_fresh_repo` / `ensure_repo` when the clone is not what is under test.
- No test uses the network either: the same `conftest.py` refuses an HTTP request, a socket connection or a DNS lookup made from Python to anything but this machine, and fails the test naming the destination (also when the code under test swallowed the refusal or made the request on another thread). Give the code a recorded answer instead: `httpx_mock` or `httpx.MockTransport` for an HTTP client, a patch for anything else, payloads under `tests/**/fixtures/` with a note of where and when they were recorded. `live_llm` tests are let through. A subprocess is not seen, so a test that shells out to anything but git stubs the command.
- Every `DataFetcher` has three test files: `test_*_api.py`, `test_*_scrape.py`, `test_*_integration.py`.
- Contract tests: parametrize the same test across API and scrape implementations.
- Use `review-agent record-fixtures` to generate test fixtures from live data, then redact tokens.

### HTML/CSS/JS
- Responsive mobile-first CSS. Must work on a phone over Tailscale.
- htmx for all interactivity. `hx-get`, `hx-post`, `hx-swap`.
- Minimal vanilla JS only for keyboard shortcuts. No jQuery, no framework.
- CSS: use CSS custom properties for theming. No Tailwind, no CSS-in-JS.

## Important Design Decisions

- **Normal reviews require a fresh open-PR check.** `process_pr` checks the project's forge before screening and each reviewer stage, including CLI fallbacks. A closed/merged PR or an unreadable/unknown state stops the review, even for Force Run Agents. The dedicated Zombie Queue assessment is the exception; a normal force-run on a zombie PR still stops. Agent CLI `fallback` entries run when the primary cannot review (missing binary, login failure, timeout, error, or usage limit), and a clean primary review never triggers a fallback.
- **Draft-only by default.** Posting to GitHub requires the operator clicking approve. The default `posting.mode` is `draft-only`. `review/auto_poster.py` exists for the v1.5 confidence-gated path but is *not wired* into the worker — it only fires when a project explicitly sets `posting.mode = "confidence-gated"` and the triple gate (mode + confidence threshold + tone guard) passes. New review-pipeline features should keep the default draft-only path intact.
- **Graceful feature gates.** Every optional feature (CodeRabbit, email, tests, JIRA, community search, Sentry) must degrade gracefully when not configured. Check config before using; skip silently, don't error.
- **A flag is not a gate if something explicit is already in front of it.** As of 2026-08-28 `security_triage.enabled` and `security_triage.verifier.enabled` default **true**. Neither does anything until a report exists (which takes a paste, an import, or a configured inbox) and, for the verifier, until somebody presses the Verify button or passes `--verify`. Those are the consent: explicit, per-report, unreachable by accident. Putting a config flag in front of them made two things in series for one action, and the flag was the invisible one — an import with the checkbox ticked queued nothing and logged why to a worker log nobody was tailing. When adding a feature, ask whether the flag guards anything the user's own action doesn't; if not, default it on and spend the effort on the message when it genuinely can't run. Two things stay off and are not up for this argument: `sandbox_enabled` executes proof-of-concept code a stranger emailed you, and `email.enabled` cannot work without IMAP credentials.
- **SQLite is first-class.** Don't use Postgres-specific features. Test against SQLite. The `DATABASE_URL` env var switches to Postgres but SQLite must always work. A SQLite database gets WAL, a 20 s busy timeout and IMMEDIATE transactions wherever it was named — the default file or a `sqlite://` `DATABASE_URL` — from the one place that builds `DATABASES` (`config/database.py`). Without them a transaction that reads and then writes fails at once with "database is locked" when another thread is writing, and the poll, the review runners and the watcher all do exactly that.
- **No Docker socket in web container.** Only the worker container accesses Docker for test execution and the security sandbox. The web container never spawns containers. `run_dual_tests` and `security_report_sandbox` both enqueue a `WorkerCommand` and return immediately — the worker-queue refactor that used to be described here as in flight has landed, and `views.py` no longer imports `threading` at all. Eight endpoints still do their work in-request rather than in the worker: `security_report_upload` (the whole zip import, one transaction — measured at 166ms end to end for a real 265-entry scanner archive, of which 43ms is the scan-archive expansion; bounded by the 8 MB upload cap), `security_archive_drop` (a bulk delete — 44ms for 143 rows), `security_archive_set_agent` (one bulk UPDATE relabelling an archive's reports, the drop's shape), `security_report_cve_check` (a synchronous NVD call), `security_report_export_csv` (a streaming read — `StreamingHttpResponse` over a `.iterator()`, so it never materialises the file), `security_report_import_csv` (one transaction over at most a few thousand rows, bounded by the same 8 MB upload cap), `security_report_fix` / `security_recheck_fixed` (the Cursor cloud-agent launches — one POST each; the run lives on Cursor's infra, and for the recheck the waiting is the `poll_security_rechecks` worker command), and `security_report_fix_refresh` (one API GET plus a `git ls-remote`). None spawns a container, so none needs the Docker socket, but the zip upload and the NVD call would be better as `WorkerCommand`s.
- **Committers are read off the forge once per boot.** A project's `committer_teams` (`apache/spark-committers` — team members, needs an org member's token) and, only when no team could be read, `committer_repos` (`apache/spark` — everyone with write access via `collaborators?affiliation=all&permission=push`, which needs a write-access token and also counts org owners) are read by `worker/committers.py` at worker boot and stored on `Project.committers_cache`. Every reader goes through `core.committers.project_committers` / `committers_for_pr`, the union with the config's hand-written `committers` — never `pc.committers` directly. An unreadable repo is a WARNING naming the fix; if none can be read the stored list stays. Org membership is not committership (every ASF committer is an `apache` MEMBER): the dashboard bolds an approver whose `author_association` is MEMBER/OWNER and adds `*` only for a committer (`scoring/reviewer_standing.py`). Committer-authored PRs are never skipped from review; the CI-failure pass's `skip_committers` (default off since 2026-12) is the one place they can be left out.
- **An area of interest matches by rule; `auto_review` is the one switch that spends.** `scoring/areas.py` decides which `review_areas_of_interest` entries a PR touches from its changed files, title, description and labels — no model, so it runs on every PR and answers the same way twice. Every match scores, badges and is pointed out to the reviewer. Only an area that sets `auto_review: true` changes *whether* a PR is reviewed: it is an `interest_reason` (the full review under `triage` and `minimize_reviews` without the cheap call) and it passes `mentioned_or_authored`. It defaults off because an area broad enough to be a useful badge is not one to hand a standing order for reviews. The model-judged path is still there and still sees every area (`ProjectConfig.area_descriptors()` — never interpolate the `AreaOfInterest` objects); the triage names the areas it found. Three things to keep when touching this: the matched block goes in the *user* message, not the system prompt (the prefix cache covers the system prompt across every PR of a project); it is built from `AreaMatch.why_trusted()` — the config's own patterns and keywords — never from the contributor's file names, which `why()` shows on the dashboard only; and it joins the sub-check input fingerprint only when non-empty, so a project with no areas keeps every stored fingerprint. There is no learning loop: disagreeing with a match is a YAML edit, applied to every open PR by `manage.py relabel_prs`.
- **Blame: run fresh, don't cache.** Run `git blame` on the base branch for changed files each time. No blame cache.
- **The almost-ready queue never merges or approves on its own.** `scoring/merge_readiness.py` ranks; every forge write (the LGTM review, the "please rebase" comment, the merge) is a button the operator presses, and the merge button only exists where `merge_queue.enabled` already is. The queue's job is to be wrong in a way that teaches it: "not ready" always asks why, and the answer changes the next ranking (`MergeReadinessFeedback`, `CICheckHistory`). Don't add a signal here without deciding how the operator's disagreement with it gets recorded.
- **A re-review is bounded, and a held finding is never a deleted one.** `review/rounds.py` exists because a reviewer that re-reads the whole diff on every push finds something new every time. Its three rules — blockers only past `review_rounds.max_full_rounds`, no new minor finding on code unchanged since the last round, and a fixed / declined / open read of earlier findings instead of re-deriving them — all change what the operator *sees*, never what exists: a held finding is a row with its reason under Suppressed Findings, approving it releases it, and Force Run Agents holds nothing back. Each rule has its disagreement recorded where the precision report reads it (`held_reason` on an approved draft, `resolution_by_operator` from Reopen), and the blind audit samples held findings on purpose, so "is the hold throwing away real catches" has a number. Don't add a rule here that drops a finding outright, and don't let the follow-up's "fixed" do more than fold a draft away: it is a model's reading of a diff. Past the cap with a blocker or major still open, the page says the loop is the operator's; frank does not keep arguing.
- **Precision is measured blind, and the queue's verdict is not the measure.** What the operator did with a finding in the queue (`ReviewDraft.status`) is colored by its source badge, its confidence and how busy the day was; `FindingAudit` is the same person's verdict on the text and code alone. `review/precision.py` shows both and trusts the blind one once it has `MIN_VERDICTS`. A new finding source needs nothing to appear there (it is keyed on `ReviewDraft.sources`), and the audit page must keep hiding provenance — don't add the ref, the severity chip or the source badge to `finding_audit.html`.
- **The CI Failures queue never comments on its own** (taking its own stale comment back down is the exception — see below). `review/ci_failure.py` classifies and drafts; the comment goes out when the operator presses Post, after a live re-read of the PR (still open, same head, still red) — a draft can be hours old, and "your CI is failing" on a PR whose author just fixed it is worse than silence. The automatic half (`ci_failure.enabled`, on by default since 2026-12 — nothing in front of it posts, and rule-explained failures cost no model call) only finds and classifies. It runs independently of the review gates and of merge readiness: a PR nobody reviewed or approved is exactly the one whose author is waiting to hear why CI failed. A remediation command in the comment comes from a rule (the project's, or the built-in table written against the project's own workflow file) or from the model under a prompt that forbids passing on commands the log asks for; when adding a rule, name only scripts that exist in the project and say what the tool's own output says. Disagreement is recorded the way the almost-ready queue records it: the dismissal reason, and `CICheckHistory` for "it's a flake" / "it's real".
- **A posted CI-failure / fork-setup comment comes back down once it no longer applies.** `review/comment_cleanup.py` is the one forge write either queue makes without a press, and it only ever *deletes the comment frank itself posted* (the `forge_comment_id` stored at post time — never a search of the thread), only on an open PR, and only when a live read says so: the head moved past `posted_sha` (a new push — the comment is about a commit that is no longer the PR, whatever the new one's CI does), CI passed on that commit (every check finished, none failed; no checks at all is "don't know"), or, for a fork-setup comment, no `action_required` check is left on it. A read that fails keeps the comment; a 404 on delete counts as done; any other delete failure is a WARNING and retried next sweep. A body-only review fallback (`forge_comment_kind="review"`) can't be deleted and is left. The sweep is the targetless `retract_stale_comments` command (bulk), queued from the main thread's turns every 10 minutes when a posted comment is still up (`runner._schedule_comment_cleanup`); the post buttons also take the previous comment (on an older head) down before posting a new one. Per project: `ci_failure.retract_stale_comment` / `fork_setup.retract_stale_comment`, default on. The row keeps `comment_retracted_at` / `comment_retract_reason` and the panel says so.
- **The Fork Setup queue never comments or approves on its own.** `review/fork_setup.py` finds and diagnoses; the comment goes out on Post after a live re-read (open, same head, the setup check still there), and approving upstream workflow runs is a button that lists the waiting runs live and approves only those still waiting on that head. Approval runs a stranger's workflow on the project's runners, so the panel says when a waiting run's workflow file is not on the base branch, or the PR touches `.github/workflows/`. A remediation names only GitHub UI labels and Spark scripts/workflows that exist; when adding a kind, say what GitHub's own page says. A setup problem for the author keeps the PR out of the CI Failures tab — don't draft "read the log" for a run that never happened.
- **Branch CI tells the operator; it never touches the forge.** `review/branch_ci.py` reads runs and commits and writes rows; its only outputs are the Branch CI page, an alert (emailed when `alerts.enabled`), and re-queued CI-failure *drafts*. No comment, issue, revert or re-run is ever made on the operator's behalf, and the dig's culprit is a lead with its evidence (the log line that names the file, the suite named after it), shown with the confidence it was found at — "unknown" beats a guess, because a wrong culprit sends the maintainer after the wrong person. Disagreement is recorded the way the other CI queues record it: "it's a flake" / "it's real" count in `CICheckHistory` for every failed job, so the next dig (and the CI Failures queue) reads them; "wrong culprit" stays on the row and in the log for whoever tunes the prompt. Once CI has passed since (the series' next green run resolves the incident), the incident stops being something to act on: the Branch CI page folds "Back to green" away (`?show=resolved` opens it), and `requeue_affected(..., citing=True)` re-classifies the pending CI-failure drafts that cited it (`branch-ci:<pk>`), so none keeps telling an author the base branch is broken: a draft whose head has not moved keeps citing the incident and now says the base is green again and to rebase (it stays in the CI: Bad Base tab, marked fixed), and a resolved incident explains nothing on a new head. A red branch with no green run in the listing still opens an incident (the suspects are then the latest commits, and it says so) — a release line that has been red for a month is exactly the one to hear about. The bisect (`review/branch_bisect.py`) only ever runs commits already on the project's branch, in the test runner's locked-down container; only the build-cache warm, from that trusted code, gets network. Its "confirmed" means this container saw the culprit fail and its parent pass. Anything less (narrowed, did not reproduce, fails before the range) is reported as exactly that and leaves the dig's culprit alone.
- **Intending to merge is a queue, not a flag.** `worker/merge_intent.py` reads each refreshed PR's reviews and comments and asks whether an approver (`merge_intent.approvers` in operator.yaml, defaulting to `github_username`) has already said yes — a formal APPROVED, a leading "LGTM", or a gated one ("looks good pending CI", "merging once tests pass"). The approver's latest signal wins, and CHANGES_REQUESTED or a withdrawing comment ("-1", "retracting my LGTM", "please hold off merging"; Magpie vote-tally's one-person-one-latest-vote rule) clears it. A DISMISSED review says nothing either way: GitHub does not say whether it was an approval or a changes request. A hit writes `PullRequest.merge_intent` (`approved` / `conditional`) plus who, when, the excerpt, and the head it was given against (`merge_intent_commit_sha`, re-baselined only on a *new* approval so a later push reads as "pushed since approval" rather than silently re-baselining), and routes the PR to the `intending-to-merge` queue ahead of everything but `wip`, sorted oldest approval first. The operator's *own* backport (`is_operator_pr` and `is_backport_pr`) is routed there too with no `merge_intent` at all — it was reviewed where the change first landed and waits on the operator's merge; the row says "Your backport", sorts after the approvals, and somebody else's backport is never added this way. The same read also fills `approval_count` (every reviewer's latest verdict) and, for queued PRs and the operator's own, `ci_status` — nothing wrote either before, so the merge queue's eligibility checklist was decorative. Both paths sync it: `_refresh_pull_request` — the project poll's refresh, which the own-PR scan's `author:`/`reviewed-by:`/`involves:` hits also go through (via `refresh_pull_request_by_number`), and therefore where approvals on PRs the listing never reached are found — and `ingest_single_pr`, the dashboard's on-demand lookup. A failed reviews read keeps the stored answer; a rate-limit window must not empty the queue. With `merge_readiness.enabled` (the default) the two queues share one reviews read, and `ci_status` comes from the readiness checks read rather than a second CI call; `approval_count` is this sync's (the forge's count, bots included).
- **Difficulty is a model choice, not prompt text.** `config/model_routing.py` maps each LLM task (`judge`, `tone_guard`, `security_triage`, `check:<name>`, ...) to a tier (`fast` / `standard` / `reasoning` / `thinking` / custom) via `TASK_DEFAULT_TIERS` + `model_routing.tasks`, and each tier to a backend via `model_routing.tiers` (connection fields inherited from `llm_backends[0]`). A call site does `explicit feature backend or routed_backend(oc, task) or <its old default>`, or `with_routed_first` for fallthrough lists. `routed_backend` returns `None` when no tier is configured, so an operator.yaml without the block behaves exactly as before; an unset tier falls back (`thinking` to `reasoning`, every tier to `standard`). `check:test-runtime` defaults to `thinking` (qwen3.8-27b with thinking on: 5/5 on the live measurement, 0/5 with it off). The main review is not routed: it always runs every `llm_backends` entry. A new LLM consumer should name a task and add it to `TASK_DEFAULT_TIERS` rather than read `llm_backends[0]` directly. The worker probes tiers at boot (`_check_model_tiers`), disables a dead one so its tasks fall back, and logs the routing table; `show_config` prints the same table.
- **The cycle polls; runners review.** `_run_cycle` polls every project on the main thread and queues each refreshed PR on a `ReviewPool` (`worker/review_pool.py`) of `worker_pool.review_concurrency` threads (default 10), each in its own checkout lane `review-<n>`; the backfill queues onto the same pool. While the runners work, the main thread's tick runs the 10-minute open-PR sync — which closes PRs that left the listing *and* ingests ones that appeared (`poller.sync_open_pull_requests`); new PRs join the back of the queue, the operator's own the front — and drains interactive commands. The **own/mentioned-PR scan** (`_scan_operator_prs`: `author:`, `reviewed-by:`, `involves:` searches) runs at the start of every cycle, before any project is polled, and again from the main thread's turns every `worker_pool.operator_scan_minutes` (default 10) — it used to run once, after the poll phase's reviews, which on Spark was hours in. A hit is refreshed only if the poll's own unchanged test (`_needs_refresh(..., partial=True)` — a search hit has no head or requested reviewers) says it moved, and then through the poll's refresh (`refresh_pull_request_by_number`), not the dashboard's lighter `ingest_single_pr`: blame-informed score, stale-marking on a push, `last_polled_at`. What it refreshed is queued for review — the operator's own at the front — unless this cycle already queued it. Per-PR *refreshes* (forge reads + blame) run `worker_pool.refresh_concurrency` (default 4) at a time via `core/concurrency.map_ordered` — in the poll, the mid-cycle sync and the scan — which yields in input order with at most N in flight, so the poll's consecutive-failure bail-out still stops spending API calls. `repo_manager.ensure_sha_fetched` holds a per-clone lock (concurrent `git fetch`es race on ref locks) and `cve_history` one per repo for its cold-cache scan. Within one PR, `run_enabled_checks` makes its LLM calls concurrently and then calibrates / tone-guards / persists serially in config order. Every OpenAI-compatible call takes a slot from `LLMBackendConfig.max_parallel_requests` (keyed on base_url + api_key_env, inherited by tiers), because llm.apache.org allows 4 in flight per key and 429s the fifth. The binding limit is the per-key token budget, though (500K tokens/minute, counting cached prompt tokens; over it, a 60s Retry-After): `max_tokens_per_minute` paces every call on a rolling window shared the same way, synced from the gateway's `x-ratelimit-api_key-remaining-tokens` header. Throughput is that budget divided by tokens per PR, so the checks spend tokens deliberately: source-only diffs for code-behaviour checks (`diff_scope`), regex gates for narrow ones (`checks/diff_gates.py`), one fence nonce per PR so the prefix cache serves every check after the first, and an input fingerprint so a rebase or a test-only push does not re-ask a check whose input did not change. A pool of 1 runs inline, which is also how the old serial behaviour comes back. **Agent-CLI reviewers can have threads of their own** (`worker_pool.agent_concurrency`, `worker/agent_pool.py`; default 0 = inline as before): a coding agent takes minutes per PR, so with N > 0 every review-runner path — the cycle, the backfill, Force Run Agents — runs `process_pr` with `scope="llm"` (`default_review_scope`), and N agent threads in lanes `agent-<n>` run `scope="agents"` on whichever open PR still owes an agent review, read off `agent_runs` (no queue to lose): the operator's own first, then most recently updated. Force Run Agents hands the agents over by dropping their run records (`forget_agent_runs`). A gate-declined PR cools for `agent_retry_minutes` or until its head moves.
- **The watcher finds change; the cycle reviews it.** `worker/watcher.py` is a thread beside the cycle (`watch.interval_seconds`, default 60; 0 is off). Each check asks every project whose client has `supports_updated_since` for `GET /pulls?state=all&sort=updated` back to a per-project watermark (`poller.sync_recent_pull_requests`): new and reopened PRs are ingested, closed/merged ones closed with `merged_at` (positive evidence, so it works past the 1000-PR listing cap where the absence-based reap refuses), and moved PRs a watched user is involved in (author / requested reviewer / assignee in the listing, or `is_operator_pr` / `is_mentioned` / merge-intent / candidate on the row) refreshed, at most `max_refreshes_per_check`. Every other move is *deferred* to the poll on purpose — refreshing every bot comment on Spark the minute it lands would eat the hourly quota. The first look at a project only sets the watermark (the cycle's poll is about to run). The watcher's moved-test is `_needs_refresh(..., timer=False)`: no refresh timer and no degraded-row finishing, since it re-reads a two-minute overlap every minute (an empty `score_breakdown` is also just a PR no signal fired on). A refresh cap that cuts PRs off resumes the watermark from the newest one cut (`RecentSync.resume_from`). A walk that falls short of the watermark (more than ~300 moved, e.g. after an outage) is walked again at once at `CATCH_UP_PAGES`, and if that falls short too the watcher runs the full `sync_open_pull_requests` re-listing itself; if that fails the watermark stays put so the next check tries again. A row with no `base_sha` (its first refresh died after the upsert) is finished like a new PR. `GitHubClient._get` sends `If-None-Match` for every read (`backends/conditional_cache.py`); a 304 is free against the primary limit and comes back to the caller as the cached 200, which is what makes a minutely check affordable. The watcher writes to the DB directly and hands review candidates to the cycle (`drain_for_review`), which queues them at its next turn — the pool and `reviewed_pks` stay the main thread's. A refresh registers in `poller._refreshes_in_flight`; the watcher skips a PR another thread is refreshing (advisory only — the poll never skips). The mid-cycle full re-listing skips only the projects `Watcher.covers` — whose last check succeeded and read everything that moved; a failing, truncated, unauthenticated (a 304 is free only with a token) or unsupported-forge project stays the cycle's, and a failure is said once at WARNING and its recovery at INFO. **Which user, and how:** `watch.users` lists accounts, each `source: notifications | search | auto`. Notifications are always the *token owner's* inbox and GitHub refuses them to fine-grained and app tokens, so a notifications user needs a classic PAT of their own (`token:`, else the polling token) and the probe checks `GET /user` matches before trusting it; a definitive no falls back to search with a log line saying why (WARNING when explicitly configured, INFO for auto), a transient failure leaves the user `probing` (searched meanwhile, retried each check), but a non-rate-limit 401/403 from `GET /user` (a dead token, an app token with no user) is definitive, and an unauthenticated polling client is never probed. A notification whose refresh keeps failing is dropped after `MAX_NOTIFICATION_RETRIES` rather than pinning the watermark; one for a PR another thread is refreshing (`RefreshInProgressError`) is retried, not counted as done. The operator is always watched, listed or not, and `forge: ""` means searched on every forge. A notifications user is still searched every `search_backstop_minutes` (default 10 — notifications say what moved, searches say what the whole set is, and a push to a reviewed PR notifies nobody); a search user every `operator_scan_minutes` (`runner._search_users_due`, one clock per user). Watching someone other than the operator keeps *their* PRs fresh; routing and queues stay the operator's.
- **A skipped step logs why, at a level someone will see.** Almost every "X isn't working" report against this codebase has turned out to be a correctly-configured gate declining to run, invisibly: the review pipeline's drafts-exist skip returned an empty list silently, the agent-CLI runner logged "no checkout could be prepared" at DEBUG and its caller logged nothing at all, and `_check_backends` didn't mention stub/ollama backends. So: a gate that stops configured work logs at INFO with the setting that changes it; a configured tool that can't run logs at WARNING; zero findings is logged as explicitly as N findings, because "it ran and the PR is clean" and "it never ran" must not look the same. `_run_cycle` ends with one `Cycle summary:` line counting agent runs by outcome, and warns naming the dominant gate when nothing ran at all. Per-PR detail stays at DEBUG — INFO per PR is 900 lines a cycle on Spark.

## Running the Project

```bash
# Guided setup (recommended for first time)
./scripts/setup.sh

# Or manual setup
cp config/examples/operator.yaml config/active/operator.yaml
cp .env.example .env  # secrets only (API keys)
make setup                          # creates venv, installs deps, migrates
make serve                          # dashboard
make worker                         # worker (separate terminal)

# Tests
make check                          # lint + typecheck + tests
make test                           # tests only
pytest tests/scoring/               # specific module
pytest -k "test_blame"              # specific test pattern

# Docker
docker compose up                   # dashboard + worker
docker compose up web               # dashboard only
```

## Preflight Checks (Claude Code Hooks)

Claude Code hooks automatically enforce code quality at two gates:

### Before every `git commit` (fast checks)
- `ruff check src/ tests/` — linting
- `ruff format --check src/ tests/` — formatting
- `mypy src/franktheunicorn/` — type checking

### Before every `git push` (full checks)
- All of the above, plus:
- `pytest -x --tb=short` — tests (fails fast, no coverage gating)

If any check fails, the commit or push is blocked and the agent must fix the issues first. The hook script lives at `.claude/hooks/pre-push-lint.sh`.

**Important for agents:** Always run `ruff check src/ tests/`, `ruff format --check src/ tests/`, and `mypy src/franktheunicorn/` after making changes and before committing. Fix all errors before staging. Do not commit code that has lint, format, or type errors — the hook will block the commit anyway, so check proactively to avoid wasted cycles.

## Version Roadmap Context

When working on features, know which version they belong to:

- **v1 (now):** PR ingestion, scoring, draft reviews, anti-patterns, dashboard, digest, test verification, workspace mode, Zombie Queue (closed-PR follow-up), CI Failures queue (classify a red run, draft the fix for the author), Fork Setup queue (CI never ran: diagnose the fork, draft the setting to change, approve waiting runs), Branch CI (red master / release line: dig in, name the likely culprit, bisect on only the failed part to confirm it, alert), Small & Old / Asking for Review tabs (unloved small PRs; authors pinging into silence), re-review rounds (frozen finding refs, a round cap, fixed/declined/open follow-up), finding precision with a blind audit
- **v1.25:** Direct agent feedback channel (Claude Code / Codex session links)
- **v1.5:** Community context search, JIRA, CodeRabbit, auto-posting, CLI triage
- **v1.75:** Rejection predictor (sklearn), auto-suppress low-value findings
- **v2:** Fine-tuned personal model (Axolotl), merge queue, shepherding, k8s

v1.5+ infrastructure (caches, models, optional commands, contextual data
sources, the auto-poster module, the curator/fine-tuning pipelines) is
present in the tree but feature-gated: enable a v1.5+ path only via
explicit project YAML or operator config — never as the default. Do not
add code that activates these paths automatically in v1 deployments.

## Common Tasks

### Adding a new scoring signal
1. Add the signal to `scoring/signals.py`
2. Add weight config to the project YAML schema in `config/schema.py`
3. Add to the scoring table in the design doc
4. Write unit tests in `tests/scoring/test_signals.py`
5. If it needs external data, implement both API + scrape paths

### Adding an area of interest
1. Add an entry to `review_areas_of_interest` in the project YAML (`name`, then any of `paths`, `keywords`, `title_keywords`, `labels`; see the comment block in `config/examples/projects/apache-spark.yaml`)
2. Check every path pattern against the project's real tree and every keyword against real PR titles — a keyword that is in the project's PR template matches everything
3. Leave `auto_review` off unless the area is narrow enough that every match is worth a full review
4. `python manage.py relabel_prs --dry-run` to see which open PRs join it, then without the flag

### Adding a new data source
1. Create `data_access/<source>/fetcher.py` with `FetchViaAPI` and `FetchViaScrape` classes
2. Both must return the same dataclass
3. Add contract tests
4. Add to the rate limiter config
5. Record fixtures with `review-agent record-fixtures`

### Adding a dashboard view
1. Add view function in `dashboard/views.py`
2. Add template in `dashboard/templates/dashboard/`
3. Add URL in `dashboard/urls.py`
4. If interactive, use htmx — return HTML fragments from POST endpoints
5. Add keyboard shortcut if applicable (update `dashboard/static/dashboard/shortcuts.js`)
6. Test with Django test client + verify mobile responsiveness

## External References

- [Master Design Document](docs/franktheunicorn-master-design.md)
- [Apache Spark Contributing Guide](https://spark.apache.org/contributing.html)
- [GitHub REST API: Pull Request Reviews](https://docs.github.com/en/rest/pulls/reviews)
- [GitHub REST API: Multi-line Comments](https://docs.github.com/en/rest/pulls/comments) — use `start_line` + `line` params
- [pyrate-limiter docs](https://github.com/vutran1710/PyrateLimiter)
- [htmx reference](https://htmx.org/reference/)
