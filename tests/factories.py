"""factory_boy factories for franktheunicorn models, plus shared test doubles."""

from __future__ import annotations

from decimal import Decimal
from typing import Any
from unittest.mock import MagicMock

import factory  # type: ignore[import-untyped]

from franktheunicorn.config.models import (
    LLMBackendConfig,
    OperatorConfig,
    SecurityFixAgentConfig,
    SecurityTriageConfig,
)
from franktheunicorn.core.models import (
    AgentFeedback,
    Alert,
    AntiPattern,
    BranchCIBisect,
    BranchCIIncident,
    BranchCISeries,
    CICheckHistory,
    CIFailureAssessment,
    CostRecord,
    CVEAPIToken,
    DependencyChange,
    EmailScanRecord,
    ForkSetupAssessment,
    HardeningIdea,
    IntroducedBug,
    LLMBackendFallback,
    MergeReadinessFeedback,
    OperatorAction,
    Project,
    PullRequest,
    ReviewDraft,
    SecurityRecheckRun,
    SecurityReport,
    SecurityTriageFeedback,
    SecurityTriageGuidance,
    TestRun,
    WorkerCommand,
    ZombieAssessment,
    ZombieScanState,
)
from franktheunicorn.review.backends.stub_backend import StubBackend


class ProjectFactory(factory.django.DjangoModelFactory):  # type: ignore[misc]
    """Factory for Project model instances."""

    class Meta:
        model = Project

    owner = factory.Sequence(lambda n: f"org-{n}")
    repo = factory.Sequence(lambda n: f"repo-{n}")
    review_context = "general open-source"
    name = factory.LazyAttribute(lambda o: f"{o.owner}-{o.repo}")
    project_type = "personal"
    config_yaml = ""
    enabled = True
    contributors_cache = factory.LazyFunction(list)
    contributors_cache_status = "unknown"


class PullRequestFactory(factory.django.DjangoModelFactory):  # type: ignore[misc]
    """Factory for PullRequest model instances."""

    class Meta:
        model = PullRequest

    project = factory.SubFactory(ProjectFactory)
    github_id = factory.Sequence(lambda n: 1000 + n)
    number = factory.Sequence(lambda n: n + 1)
    title = factory.Faker("sentence", nb_words=6)
    author = factory.Faker("user_name")
    state = "open"
    url = factory.LazyAttribute(
        lambda o: f"https://github.com/{o.project.owner}/{o.project.repo}/pull/{o.number}"
    )
    diff_url = ""
    body = ""
    labels = factory.LazyFunction(list)
    requested_reviewers = factory.LazyFunction(list)
    assignees = factory.LazyFunction(list)
    changed_files = factory.LazyFunction(list)
    additions = 0
    deletions = 0
    interest_score = 0.0
    score_breakdown = factory.LazyFunction(dict)
    is_draft = False
    likely_ai_generated = False
    is_operator_pr = False
    is_new_contributor = False
    is_low_context = False
    is_likely_unowned = False
    has_test_coverage = None
    ai_agent_source = ""
    agent_session_url = ""
    agent_task_id = ""
    queue = "review"


class ReviewDraftFactory(factory.django.DjangoModelFactory):  # type: ignore[misc]
    """Factory for ReviewDraft model instances."""

    class Meta:
        model = ReviewDraft

    pull_request = factory.SubFactory(PullRequestFactory)
    file_path = factory.Faker("file_path", extension="py")
    line_number = factory.Faker("random_int", min=1, max=500)
    comment_body = factory.Faker("paragraph")
    suggestion = ""
    confidence = 0.5
    sources = factory.LazyFunction(lambda: ["agent"])
    category = "other"
    severity = "nit"
    rejection_probability = None
    is_auto_suppressed = False
    code_context = ""
    status = "pending"
    edited_body = ""
    backend_used = ""


class AntiPatternFactory(factory.django.DjangoModelFactory):  # type: ignore[misc]
    """Factory for AntiPattern model instances."""

    class Meta:
        model = AntiPattern

    pattern_text = factory.Faker("sentence")
    description = factory.Faker("paragraph")
    weight = 1.0
    times_triggered = 0
    is_active = True
    project = None


class OperatorActionFactory(factory.django.DjangoModelFactory):  # type: ignore[misc]
    """Factory for OperatorAction model instances."""

    class Meta:
        model = OperatorAction

    action_type = "accept_draft"
    review_draft = None
    pull_request = factory.SubFactory(PullRequestFactory)
    notes = ""


