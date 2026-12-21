"""The finding-precision report and the blind audit page."""

from __future__ import annotations

import pytest
from django.test import Client

from franktheunicorn.core.models import FindingAudit
from tests.factories import ReviewDraftFactory


@pytest.fixture
def client() -> Client:
    return Client()


@pytest.mark.django_db
class TestPrecisionPage:
    def test_empty_report_renders(self, client: Client) -> None:
        response = client.get("/precision/")
        assert response.status_code == 200
        assert b"Nothing filed in this window." in response.content

    def test_a_low_precision_source_is_flagged(self, client: Client) -> None:
        for _ in range(11):
            ReviewDraftFactory(status="rejected", sources=["check:observability"])
        ReviewDraftFactory(status="accepted", sources=["check:correctness"])
        html = client.get("/precision/").content.decode()
        row = html.split("check:observability", 1)[1].split("</tr>", 1)[0]
        assert "candidate to cut" in row
        good = html.split("check:correctness", 1)[1].split("</tr>", 1)[0]
        assert "candidate to cut" not in good
        assert "100%" in good

    def test_bad_filters_fall_back(self, client: Client) -> None:
        assert client.get("/precision/?project=nope&days=soon").status_code == 200
        assert client.get("/precision/?days=0").status_code == 200

    def test_stats_links_to_it(self, client: Client) -> None:
        assert b"/precision/" in client.get("/stats/").content


@pytest.mark.django_db
class TestAuditPage:
    def test_the_finding_is_shown_without_its_provenance(self, client: Client) -> None:
        ReviewDraftFactory(
            comment_body="This leaks the handle on the failure path.",
            sources=["check:failure-path"],
            backend_used="check:failure-path",
            severity="critical",
            status="rejected",
            confidence=0.91,
            finding_ref="B7",
            code_context="handle = open(path)",
        )
        html = client.get("/precision/audit/").content.decode()
        assert "This leaks the handle on the failure path." in html
        assert "handle = open(path)" in html
        for hidden in ("failure-path", "critical", "rejected", "0.9", "B7"):
            assert hidden not in html

    def test_a_verdict_is_recorded_and_moves_on(self, client: Client) -> None:
        draft = ReviewDraftFactory()
        response = client.post(
            "/precision/audit/",
            {"draft_id": draft.pk, "verdict": "not-real", "note": "guarded above", "days": "30"},
        )
        assert response.status_code == 302
        assert response["Location"] == "/precision/audit/?days=30"
        audit = FindingAudit.objects.get(draft=draft)
        assert (audit.verdict, audit.note) == ("not-real", "guarded above")
        assert b"Nothing left to audit" in client.get("/precision/audit/").content

    def test_a_bad_verdict_is_a_400(self, client: Client) -> None:
        draft = ReviewDraftFactory()
        assert (
            client.post("/precision/audit/", {"draft_id": draft.pk, "verdict": "x"}).status_code
            == 400
        )
        assert client.post("/precision/audit/", {"verdict": "real"}).status_code == 404
