"""Tests for the interest scoring orchestrator (§2.1)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from franktheunicorn.config.models import ProjectConfig
from franktheunicorn.scoring.scorer import score_pull_request, score_pull_request_from_model
from franktheunicorn.scoring.signals import MAX_SCORE

_ALICE_PR: dict[str, object] = {
    "author": "alice",
    "requested_reviewers": [],
    "assignees": [],
    "changed_files": [],
    "additions": 0,
    "deletions": 0,
    "title": "Test PR",
    "body": "",
}


@pytest.mark.django_db
class TestScoringFromModel:
    def test_review_requested(self, make_pr: Any, spark_project_config: ProjectConfig) -> None:
        pr = make_pr(requested_reviewers=["holdenk"])
        _, bd = score_pull_request_from_model(pr, spark_project_config, "holdenk")
        assert "has_review_request" in bd

    def test_path_overlap(self, make_pr: Any, spark_project_config: ProjectConfig) -> None:
        pr = make_pr(changed_files=["sql/catalyst/rules/Opt.scala"])
        _, bd = score_pull_request_from_model(pr, spark_project_config, "holdenk")
        assert "path_overlap" in bd

    def test_frequent_contributor(self, make_pr: Any, spark_project_config: ProjectConfig) -> None:
        pr = make_pr(author="cloud-fan")
        _, bd = score_pull_request_from_model(pr, spark_project_config, "holdenk")
        assert "collaborator" in bd

    def test_new_contributor(self, make_pr: Any, spark_project_config: ProjectConfig) -> None:
        pr = make_pr(author="brand-new-person")
        _, bd = score_pull_request_from_model(pr, spark_project_config, "holdenk")
        assert "new_human_contributor" in bd

    def test_returning_not_new(self, make_pr: Any, spark_project_config: ProjectConfig) -> None:
        make_pr(author="returning")
        pr = make_pr(author="returning")
        _, bd = score_pull_request_from_model(pr, spark_project_config, "holdenk")
        assert "new_human_contributor" not in bd

    def test_bot_penalty(self, make_pr: Any, spark_project_config: ProjectConfig) -> None:
        pr = make_pr(author="dependabot[bot]")
        _, bd = score_pull_request_from_model(pr, spark_project_config, "holdenk")
        assert "ai_generated" in bd

    def test_jira_cache_boost(self, make_pr: Any, spark_project_config: ProjectConfig) -> None:
        from franktheunicorn.config.models import JiraConfig

        pr = make_pr(
            jira_cache={
                "ticket_id": "SPARK-12345",
                "creator": "Holden Karau",
            }
        )
        config = spark_project_config.model_copy(
            update={"jira": JiraConfig(enabled=True, priority_authors=["Holden Karau"])}
        )
        _, bd = score_pull_request_from_model(pr, config, "holdenk")
        assert "jira_linked" in bd
        assert "jira_priority_author_created" in bd

    def test_team_mentions_count_for_the_projects_own_org_only(
        self, make_pr: Any, spark_project_config: ProjectConfig
    ) -> None:
        """The org comes from the project config, so ``@types/node`` in a
        dependency bump on apache/spark is an npm scope, not a team."""
        pr = make_pr(author="alice")

        def ask(body: str) -> dict[str, float]:
            events = [{"author": "alice", "body": body, "created_at": "2026-01-01T00:00:00Z"}]
            _, bd = score_pull_request_from_model(
                pr, spark_project_config, "holdenk", comment_events=events
            )
            return bd

        assert "author_awaiting_maintainer" not in ask("Bumped @types/node, anyone?")
        assert "author_awaiting_maintainer" in ask("@apache/spark-committers could you look?")

    def test_score_normalized(self, make_pr: Any, spark_project_config: ProjectConfig) -> None:
        pr = make_pr()
        score, _ = score_pull_request_from_model(pr, spark_project_config, "holdenk")
        assert 0.0 <= score <= 1.0


class TestPureFunctionOrchestrator:
    def test_basic(self) -> None:
        pr = {**_ALICE_PR, "changed_files": ["src/a.py"]}
        score, bd = score_pull_request(pr, {"watched_paths": ["src/"]}, "holdenk")
        assert "path_overlap" in bd
        assert 0.0 <= score <= 1.0

    def test_keyword_match(self) -> None:
        pr = {**_ALICE_PR, "title": "Fix OOM in executor"}
        _, bd = score_pull_request(pr, {"watch_keywords": ["OOM"]}, "holdenk")
        assert "keyword_match" in bd

    def test_mentioned(self) -> None:
        pr = {**_ALICE_PR, "body": "cc @holdenk please review"}
        _, bd = score_pull_request(pr, {}, "holdenk")
        assert "mentioned_or_assigned" in bd

    def test_blame_integrated(self) -> None:
        blame = [{"file_path": "a.py", "authors": ["holdenk"]}]
        _, bd = score_pull_request(_ALICE_PR, {}, "holdenk", blame_data=blame)
        assert "touches_operator_code" in bd

    def test_collaborator_from_history(self) -> None:
        history = [{"author": "alice", "reviewer": "holdenk"}] * 3
        _, bd = score_pull_request(_ALICE_PR, {}, "holdenk", review_history=history)
        assert "collaborator" in bd
        assert "prior_review_history" in bd

    def test_collaborator_from_frequent(self) -> None:
        _, bd = score_pull_request(_ALICE_PR, {"frequent_contributors": ["alice"]}, "holdenk")
        assert "collaborator" in bd

    def test_llm_interest(self) -> None:
        pr = {**_ALICE_PR, "llm_interest": "high"}
        _, bd = score_pull_request(pr, {}, "holdenk")
        assert "llm_interest" in bd

    def test_jira_linked(self) -> None:
        pr = {**_ALICE_PR, "jira_cache": {"ticket_id": "SPARK-12345"}}
        _, bd = score_pull_request(pr, {"jira_enabled": True}, "holdenk")
        assert bd.get("jira_linked") == 5.0

    def test_jira_created_by_priority_author(self) -> None:
        pr = {
            **_ALICE_PR,
            "jira_cache": {
                "ticket_id": "SPARK-12345",
                "creator": "Holden Karau",
                "creator_username": "holdenk",
            },
        }
        _, bd = score_pull_request(
            pr,
            {"jira_enabled": True, "jira_priority_authors": ["Holden Karau"]},
            "holdenk",
        )
        # "double it and add a constant" is represented by jira_linked + created boost.
        assert bd.get("jira_linked") == 5.0
        assert bd.get("jira_priority_author_created") == 15.0

    def test_jira_commented_by_priority_author(self) -> None:
        pr = {
            **_ALICE_PR,
            "jira_cache": {
                "ticket_id": "SPARK-12345",
                "creator": "Someone Else",
                "recent_comments": [{"author": "Holden Karau"}],
            },
        }
        _, bd = score_pull_request(
            pr,
            {"jira_enabled": True, "jira_priority_authors": ["Holden Karau"]},
            "holdenk",
        )
        assert bd.get("jira_priority_author_commented") == 3.0

    def test_jira_priority_defaults_to_operator_username(self) -> None:
        pr = {
            **_ALICE_PR,
            "jira_cache": {"ticket_id": "SPARK-12345", "creator_username": "holdenk"},
        }
        _, bd = score_pull_request(pr, {"jira_enabled": True}, "holdenk")
        assert bd.get("jira_priority_author_created") == 15.0

    def test_jira_disabled_skips_jira_signals(self) -> None:
        pr = {**_ALICE_PR, "jira_cache": {"ticket_id": "SPARK-12345", "creator": "Holden Karau"}}
        _, bd = score_pull_request(pr, {"jira_enabled": False}, "holdenk")
        assert "jira_linked" not in bd
        assert "jira_priority_author_created" not in bd

    def test_custom_expression(self) -> None:
        _, bd = score_pull_request(_ALICE_PR, {}, "holdenk", custom_expressions=["0.5"])
        assert "custom_0" in bd
        assert bd["custom_0"] == 15.0  # 0.5 * default max_boost 30

    def test_custom_expression_max_boost(self) -> None:
        _, bd = score_pull_request(
            _ALICE_PR, {"custom_scoring_max_boost": 10}, "holdenk", custom_expressions=["0.5"]
        )
        assert bd["custom_0"] == 5.0  # 0.5 * configured max_boost 10

    def test_weight_override(self) -> None:
        pr = {**_ALICE_PR, "requested_reviewers": ["holdenk"]}
        _, bd = score_pull_request(pr, {"scoring_weights": {"has_review_request": 50}}, "holdenk")
        assert bd.get("has_review_request") == 50.0

    def test_weight_override_jira_linked(self) -> None:
        pr = {**_ALICE_PR, "jira_cache": {"ticket_id": "SPARK-12345"}}
        _, bd = score_pull_request(
            pr,
            {"jira_enabled": True, "scoring_weights": {"jira_linked": 10}},
            "holdenk",
        )
        assert bd.get("jira_linked") == 10.0

    def test_normalization(self) -> None:
        pr = {**_ALICE_PR, "requested_reviewers": ["holdenk"]}
        score, bd = score_pull_request(pr, {}, "holdenk")
        expected = round(max(0.0, min(1.0, sum(bd.values()) / MAX_SCORE)), 4)
        assert score == expected

    def test_graceful_no_data(self) -> None:
        score, _ = score_pull_request(_ALICE_PR, {}, "holdenk")
        assert 0.0 <= score <= 1.0

    def test_tuple_inputs_are_coerced(self) -> None:
        tuple_pr = {**_ALICE_PR, "requested_reviewers": ("holdenk",), "assignees": ("holdenk",)}
        tuple_score, tuple_bd = score_pull_request(
            tuple_pr, {"watched_paths": ("src/",)}, "holdenk"
        )

        list_pr = {**_ALICE_PR, "requested_reviewers": ["holdenk"], "assignees": ["holdenk"]}
        list_score, list_bd = score_pull_request(list_pr, {"watched_paths": ["src/"]}, "holdenk")

        assert tuple_bd == list_bd
        assert tuple_score == list_score


class TestRecencyAndMergeInScorer:
    def test_recently_updated_flows_through(self) -> None:
        pr = {**_ALICE_PR, "hours_since_update": 5.0}
        _, bd = score_pull_request(pr, {}, "holdenk")
        assert "recently_updated" in bd
        assert bd["recently_updated"] == 20.0

    def test_recently_updated_week(self) -> None:
        pr = {**_ALICE_PR, "hours_since_update": 100.0}
        _, bd = score_pull_request(pr, {}, "holdenk")
        assert bd.get("recently_updated") == 10.0

    def test_recently_updated_old(self) -> None:
        pr = {**_ALICE_PR, "hours_since_update": 500.0}
        _, bd = score_pull_request(pr, {}, "holdenk")
        assert "recently_updated" not in bd

    def test_merge_conflict_penalty(self) -> None:
        pr = {**_ALICE_PR, "mergeable": False}
        _, bd = score_pull_request(pr, {}, "holdenk")
        assert "merge_conflict" in bd
        assert bd["merge_conflict"] == -15.0

    def test_mergeable_true_no_penalty(self) -> None:
        pr = {**_ALICE_PR, "mergeable": True}
        _, bd = score_pull_request(pr, {}, "holdenk")
        assert "merge_conflict" not in bd

    def test_mergeable_none_no_penalty(self) -> None:
        pr = {**_ALICE_PR}
        _, bd = score_pull_request(pr, {}, "holdenk")
        assert "merge_conflict" not in bd

    def test_weight_override_recency(self) -> None:
        pr = {**_ALICE_PR, "hours_since_update": 5.0}
        _, bd = score_pull_request(pr, {"scoring_weights": {"recently_updated": 40}}, "holdenk")
        assert bd["recently_updated"] == 40.0

    def test_weight_override_merge_conflict(self) -> None:
        pr = {**_ALICE_PR, "mergeable": False}
        _, bd = score_pull_request(pr, {"scoring_weights": {"merge_conflict": -30}}, "holdenk")
        assert bd["merge_conflict"] == -30.0


class TestReEngagementSignals:
    def test_updated_since_operator_review_in_breakdown(self) -> None:
        pr = {**_ALICE_PR, "github_updated_at": "2026-03-30T12:00:00Z"}
        _, bd = score_pull_request(
            pr, {}, "holdenk", operator_review_posted_at="2026-03-29T12:00:00Z"
        )
        assert "updated_since_operator_review" in bd
        assert bd["updated_since_operator_review"] == 25.0

    def test_updated_since_not_fired_without_review(self) -> None:
        pr = {**_ALICE_PR, "github_updated_at": "2026-03-30T12:00:00Z"}
        _, bd = score_pull_request(pr, {}, "holdenk")
        assert "updated_since_operator_review" not in bd

    def test_pending_response_in_breakdown(self) -> None:
        _, bd = score_pull_request(
            _ALICE_PR,
            {},
            "holdenk",
            operator_review_posted_at="2026-03-29T12:00:00Z",
            author_replies_after_review=["2026-03-30T10:00:00Z"],
        )
        assert "pending_response" in bd
        assert bd["pending_response"] == 20.0

    def test_pending_response_not_fired_without_replies(self) -> None:
        _, bd = score_pull_request(
            _ALICE_PR,
            {},
            "holdenk",
            operator_review_posted_at="2026-03-29T12:00:00Z",
            author_replies_after_review=[],
        )
        assert "pending_response" not in bd

    def test_both_signals_stack(self) -> None:
        pr = {**_ALICE_PR, "github_updated_at": "2026-03-30T12:00:00Z"}
        _, bd = score_pull_request(
            pr,
            {},
            "holdenk",
            operator_review_posted_at="2026-03-29T12:00:00Z",
            author_replies_after_review=["2026-03-30T10:00:00Z"],
        )
        assert "updated_since_operator_review" in bd
        assert "pending_response" in bd
        assert bd["updated_since_operator_review"] == 25.0
        assert bd["pending_response"] == 20.0

    def test_pending_response_absent_when_none(self) -> None:
        """Signal skipped entirely when author_replies_after_review is None."""
        _, bd = score_pull_request(
            _ALICE_PR,
            {},
            "holdenk",
            operator_review_posted_at="2026-03-29T12:00:00Z",
        )
        assert "pending_response" not in bd

    def test_weight_override_updated_since(self) -> None:
        pr = {**_ALICE_PR, "github_updated_at": "2026-03-30T12:00:00Z"}
        _, bd = score_pull_request(
            pr,
            {"scoring_weights": {"updated_since_operator_review": 50}},
            "holdenk",
            operator_review_posted_at="2026-03-29T12:00:00Z",
        )
        assert bd["updated_since_operator_review"] == 50.0

    def test_weight_override_pending_response(self) -> None:
        _, bd = score_pull_request(
            _ALICE_PR,
            {"scoring_weights": {"pending_response": 40}},
            "holdenk",
            operator_review_posted_at="2026-03-29T12:00:00Z",
            author_replies_after_review=["2026-03-30T10:00:00Z"],
        )
        assert bd["pending_response"] == 40.0


@pytest.mark.django_db
class TestReEngagementFromModel:
    def test_auto_compute_from_review_draft(
        self, make_pr: Any, spark_project_config: ProjectConfig
    ) -> None:
        """score_pull_request_from_model auto-computes operator_review_posted_at."""
        from tests.factories import ReviewDraftFactory

        pr = make_pr(
            author="alice",
            changed_files=["README.md"],
            github_updated_at=datetime(2026, 3, 30, 12, 0, tzinfo=UTC),
        )
        ReviewDraftFactory(
            pull_request=pr,
            comment_body="LGTM",
            status="posted",
            posted_at=datetime(2026, 3, 28, 12, 0, tzinfo=UTC),
        )
        _, bd = score_pull_request_from_model(pr, spark_project_config, "holdenk")
        assert "updated_since_operator_review" in bd


class TestDraftFindingsFromModel:
    def test_auto_count_from_db(self, make_pr: Any, spark_project_config: ProjectConfig) -> None:
        """score_pull_request_from_model counts eligible line-level drafts from the DB."""
        from tests.factories import ReviewDraftFactory

        pr = make_pr(author="alice")
        ReviewDraftFactory(pull_request=pr, line_number=5, status="pending")
        ReviewDraftFactory(pull_request=pr, line_number=10, status="accepted")
        # Excluded: PR-level (no line_number), rejected, and auto-suppressed.
        ReviewDraftFactory(pull_request=pr, line_number=None)
        ReviewDraftFactory(pull_request=pr, line_number=20, status="rejected")
        ReviewDraftFactory(pull_request=pr, line_number=30, is_auto_suppressed=True)

        _, bd = score_pull_request_from_model(pr, spark_project_config, "holdenk")
        assert bd.get("draft_findings", 0) > 0

    def test_reuses_precomputed_findings_count(
        self, make_pr: Any, spark_project_config: ProjectConfig
    ) -> None:
        """If pr.findings_count is set, the scorer uses it instead of querying."""
        pr = make_pr(author="alice")
        pr.findings_count = 3  # Caller-supplied (e.g., dashboard or batch poller).

        _, bd = score_pull_request_from_model(pr, spark_project_config, "holdenk")
        assert "draft_findings" in bd

    def test_explicit_count_overrides_precomputed(
        self, make_pr: Any, spark_project_config: ProjectConfig
    ) -> None:
        """Explicit draft_findings_count kwarg wins over pr.findings_count attr."""
        pr = make_pr(author="alice")
        pr.findings_count = 5

        _, bd = score_pull_request_from_model(
            pr, spark_project_config, "holdenk", draft_findings_count=0
        )
        assert "draft_findings" not in bd


class TestCveFileHistoryInScorer:
    def test_cve_signal_in_breakdown(self) -> None:
        pr = {**_ALICE_PR, "changed_files": ["src/auth.py"]}
        _, bd = score_pull_request(pr, {}, "holdenk", cve_affected_files=["src/auth.py"])
        assert "cve_file_history" in bd
        assert bd["cve_file_history"] == 25.0

    def test_cve_signal_partial_overlap(self) -> None:
        pr = {**_ALICE_PR, "changed_files": ["src/auth.py", "src/views.py"]}
        _, bd = score_pull_request(pr, {}, "holdenk", cve_affected_files=["src/auth.py"])
        assert "cve_file_history" in bd
        assert bd["cve_file_history"] == round(25.0 * 0.5)

    def test_cve_signal_no_overlap(self) -> None:
        pr = {**_ALICE_PR, "changed_files": ["src/views.py"]}
        _, bd = score_pull_request(pr, {}, "holdenk", cve_affected_files=["src/auth.py"])
        assert "cve_file_history" not in bd

    def test_cve_signal_skipped_when_none(self) -> None:
        pr = {**_ALICE_PR, "changed_files": ["src/auth.py"]}
        _, bd = score_pull_request(pr, {}, "holdenk")
        assert "cve_file_history" not in bd

    def test_cve_weight_override(self) -> None:
        pr = {**_ALICE_PR, "changed_files": ["src/auth.py"]}
        _, bd = score_pull_request(
            pr,
            {"scoring_weights": {"cve_file_history": 50}},
            "holdenk",
            cve_affected_files=["src/auth.py"],
        )
        assert bd["cve_file_history"] == 50.0


class TestAuthorAwaitingMaintainerInTheScore:
    def test_it_lands_in_the_breakdown(self) -> None:
        events = [
            {"author": "alice", "body": "@holdenk ping", "created_at": "2026-03-30T10:00:00Z"}
        ]
        _, bd = score_pull_request(_ALICE_PR, {}, "holdenk", comment_events=events)
        assert bd["author_awaiting_maintainer"] == 20.0

    def test_it_is_skipped_when_comments_were_not_fetched(self) -> None:
        _, bd = score_pull_request(_ALICE_PR, {}, "holdenk")
        assert "author_awaiting_maintainer" not in bd

    def test_committers_come_from_the_project_config(self) -> None:
        events = [{"author": "alice", "body": "@srowen ?", "created_at": "2026-03-30T10:00:00Z"}]
        _, bd = score_pull_request(
            _ALICE_PR, {"committers": ["srowen"]}, "holdenk", comment_events=events
        )
        assert "author_awaiting_maintainer" in bd


_TRANSPILE_AREA: dict[str, object] = {
    "name": "UDF transpilation",
    "paths": ["python/pyspark/sql/transpile.py"],
    "keywords": ["transpil"],
    "title_keywords": [],
    "labels": [],
    "weight": None,
    "auto_review": False,
}


class TestAreaOfInterestInScorer:
    def _score(self, pr: dict[str, object], config: dict[str, object]) -> dict[str, float]:
        _, bd = score_pull_request({**_ALICE_PR, **pr}, config, "holdenk")
        return bd

    def test_a_changed_file_in_an_area_scores(self) -> None:
        bd = self._score(
            {"changed_files": ["python/pyspark/sql/transpile.py", "docs/a.md", "docs/b.md"]},
            {"areas_of_interest": [_TRANSPILE_AREA]},
        )
        # Not scaled by the share of files in the area, the way path_overlap is.
        assert bd["area_of_interest"] == 25

    def test_a_keyword_in_the_title_scores(self) -> None:
        bd = self._score({"title": "Transpile len()"}, {"areas_of_interest": [_TRANSPILE_AREA]})
        assert bd["area_of_interest"] == 25

    def test_a_label_scores(self) -> None:
        area = {"name": "K8s", "labels": ["KUBERNETES"]}
        bd = self._score({"labels": ["kubernetes"]}, {"areas_of_interest": [area]})
        assert bd["area_of_interest"] == 25

    def test_no_match_no_signal(self) -> None:
        bd = self._score(
            {"title": "Fix a typo", "changed_files": ["README.md"]},
            {"areas_of_interest": [_TRANSPILE_AREA]},
        )
        assert "area_of_interest" not in bd

    def test_no_areas_configured(self) -> None:
        assert "area_of_interest" not in self._score({"title": "Transpile len()"}, {})
        assert "area_of_interest" not in self._score(
            {"title": "Transpile len()"}, {"areas_of_interest": []}
        )

    def test_the_areas_own_weight(self) -> None:
        bd = self._score(
            {"title": "Transpile len()"},
            {"areas_of_interest": [{**_TRANSPILE_AREA, "weight": 40}]},
        )
        assert bd["area_of_interest"] == 40

    def test_scoring_weights_override_scales_it(self) -> None:
        bd = self._score(
            {"title": "Transpile len()"},
            {"areas_of_interest": [_TRANSPILE_AREA], "scoring_weights": {"area_of_interest": 50}},
        )
        assert bd["area_of_interest"] == 50

    def test_it_adds_to_the_normalized_score(self) -> None:
        without, _ = score_pull_request({**_ALICE_PR, "title": "Transpile len()"}, {}, "holdenk")
        with_area, _ = score_pull_request(
            {**_ALICE_PR, "title": "Transpile len()"},
            {"areas_of_interest": [_TRANSPILE_AREA]},
            "holdenk",
        )
        assert with_area == pytest.approx(without + 25 / MAX_SCORE)


@pytest.mark.django_db
class TestAreaOfInterestFromModel:
    def test_the_projects_areas_reach_the_scorer(self, make_pr: Any) -> None:
        config = ProjectConfig(
            owner="apache",
            repo="spark",
            review_areas_of_interest=[
                "a plain descriptor — only ever prompt text",
                {"name": "UDF transpilation", "paths": ["*[Tt]ranspil*"], "weight": 30},
            ],
        )
        pr = make_pr(changed_files=["python/pyspark/sql/transpile.py"])
        _, bd = score_pull_request_from_model(pr, config, "holdenk")
        assert bd["area_of_interest"] == 30

    def test_a_plain_descriptor_never_scores(self, make_pr: Any) -> None:
        config = ProjectConfig(
            owner="apache", repo="spark", review_areas_of_interest=["transpile — flag it"]
        )
        pr = make_pr(title="transpile everything", changed_files=["transpile.py"])
        _, bd = score_pull_request_from_model(pr, config, "holdenk")
        assert "area_of_interest" not in bd