class CostRecordFactory(factory.django.DjangoModelFactory):  # type: ignore[misc]
    """Factory for CostRecord model instances."""

    class Meta:
        model = CostRecord

    project = factory.SubFactory(ProjectFactory)
    pull_request = None
    action_type = "review"
    backend = "claude"
    tokens_in = 1000
    tokens_out = 500
    estimated_cost_usd = Decimal("0.0150")
    duration_seconds = 2.5


class DependencyChangeFactory(factory.django.DjangoModelFactory):  # type: ignore[misc]
    """Factory for DependencyChange model instances."""

    class Meta:
        model = DependencyChange

    pull_request = factory.SubFactory(PullRequestFactory)
    package_name = factory.Sequence(lambda n: f"package-{n}")
    ecosystem = "python"
    old_version = "1.0.0"
    new_version = "2.0.0"
    source_file = "requirements.txt"
    changelog_url = ""
    changelog_text = ""
    repository_url = ""
    breaking_changes_detected = False
    deprecations_detected = False
    changelog_fetch_error = ""


class TestRunFactory(factory.django.DjangoModelFactory):  # type: ignore[misc]
    """Factory for TestRun model instances."""

    # Keep pytest from collecting this as a test class (name starts with
    # "Test"; factory_boy's __new__ triggers a PytestCollectionWarning).
    __test__ = False

    class Meta:
        model = TestRun

    pull_request = factory.SubFactory(PullRequestFactory)
    run_type = "pr_branch"
    status = "pending"
    test_scope = factory.LazyFunction(list)
    container_image = "python:3.12-slim"


class MergeReadinessFeedbackFactory(factory.django.DjangoModelFactory):  # type: ignore[misc]
    """Factory for MergeReadinessFeedback (almost-ready-to-merge verdicts)."""

    class Meta:
        model = MergeReadinessFeedback

    pull_request = factory.SubFactory(PullRequestFactory)
    project = factory.LazyAttribute(lambda o: o.pull_request.project)
    verdict = "not-ready"
    reason_code = ""
    reason_text = ""
    head_sha = ""
    features = factory.LazyFunction(dict)


class CICheckHistoryFactory(factory.django.DjangoModelFactory):  # type: ignore[misc]
    """Factory for CICheckHistory (learned flakiness per CI check)."""

    class Meta:
        model = CICheckHistory

    project = factory.SubFactory(ProjectFactory)
    check_name = factory.Sequence(lambda n: f"check-{n}")
    flaky_count = 0
    real_count = 0


class AgentFeedbackFactory(factory.django.DjangoModelFactory):  # type: ignore[misc]
    """Factory for AgentFeedback model instances."""

    class Meta:
        model = AgentFeedback

    pull_request = factory.SubFactory(PullRequestFactory)
    assessment = "good"
    feedback_body = factory.Faker("paragraph")
    feedback_method = "session-url"


class SecurityReportFactory(factory.django.DjangoModelFactory):  # type: ignore[misc]
    """Factory for SecurityReport model instances."""

    class Meta:
        model = SecurityReport

    project = factory.SubFactory(ProjectFactory)
    title = factory.Sequence(lambda n: f"Security Report #{n}")
    raw_text = factory.Faker("paragraph")
    source = "paste"
    reporter_name = ""
    reporter_email = ""
    status = "new"
    parsed_component = ""
    parsed_poc = ""
    parsed_impact = ""
    assessed_severity = "unknown"
    triage_summary = ""
    is_expected_behavior = False
    expected_behavior_explanation = ""
    poc_assessment = ""
    poc_plausible = None
    poc_plausible_verdict = ""
    cve_matches = factory.LazyFunction(list)
    matched_cve_id = ""
    operator_notes = ""


class HardeningIdeaFactory(factory.django.DjangoModelFactory):  # type: ignore[misc]
    """Factory for HardeningIdea (ordinary improvement mined from a CVE report)."""

    class Meta:
        model = HardeningIdea

    project = factory.SubFactory(ProjectFactory)
    source_report = factory.SubFactory(SecurityReportFactory)
    fingerprint = factory.Sequence(lambda n: f"{'a' * 63}{n % 10}")
    title = factory.Sequence(lambda n: f"Tighten validation #{n}")
    description = factory.Faker("paragraph")
    category = "hardening"
    severity = "minor"
    file_path = "src/example.py"
    draft_ticket_title = factory.LazyAttribute(lambda o: o.title)
    draft_ticket_body = ""
    still_exists = "yes"
    status = "new"


