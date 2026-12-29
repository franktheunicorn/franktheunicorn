"""URL routing for the dashboard app."""

from django.urls import path

from franktheunicorn.dashboard import views

app_name = "dashboard"

urlpatterns = [
    path("", views.index, name="index"),
    path("health/", views.health, name="health"),
    path("lookup/", views.lookup_pr, name="lookup_pr"),
    path(
        "pr/github/<str:owner>/<str:repo>/<int:pr_number>/", views.pr_by_coords, name="pr_by_coords"
    ),
    path("pr/<int:pr_id>/", views.pr_detail, name="pr_detail"),
    path("set-workspace/", views.set_workspace, name="set_workspace"),
    # Finding actions (htmx)
    path("draft/<int:draft_id>/approve/", views.approve_draft, name="approve_draft"),
    path("draft/<int:draft_id>/reject/", views.reject_draft, name="reject_draft"),
    path("draft/<int:draft_id>/reopen/", views.reopen_draft, name="reopen_draft"),
    path("precision/", views.finding_precision, name="finding_precision"),
    path("precision/audit/", views.finding_audit, name="finding_audit"),
    path("draft/<int:draft_id>/edit/", views.edit_draft, name="edit_draft"),
    path("draft/<int:draft_id>/recall/", views.recall_draft, name="recall_draft"),
    path("pr/<int:pr_id>/post/", views.post_review, name="post_review"),
    path("pr/<int:pr_id>/run-agents/", views.run_agents, name="run_agents"),
    path(
        "pr/<int:pr_id>/regenerate-findings/",
        views.regenerate_findings,
        name="regenerate_findings",
    ),
    path("pr/<int:pr_id>/run-dual-tests/", views.run_dual_tests, name="run_dual_tests"),
    path("pr/<int:pr_id>/analyze-ci/", views.analyze_ci, name="analyze_ci"),
    # Agent feedback (v1.25)
    path("pr/<int:pr_id>/compose-feedback/", views.compose_feedback, name="compose_feedback"),
    path("pr/<int:pr_id>/send-feedback/", views.send_feedback, name="send_feedback"),
    # Anti-pattern manager
    path("anti-patterns/", views.anti_pattern_list, name="anti_patterns"),
    path("anti-patterns/create/", views.anti_pattern_create, name="anti_pattern_create"),
    path(
        "anti-patterns/<int:ap_id>/delete/", views.anti_pattern_delete, name="anti_pattern_delete"
    ),
    path(
        "anti-patterns/<int:ap_id>/toggle/", views.anti_pattern_toggle, name="anti_pattern_toggle"
    ),
    # Stats
    path("stats/", views.stats, name="stats"),
    path("project/<int:project_id>/wipe-prs/", views.project_wipe_prs, name="project_wipe_prs"),
    # CI Failures queue: classify a red CI run and draft the fix for the author
    # (review/ci_failure.py). The scan queues worker commands; the three per-PR
    # endpoints swap the panel (update-branch merges the base in, then comments).
    path("ci-failures/scan/", views.ci_failure_scan, name="ci_failure_scan"),
    path("ci-failures/requeue-all/", views.ci_failure_requeue_all, name="ci_failure_requeue_all"),
    path(
        "pr/<int:pr_id>/ci-failure/classify/",
        views.ci_failure_classify,
        name="ci_failure_classify",
    ),
    path("pr/<int:pr_id>/ci-failure/post/", views.ci_failure_post, name="ci_failure_post"),
    path("pr/<int:pr_id>/ci-failure/dismiss/", views.ci_failure_dismiss, name="ci_failure_dismiss"),
    path(
        "pr/<int:pr_id>/ci-failure/freshness/",
        views.ci_failure_freshness,
        name="ci_failure_freshness",
    ),
    path(
        "pr/<int:pr_id>/ci-failure/update-branch/",
        views.ci_failure_update_branch,
        name="ci_failure_update_branch",
    ),
    # Branch CI (review/branch_ci.py): CI on the projects' own branches. The
    # sweep and the dig are worker commands; the verdict is a database write.
    path("branch-ci/", views.branch_ci_list, name="branch_ci_list"),
    path("branch-ci/check/", views.branch_ci_check_now, name="branch_ci_check_now"),
    path("branch-ci/<int:incident_id>/", views.branch_ci_detail, name="branch_ci_detail"),
    path("branch-ci/<int:incident_id>/dig/", views.branch_ci_redig, name="branch_ci_redig"),
    path("branch-ci/<int:incident_id>/bisect/", views.branch_ci_bisect, name="branch_ci_bisect"),
    path("branch-ci/<int:incident_id>/verdict/", views.branch_ci_verdict, name="branch_ci_verdict"),
    # Fork Setup queue (review/fork_setup.py): PRs whose CI never ran. The scan
    # and the per-PR check queue worker commands; post and approve are forge
    # writes behind a live re-read.
    path("fork-setup/scan/", views.fork_setup_scan, name="fork_setup_scan"),
    path("pr/<int:pr_id>/fork-setup/check/", views.fork_setup_check, name="fork_setup_check"),
    path("pr/<int:pr_id>/fork-setup/post/", views.fork_setup_post, name="fork_setup_post"),
    path("pr/<int:pr_id>/fork-setup/approve/", views.fork_setup_approve, name="fork_setup_approve"),
    path("pr/<int:pr_id>/fork-setup/dismiss/", views.fork_setup_dismiss, name="fork_setup_dismiss"),
    # Zombie Queue: closed-but-unmerged PRs whose JIRA is still open. The hunt
    # is a worker sweep (bulk priority); the two per-PR buttons live on the
    # detail page and swap the panel.
    path("zombies/scan/", views.zombie_scan, name="zombie_scan"),
    path("pr/<int:pr_id>/zombie/dismiss/", views.zombie_dismiss, name="zombie_dismiss"),
    path("pr/<int:pr_id>/zombie/reassess/", views.zombie_reassess, name="zombie_reassess"),
    # Merge queue (v2)
    path("merge-queue/", views.merge_queue_view, name="merge_queue"),
    path("pr/<int:pr_id>/merge/", views.merge_pr, name="merge_pr"),
    # Almost Ready to Merge: the candidate panel's buttons (htmx fragments)
    path("pr/<int:pr_id>/lgtm/", views.merge_candidate_lgtm, name="merge_candidate_lgtm"),
    path(
        "pr/<int:pr_id>/not-ready/",
        views.merge_candidate_dismiss,
        name="merge_candidate_dismiss",
    ),
    path(
        "pr/<int:pr_id>/request-rebase/",
        views.merge_candidate_request_rebase,
        name="merge_candidate_request_rebase",
    ),
    path(
        "pr/<int:pr_id>/refresh-readiness/",
        views.merge_candidate_refresh,
        name="merge_candidate_refresh",
    ),
    # Security report triage
    path("security/", views.security_report_list, name="security_list"),
    path("security/new/", views.security_report_create, name="security_create"),
    path("security/cve-match/", views.security_cve_match, name="security_cve_match"),
    path(
        "security/cve-match/<int:match_id>/confirm/",
        views.security_cve_match_confirm,
        name="security_cve_match_confirm",
    ),
    path(
        "security/cve-match/<int:match_id>/reject/",
        views.security_cve_match_reject,
        name="security_cve_match_reject",
    ),
    path(
        "security/cve-match/<int:match_id>/rerun/",
        views.security_cve_match_rerun,
        name="security_cve_match_rerun",
    ),
    # Bulk re-triage of every eligible report in the queue: procedural close
    # first, then LLM triage, then (for valid-looking ones) version mapping and
    # deep verification. Skips reports the operator already ruled on or that
    # carry a CVE. Queued through the worker like every other command.
    path(
        "security/rerun-triage/",
        views.security_report_rerun_triage,
        name="security_rerun_triage",
    ),
    # The narrower sibling: re-queue triage only for reports whose last triage
    # run failed in the worker, rather than every unruled report.
    path(
        "security/rerun-triage-failed/",
        views.security_report_rerun_triage_failed,
        name="security_rerun_triage_failed",
    ),
    # The cheap-only sibling: re-run the procedural auth-disabled close across
    # the queue with zero LLM cost. The one bulk action that works with no
    # backend configured.
    path(
        "security/rerun-procedural/",
        views.security_report_rerun_procedural,
        name="security_rerun_procedural",
    ),
    # Re-check duplicates across the whole backlog with the LLM title-grouping
    # pass: links the groups the model calls out and clears stale auto-links it
    # saw both halves of and declined to group. Hand-set links are left alone.
    path(
        "security/rerun-duplicates/",
        views.security_report_rerun_duplicates,
        name="security_rerun_duplicates",
    ),
    # Batch recheck: one cloud agent per project walks the last month of
    # commits and says which untriaged reports they already fixed.
    path(
        "security/recheck-fixed/",
        views.security_recheck_fixed,
        name="security_recheck_fixed",
    ),
    # The triaged-real fan-out: one cheap cloud agent per valid report answers
    # "is this issue fixed yet?".
    path(
        "security/check-valid-fixed/",
        views.security_check_valid_fixed,
        name="security_check_valid_fixed",
    ),
    # The two git-only backlog sweeps: which branch carries each fix, and which
    # reports a fix already landed for. Both fetch origin first; both are worker
    # commands because both are minutes of git per project.
    # Confirm / re-verify open reports against the code: git check for all,
    # optionally the coding agent for a capped batch. Scoped by the agent field.
    path("security/reverify/", views.security_reverify, name="security_reverify"),
    path(
        "security/match-branches/",
        views.security_match_branches,
        name="security_match_branches",
    ),
    path(
        "security/scan-fixed/",
        views.security_scan_fixed,
        name="security_scan_fixed",
    ),
    # Close reports the checks ruled fixed: reads the recheck/fix-landed
    # verdicts and moves matching reports to the closed archive. In-request,
    # like the other bulk DB-only buttons.
    path(
        "security/close-addressed/",
        views.security_close_addressed,
        name="security_close_addressed",
    ),
    # Did the recorded fix land upstream? The per-report button queues a git
    # ancestry check; the two list-page buttons are the git sweep over every
    # project and the cloud-agent fallback for what git couldn't settle.
    path(
        "security/<int:report_id>/fix-landed/",
        views.security_check_fix_landed,
        name="security_check_fix_landed",
    ),
    path(
        "security/fixes-landed/",
        views.security_check_fixes_landed,
        name="security_check_fixes_landed",
    ),
    path(
        "security/cve-fixes-landed/",
        views.security_check_cve_fixes_landed,
        name="security_check_cve_fixes_landed",
    ),
    path(
        "security/fix-landed-recheck/",
        views.security_fix_landed_recheck,
        name="security_fix_landed_recheck",
    ),
    # The ASF CVE process service (cveprocess.apache.org): the token paste card
    # lives on the list page because tokens are per-PMC, not per-report.
    path(
        "security/cve-token/",
        views.security_cve_token_save,
        name="security_cve_token_save",
    ),
    # Bulk import: a zip of report files, same importer as import_security_zip.
    path("security/upload/", views.security_report_upload, name="security_upload"),
    # The undo for one: delete every report that came from a named archive.
    path("security/drop-archive/", views.security_archive_drop, name="security_archive_drop"),
    # Relabel an archive's reports with the agent that produced them (backfill).
    path(
        "security/archive-agent/",
        views.security_archive_set_agent,
        name="security_archive_set_agent",
    ),
    # Round-trip through a shared spreadsheet, for a backlog other people rule on.
    # ".csv" in the path so a browser and a shell both name the download sensibly.
    path("security/export.csv", views.security_report_export_csv, name="security_export_csv"),
    path(
        "security/agreement.csv",
        views.security_triage_agreement_csv,
        name="security_agreement_csv",
    ),
    path("security/import-csv/", views.security_report_import_csv, name="security_import_csv"),
    path("security/undo-import/", views.security_report_undo_import, name="security_undo_import"),
    # Read-only transparency: everything the email scanner has looked at.
    path("security/email-activity/", views.email_activity, name="email_activity"),
    # Learned triage guidance overview (iterative learning loop), and the button
    # that distills accumulated feedback + the operator's own rulings on demand.
    path("security/guidance/", views.security_guidance_list, name="security_guidance"),
    path(
        "security/guidance/distill/",
        views.security_guidance_distill,
        name="security_guidance_distill",
    ),
    path(
        "security/<int:report_id>/",
        views.security_report_detail,
        name="security_detail",
    ),
    # One report's agent label: the relabel for pasted/emailed reports, which
    # have no archive for the bulk relabel to reach.
    path(
        "security/<int:report_id>/agent/",
        views.security_report_set_agent,
        name="security_set_agent",
    ),
    path(
        "security/<int:report_id>/triage/",
        views.security_report_triage,
        name="security_triage",
    ),
    path(
        "security/<int:report_id>/accept-triage/",
        views.security_report_accept_triage,
        name="security_accept_triage",
    ),
    path(
        "security/<int:report_id>/versions/",
        views.security_report_versions,
        name="security_versions",
    ),
    path(
        "security/<int:report_id>/verdict/",
        views.security_report_verdict,
        name="security_verdict",
    ),
    path(
        "security/<int:report_id>/feedback/",
        views.security_report_feedback,
        name="security_feedback",
    ),
    path(
        "security/<int:report_id>/sandbox/",
        views.security_report_sandbox,
        name="security_sandbox",
    ),
    # Deep verification: an agent reads the code, per active branch, and says
    # whether the reported vulnerability is actually there.
    path(
        "security/<int:report_id>/verify/",
        views.security_report_verify,
        name="security_verify",
    ),
    # Exploit verification: an agent attempts to reproduce the exploit on the
    # default branch — set up the preconditions, run the PoC, observe.
    path(
        "security/<int:report_id>/verify-exploit/",
        views.security_report_verify_exploit,
        name="security_verify_exploit",
    ),
    path(
        "security/<int:report_id>/evaluate-patch/",
        views.security_report_evaluate_patch,
        name="security_evaluate_patch",
    ),
    path(
        "security/<int:report_id>/mine-hardening/",
        views.security_report_mine_hardening,
        name="security_mine_hardening",
    ),
    path(
        "security/mine-hardening-ideas/",
        views.security_mine_hardening_ideas,
        name="security_mine_hardening_ideas",
    ),
    # One-click fix: a Cursor cloud agent applies the scanner's patch, scrubs
    # the wording, and pushes an innocuously-named branch to the fork. The
    # refresh asks the API and the fork where the run got to.
    path(
        "security/<int:report_id>/fix/",
        views.security_report_fix,
        name="security_fix",
    ),
    path(
        "security/<int:report_id>/fix/refresh/",
        views.security_report_fix_refresh,
        name="security_fix_refresh",
    ),
    path(
        "security/<int:report_id>/map-versions/",
        views.security_report_map_versions,
        name="security_map_versions",
    ),
    path(
        "security/<int:report_id>/find-introduction/",
        views.security_report_find_introduction,
        name="security_find_introduction",
    ),
    path(
        "security/<int:report_id>/cve-check/",
        views.security_report_cve_check,
        name="security_cve_check",
    ),
    # Allocate a CVE id, read the record back, and push the advisory JSON —
    # the three things the cveprocess API does. All in-request: one HTTP call
    # each, with the operator standing there.
    path(
        "security/<int:report_id>/cve-allocate/",
        views.security_cve_allocate,
        name="security_cve_allocate",
    ),
    path(
        "security/<int:report_id>/cve-state/",
        views.security_cve_state,
        name="security_cve_state",
    ),
    path(
        "security/<int:report_id>/cve-advisory/",
        views.security_cve_advisory_preview,
        name="security_cve_advisory_preview",
    ),
    path(
        "security/<int:report_id>/cve-advisory/push/",
        views.security_cve_advisory_push,
        name="security_cve_advisory_push",
    ),
    # Bug Review — non-security bugs found by the introduced-CVE scan,
    # with proposed patches. A separate queue so they don't drown the
    # security triage backlog.
    path("bugs/", views.bug_review_list, name="bug_review_list"),
    path("bugs/<int:bug_id>/", views.bug_review_detail, name="bug_review_detail"),
    path("bugs/<int:bug_id>/dismiss/", views.bug_review_dismiss, name="bug_review_dismiss"),
    path("bugs/<int:bug_id>/fix/", views.bug_review_fix, name="bug_review_fix"),
    # Hardening ideas — ordinary improvements mined from CVE reports.
    path("hardening/", views.hardening_ideas_list, name="hardening_ideas_list"),
    path("hardening/<int:idea_id>/", views.hardening_idea_detail, name="hardening_idea_detail"),
    path(
        "hardening/<int:idea_id>/dismiss/",
        views.hardening_idea_dismiss,
        name="hardening_idea_dismiss",
    ),
    path(
        "hardening/<int:idea_id>/filed/",
        views.hardening_idea_filed,
        name="hardening_idea_filed",
    ),
    path(
        "hardening/<int:idea_id>/fixed/",
        views.hardening_idea_fixed,
        name="hardening_idea_fixed",
    ),
    path(
        "hardening/<int:idea_id>/confirm/",
        views.hardening_idea_confirm,
        name="hardening_idea_confirm",
    ),
]
