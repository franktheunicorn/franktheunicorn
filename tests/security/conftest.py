"""Shared fixtures for the security tests."""

from __future__ import annotations

from pathlib import Path

import pytest
from pytest_httpx import HTTPXMock

FIXTURES_DIR = Path(__file__).parent / "fixtures"


@pytest.fixture
def public_cve_list_excerpt() -> bytes:
    """Part of the ASF's published-CVE list, as the service really served it.

    ``GET https://cveprocess.apache.org/publicjson`` on 2026-12-20: the first
    three records of the list and the four spark records in its first 100,000
    characters (the whole list was about 640,000). Values and key order are
    the service's, read twice with the same result through a fetch tool that
    does not hand over raw bytes; the layout, one record a line, is ours.
    """
    return (FIXTURES_DIR / "cveprocess_publicjson_excerpt.json").read_bytes()


@pytest.fixture
def asf_public_cve_list(httpx_mock: HTTPXMock, public_cve_list_excerpt: bytes) -> None:
    """Answer triage's read of the published-CVE list with that excerpt.

    A report that belongs to a project is compared with the CVEs its PMC has
    already published, and that list is read without a token, so no missing
    credential stops a test from fetching it. ``httpx_mock`` also fails the
    test if the list goes unread, or is read twice.
    """
    httpx_mock.add_response(
        method="GET",
        url="https://cveprocess.apache.org/publicjson",
        content=public_cve_list_excerpt,
        headers={"Content-Type": "application/json"},
    )