class CVEAPITokenFactory(factory.django.DjangoModelFactory):  # type: ignore[misc]
    """Factory for CVEAPIToken (pasted ASF CVE process Bearer tokens)."""

    class Meta:
        model = CVEAPIToken

    pmc = "spark"
    op = "allocate"
    token = factory.Sequence(lambda n: f"test-token-{n}")


class SecurityRecheckRunFactory(factory.django.DjangoModelFactory):  # type: ignore[misc]
    """Factory for SecurityRecheckRun (batch recheck agent run) instances."""

    class Meta:
        model = SecurityRecheckRun

    project = factory.SubFactory(ProjectFactory)
    agent_id = factory.Sequence(lambda n: f"bc-recheck-{n}")
    run_id = factory.Sequence(lambda n: f"run-recheck-{n}")
    status = "launched"
    report_count = 1
    detail = ""


class WorkerCommandFactory(factory.django.DjangoModelFactory):  # type: ignore[misc]
    """Factory for WorkerCommand (a job queued for the worker) instances.

    Targetless by default, like the git sweeps and the recheck poll; a test that
    needs a target passes ``security_report=`` or ``pull_request=``. Built through
    the model rather than ``security.queue`` on purpose: a test of the queue's
    dedup needs rows the queue didn't vet.
    """

    class Meta:
        model = WorkerCommand

    command = "match_security_branches"
    status = "pending"
    priority = 0
    kwargs = factory.LazyFunction(dict)


def patched_report(**kwargs: Any) -> Any:
    """A SecurityReport with a scanner patch bundle, ready for the fix agent."""
    defaults = {
        "finding_id": "f086",
        "proposed_patch": "--- a/core/Foo.java\n+++ b/core/Foo.java\n@@ -1 +1 @@\n-bad\n+good\n",
        "proposed_patch_path": "PATCHES/bug_86/patch.diff",
        "source_archive": "scan-spark-20260811.zip",
    }
    defaults.update(kwargs)
    return SecurityReportFactory(**defaults)


def make_operator_config(**fix_agent_kwargs: Any) -> OperatorConfig:
    """An operator config with the fix-agent section filled in.

    The fix agent and the batch recheck both read it, so both test suites build
    it the same way.
    """
    return OperatorConfig(
        github_username="holden",
        security_triage=SecurityTriageConfig(fix_agent=SecurityFixAgentConfig(**fix_agent_kwargs)),
    )


def cursor_response(payload: dict[str, Any], status_code: int = 200) -> MagicMock:
    """A mock httpx.Response shaped like the Cursor API's answers."""
    response = MagicMock()
    response.status_code = status_code
    response.json.return_value = payload
    response.text = str(payload)
    return response


class EmailScanRecordFactory(factory.django.DjangoModelFactory):  # type: ignore[misc]
    """Factory for EmailScanRecord (email-reading audit) instances."""

    class Meta:
        model = EmailScanRecord

    message_id = factory.Sequence(lambda n: f"<scan-{n}@example.com>")
    subject = factory.Faker("sentence", nb_words=6)
    from_name = factory.Faker("name")
    from_email = factory.Faker("email")
    is_forwarded = False
    matched_keywords = factory.LazyFunction(list)
    classified_security = False
    action = "skipped_not_security"
    security_report = None


class AlertFactory(factory.django.DjangoModelFactory):  # type: ignore[misc]
    """Factory for Alert model instances."""

    class Meta:
        model = Alert

    alert_type = "working-overlap"
    dedup_key = factory.Sequence(lambda n: f"working-overlap:pr:{10_000 + n}")
    project = None
    pull_request = None
    security_report = None
    title = factory.Sequence(lambda n: f"Alert #{n}")
    reasons = factory.LazyFunction(list)
    email_sent = False
    emailed_at = None


class SecurityTriageFeedbackFactory(factory.django.DjangoModelFactory):  # type: ignore[misc]
    """Factory for SecurityTriageFeedback model instances."""

    class Meta:
        model = SecurityTriageFeedback

    report = factory.SubFactory(SecurityReportFactory)
    project = None
    agreed = True
    operator_comment = ""
    triage_summary_snapshot = ""
    assessed_severity_snapshot = ""


