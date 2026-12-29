"""Dashboard: the areas of interest a PR touches — row badges, the tab, the PR page."""

from __future__ import annotations

import pytest
from django.test import Client
from django.urls import reverse

from franktheunicorn.core.models import PullRequest
from franktheunicorn.dashboard.views import AREAS_OF_INTEREST_QUEUE, QUEUE_TABS
from tests.factories import ProjectFactory, PullRequestFactory

TRANSPILE = {
    "name": "UDF transpilation",
    "why": 'changes python/pyspark/sql/transpile.py; title mentions "transpil"',
    "files": ["python/pyspark/sql/transpile.py"],
    "auto_review": True,
}
K8S = {
    "name": "Kubernetes and YARN",
    "why": "changes resource-managers/kubernetes/core/pom.xml",
    "files": ["resource-managers/kubernetes/core/pom.xml"],
    "auto_review": False,
}


@pytest.mark.django_db
class TestAreasOfInterestQ:
    def test_matches_only_rows_with_a_stored_area(self) -> None:
        project = ProjectFactory(owner="apache", repo="spark")
        touched = PullRequestFactory(project=project, areas_of_interest=[TRANSPILE])
        PullRequestFactory(project=project, areas_of_interest=[])
        PullRequestFactory(project=project)

        rows = PullRequest.objects.filter(PullRequest.areas_of_interest_q())

        assert list(rows) == [touched]

    def test_a_title_that_says_name_is_not_a_match(self) -> None:
        # The filter is a text match on the JSON column, not on the row.
        PullRequestFactory(title='rename "name" to "label"', body='"name"', areas_of_interest=[])

        assert not PullRequest.objects.filter(PullRequest.areas_of_interest_q()).exists()


@pytest.mark.django_db
class TestAreasOfInterestTab:
    def test_tab_is_listed_with_the_review_tabs(self, client: Client) -> None:
        tab = next(t for t in QUEUE_TABS if t["key"] == AREAS_OF_INTEREST_QUEUE)
        assert tab["group"] == "review"

        html = client.get(f"/?queue={AREAS_OF_INTEREST_QUEUE}").content.decode()

        assert "Areas of Interest" in html
        assert f'?queue={AREAS_OF_INTEREST_QUEUE}"' in html

    def test_lists_open_prs_touching_an_area_by_score(self, client: Client) -> None:
        project = ProjectFactory(owner="apache", repo="spark")
        PullRequestFactory(
            project=project,
            number=1,
            queue="review",
            interest_score=0.3,
            areas_of_interest=[K8S],
        )
        PullRequestFactory(
            project=project,
            number=2,
            queue="new-contributor",
            interest_score=0.8,
            areas_of_interest=[TRANSPILE, K8S],
        )
        PullRequestFactory(project=project, number=3, queue="review", interest_score=0.9)
        PullRequestFactory(project=project, number=4, state="closed", areas_of_interest=[TRANSPILE])

        response = client.get(f"/?queue={AREAS_OF_INTEREST_QUEUE}")

        assert [pr.number for pr in response.context["pull_requests"]] == [2, 1]
        assert response.context["queue_counts"][AREAS_OF_INTEREST_QUEUE] == 2
        html = response.content.decode()
        assert "review_areas_of_interest" in html, "the intro says where the areas come from"

    def test_a_touching_pr_stays_in_its_routed_queue(self, client: Client) -> None:
        project = ProjectFactory(owner="apache", repo="spark")
        PullRequestFactory(project=project, number=5, queue="review", areas_of_interest=[TRANSPILE])

        response = client.get("/?queue=review")

        assert [pr.number for pr in response.context["pull_requests"]] == [5]

    def test_empty_tab_says_how_areas_get_matched(self, client: Client) -> None:
        project = ProjectFactory(owner="apache", repo="spark")
        PullRequestFactory(project=project, number=6)

        response = client.get(f"/?queue={AREAS_OF_INTEREST_QUEUE}")

        assert list(response.context["pull_requests"]) == []
        html = response.content.decode()
        assert "No open PR touches an area of interest" in html
        assert "relabel_prs" in html


@pytest.mark.django_db
class TestAreaBadges:
    def test_row_carries_a_badge_per_area_with_the_evidence(self, client: Client) -> None:
        project = ProjectFactory(owner="apache", repo="spark")
        PullRequestFactory(
            project=project, number=7, queue="review", areas_of_interest=[TRANSPILE, K8S]
        )
        PullRequestFactory(project=project, number=8, queue="review")

        html = client.get("/?queue=review").content.decode()

        assert html.count('class="badge-area"') == 2
        assert ">UDF transpilation</span>" in html
        assert ">Kubernetes and YARN</span>" in html
        # The evidence is the tooltip: what to narrow when a pattern over-fires.
        assert "Area of interest: changes python/pyspark/sql/transpile.py" in html

    def test_evidence_is_escaped(self, client: Client) -> None:
        # File names and titles are the contributor's text.
        project = ProjectFactory(owner="apache", repo="spark")
        hostile = {"name": "A", "why": 'changes "><script>alert(1)</script>.py', "files": []}
        pr = PullRequestFactory(
            project=project, number=9, queue="review", areas_of_interest=[hostile]
        )

        for url in ("/?queue=review", reverse("dashboard:pr_detail", args=[pr.pk])):
            html = client.get(url).content.decode()
            assert "<script>alert(1)</script>" not in html
            assert "&lt;script&gt;" in html


@pytest.mark.django_db
class TestPrDetailAreas:
    def test_lists_each_area_with_what_matched(self, client: Client) -> None:
        project = ProjectFactory(owner="apache", repo="spark")
        pr = PullRequestFactory(project=project, number=10, areas_of_interest=[TRANSPILE, K8S])

        html = client.get(reverse("dashboard:pr_detail", args=[pr.pk])).content.decode()

        assert "Areas of interest:" in html
        assert "UDF transpilation" in html
        assert "title mentions &quot;transpil&quot;" in html
        assert "changes resource-managers/kubernetes/core/pom.xml" in html
        # Only the area that asks for it says so.
        assert html.count(">auto-review</span>") == 1

    def test_singular_heading_for_one_area(self, client: Client) -> None:
        pr = PullRequestFactory(areas_of_interest=[K8S])

        html = client.get(reverse("dashboard:pr_detail", args=[pr.pk])).content.decode()

        assert "Area of interest:" in html

    def test_no_panel_without_a_match(self, client: Client) -> None:
        pr = PullRequestFactory()

        html = client.get(reverse("dashboard:pr_detail", args=[pr.pk])).content.decode()

        assert "is-areas" not in html

    def test_triage_names_the_areas_the_model_saw(self, client: Client) -> None:
        pr = PullRequestFactory(
            head_sha="abc",
            mergeability_verdict="needs-work",
            mergeability_sha="abc",
            mergeability_detail={
                "summary": "no tests",
                "touches_area": True,
                "areas": ["ML vectors", "AI functions"],
                "source": "openai/qwen",
            },
        )

        html = client.get(reverse("dashboard:pr_detail", args=[pr.pk])).content.decode()

        assert "touches an area of interest: ML vectors, AI functions" in html

    def test_triage_without_named_areas_reads_as_before(self, client: Client) -> None:
        pr = PullRequestFactory(
            head_sha="abc",
            mergeability_verdict="needs-work",
            mergeability_sha="abc",
            mergeability_detail={"summary": "s", "touches_area": True, "source": "x"},
        )

        html = client.get(reverse("dashboard:pr_detail", args=[pr.pk])).content.decode()

        assert "touches an area of interest" in html
        assert "touches an area of interest:" not in html