class SecurityTriageGuidanceFactory(factory.django.DjangoModelFactory):  # type: ignore[misc]
    """Factory for SecurityTriageGuidance model instances."""

    class Meta:
        model = SecurityTriageGuidance

    project = None
    guidance_text = factory.Faker("paragraph")
    source_feedback_count = 0
    is_active = True


class LLMBackendFallbackFactory(factory.django.DjangoModelFactory):  # type: ignore[misc]
    """Factory for LLMBackendFallback model instances."""

    class Meta:
        model = LLMBackendFallback

    provider = "openai"
    model = factory.Sequence(lambda n: f"gpt-4o-{n}")
    base_url = ""
    token_param = "max_completion_tokens"
    supports_json_object = True


class ZombieAssessmentFactory(factory.django.DjangoModelFactory):  # type: ignore[misc]
    """Factory for ZombieAssessment: a closed-unmerged PR with an open JIRA.

    The PR it hangs off is closed and in the zombie queue by default, which
    is the only state the scan ever creates one in.
    """

    class Meta:
        model = ZombieAssessment

    pull_request = factory.SubFactory(PullRequestFactory, state="closed", queue="zombie")
    jira_ticket_id = factory.LazyAttribute(lambda o: f"SPARK-{o.pull_request.number}")
    jira_status = "Open"
    jira_summary = ""
    jira_url = factory.LazyAttribute(
        lambda o: f"https://issues.apache.org/jira/browse/{o.jira_ticket_id}"
    )
    verdict = "unassessed"
    needed_changes = factory.LazyFunction(list)
    disposition = "pending"
    attempts = 0


def _lane_of(causes: list[str]) -> str:
    """review.ci_failure.lane_for, over the causes of a factory row's findings."""
    if not causes or any(c not in ("flake", "pre-existing") for c in causes):
        return "real"
    return "base" if "pre-existing" in causes else "flake"


class CIFailureAssessmentFactory(factory.django.DjangoModelFactory):  # type: ignore[misc]
    """Factory for CIFailureAssessment: an open PR whose CI is red on its head.

    The PR it hangs off is failing CI on ``head1`` by default, and the row
    describes that head — the state the CI Failures tab lists.
    """

    class Meta:
        model = CIFailureAssessment

    pull_request = factory.SubFactory(
        PullRequestFactory,
        head_sha="head1",
        ci_checks_sha="head1",
        ci_status="fail",
        ci_checks=factory.LazyFunction(
            lambda: [{"name": "Build", "status": "completed", "conclusion": "failure"}]
        ),
    )
    head_sha = factory.LazyAttribute(lambda o: o.pull_request.head_sha)
    status = "unclassified"
    failing_checks = factory.LazyFunction(lambda: ["Build"])
    failures = factory.LazyFunction(list)
    # What classify() would have written for these findings: "" until the row
    # is classified, then the tab its causes put it in.
    lane = factory.LazyAttribute(
        lambda o: (
            "" if o.status != "classified" else _lane_of([str(f.get("cause")) for f in o.failures])
        )
    )
    categories = factory.LazyFunction(list)
    disposition = "pending"
    attempts = 0


class ForkSetupAssessmentFactory(factory.django.DjangoModelFactory):  # type: ignore[misc]
    """Factory for ForkSetupAssessment: a PR whose ``Build`` check is setup guidance.

    The PR is open with an ``action_required`` ``Build`` check stored for
    ``head1``, and the row is diagnosed as "Actions not enabled on the fork",
    with a draft — the state the Fork Setup tab lists.
    """

    class Meta:
        model = ForkSetupAssessment

    pull_request = factory.SubFactory(
        PullRequestFactory,
        author="newbie",
        head_sha="head1",
        head_branch="SPARK-1-fix",
        ci_checks_sha="head1",
        ci_status="fail",
        ci_checks=factory.LazyFunction(
            lambda: [{"name": "Build", "status": "completed", "conclusion": "action_required"}]
        ),
    )
    head_sha = factory.LazyAttribute(lambda o: o.pull_request.head_sha)
    status = "diagnosed"
    fork_full_name = "newbie/spark"
    problems = factory.LazyFunction(
        lambda: [
            {
                "kind": "actions-not-enabled",
                "who": "author",
                "summary": "GitHub Actions is not enabled on your fork, `newbie/spark`.",
                "remediation": "Open https://github.com/newbie/spark/actions and enable them.",
                "evidence": "",
                "url": "https://github.com/newbie/spark/actions",
            }
        ]
    )
    kinds = factory.LazyFunction(lambda: ["actions-not-enabled"])
    needs_author = True
    needs_maintainer = False
    covers_ci_failure = True
    comment_body = "Hi @newbie, please enable GitHub Actions on your fork."
    disposition = "pending"


class BranchCISeriesFactory(factory.django.DjangoModelFactory):  # type: ignore[misc]
    """Factory for BranchCISeries: master's push build, last seen green."""

    class Meta:
        model = BranchCISeries

    project = factory.SubFactory(ProjectFactory)
    branch = "master"
    target_branch = "master"
    workflow_id = factory.Sequence(lambda n: 1000 + n)
    workflow_name = "Build"
    workflow_path = ".github/workflows/build_main.yml"
    event = "push"


class BranchCIIncidentFactory(factory.django.DjangoModelFactory):  # type: ignore[misc]
    """Factory for BranchCIIncident: an open, undug breakage of its series.

    Green at ``good1``, red from ``bad1``; ``project`` follows the series.
    """

    class Meta:
        model = BranchCIIncident

    series = factory.SubFactory(BranchCISeriesFactory)
    project = factory.LazyAttribute(lambda o: o.series.project)
    status = "open"
    first_bad_run_id = factory.Sequence(lambda n: 50_000 + n)
    first_bad_run_url = factory.LazyAttribute(
        lambda o: f"https://github.com/{o.project.full_name}/actions/runs/{o.first_bad_run_id}"
    )
    first_bad_sha = "bad1"
    latest_bad_run_id = factory.LazyAttribute(lambda o: o.first_bad_run_id)
    latest_bad_run_url = factory.LazyAttribute(lambda o: o.first_bad_run_url)
    latest_bad_sha = "bad1"
    red_runs = 1
    last_good_run_id = factory.Sequence(lambda n: 40_000 + n)
    last_good_sha = "good1"
    failing_jobs = factory.LazyFunction(list)
    failed_tests = factory.LazyFunction(list)
    suspects = factory.LazyFunction(list)
    root_causes = factory.LazyFunction(list)
    dig_status = "pending"


class BranchCIBisectFactory(factory.django.DjangoModelFactory):  # type: ignore[misc]
    """Factory for BranchCIBisect: a finished bisect of its incident, no answer yet."""

    class Meta:
        model = BranchCIBisect

    incident = factory.SubFactory(BranchCIIncidentFactory)
    status = "done"
    verdict = ""
    trigger = "auto"
    good_sha = "good1"
    bad_sha = "bad1"
    range_size = 1
    targets = factory.LazyFunction(list)
    runs_used = 0
    max_runs = 10


class ZombieScanStateFactory(factory.django.DjangoModelFactory):  # type: ignore[misc]
    """Factory for ZombieScanState (one project's closed-PR cursor)."""

    class Meta:
        model = ZombieScanState

    project = factory.SubFactory(ProjectFactory)
    lowest_number_seen = None
    next_page = 1
    exhausted = False
    jira_retry = factory.LazyFunction(list)
    prs_examined = 0
    candidates_found = 0


class CannedLLMBackend(StubBackend):
    """A StubBackend whose every completion is one canned answer.

    For tests of the non-review ``metered_call`` paths (security triage,
    duplicate grouping): a real ``BaseLLMBackend`` so call sites need no
    ``type: ignore``, no SDK, and no cost rows — the token counters stay at
    zero, so ``record_cost`` no-ops. Records the user messages it was shown
    in ``calls`` so a test can assert what the model was actually asked.
    """

    def __init__(self, response: str):
        super().__init__(LLMBackendConfig(provider="stub"))
        self._response = response
        self.calls: list[str] = []

    def _call_api(self, system_prompt: str, user_message: str, api_key: str) -> str:
        del api_key
        self.calls.append(user_message)
        return self._response


class IntroducedBugFactory(factory.django.DjangoModelFactory):  # type: ignore[misc]
    """Factory for IntroducedBug model instances."""

    class Meta:
        model = IntroducedBug

    project = factory.SubFactory(ProjectFactory)
    title = factory.Sequence(lambda n: f"Bug #{n}")
    category = "correctness"
    severity = "important"
    file_path = "src/main/loop.py"
    line_start = 42
    line_end = 45
    description = factory.Faker("paragraph")
    proposed_patch = "- for i in range(n):\n+ for i in range(n + 1):"
    status = "new"
    commit = "deadbeefcafe"
