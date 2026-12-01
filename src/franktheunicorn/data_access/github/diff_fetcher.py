"""Dual-path fetcher for PR diffs."""

from __future__ import annotations

from typing import Any

import httpx
from unidiff import PatchSet  # type: ignore[import-untyped]

from franktheunicorn.data_access.base import (
    GITHUB_API_BASE,
    GITHUB_WEB_BASE,
    DataFetcher,
    FetchMethod,
)
from franktheunicorn.data_access.github.types import PRDiff, PRFileChange


def _detect_status(pf: object) -> str:
    """Map unidiff's patched-file flags to our status string."""
    if getattr(pf, "is_added_file", False):
        return "added"
    if getattr(pf, "is_removed_file", False):
        return "removed"
    if getattr(pf, "is_rename", False):
        return "renamed"
    return "modified"


def parse_unified_diff(raw: str) -> tuple[PRFileChange, ...]:
    """Parse a unified diff string into per-file change records."""
    try:
        patch_set = PatchSet(raw)
    except Exception:
        return ()
    return tuple(
        PRFileChange(
            filename=pf.path,
            status=_detect_status(pf),
            additions=pf.added,
            deletions=pf.removed,
            patch=str(pf).strip(),
        )
        for pf in patch_set
    )


#: GitHub's answer when a PR's diff is over the size it will render
#: (Spark PRs 58302 and 59480: 31K and 176K added lines).
DIFF_TOO_LARGE = 406


def diff_from_files(files: list[dict[str, Any]]) -> str:
    """A unified diff assembled from ``GET /pulls/{n}/files`` entries.

    The files listing still carries each file's ``patch`` when the whole-PR
    diff is too large, so this is the diff GitHub would not render, less any
    file whose own patch it also left out (binary, or huge on its own).
    """
    parts: list[str] = []
    for f in files:
        patch = f.get("patch")
        name = f.get("filename")
        if not patch or not name:
            continue
        status = f.get("status", "modified")
        old = f.get("previous_filename") or name
        parts.append(f"diff --git a/{old} b/{name}")
        # Without the mode line unidiff reads an added/removed file's header
        # as a second, empty file.
        if status == "added":
            parts.append("new file mode 100644")
        elif status == "removed":
            parts.append("deleted file mode 100644")
        parts.append("--- /dev/null" if status == "added" else f"--- a/{old}")
        parts.append("+++ /dev/null" if status == "removed" else f"+++ b/{name}")
        parts.append(patch if patch.endswith("\n") else patch + "\n")
    return "\n".join(p.rstrip("\n") for p in parts) + ("\n" if parts else "")


class DiffFetcher(DataFetcher[PRDiff]):
    """Fetch PR diff via API or by scraping the .diff URL."""

    def fetch_via_api(  # type: ignore[override]
        self, owner: str, repo: str, pr_number: int
    ) -> PRDiff:
        url = f"{GITHUB_API_BASE}/repos/{owner}/{repo}/pulls/{pr_number}"
        try:
            response = self._api_get(url, headers={"Accept": "application/vnd.github.v3.diff"})
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != DIFF_TOO_LARGE:
                raise
            files: list[dict[str, Any]] = []
            for page in range(1, 31):  # GitHub lists at most 3000 files
                data = self._api_get_json(f"{url}/files", per_page=100, page=page).json()
                files.extend(data)
                if len(data) < 100:
                    break
            return _build_diff(pr_number, diff_from_files(files), FetchMethod.API)
        return _build_diff(pr_number, response.text, FetchMethod.API)

    def fetch_via_scrape(  # type: ignore[override]
        self, owner: str, repo: str, pr_number: int
    ) -> PRDiff:
        url = f"{GITHUB_WEB_BASE}/{owner}/{repo}/pull/{pr_number}.diff"
        response = self._scrape_get(url)
        return _build_diff(pr_number, response.text, FetchMethod.SCRAPE)


def _build_diff(pr_number: int, raw_diff: str, method: FetchMethod) -> PRDiff:
    return PRDiff(
        fetched_via=method,
        pr_number=pr_number,
        raw_diff=raw_diff,
        files=parse_unified_diff(raw_diff),
    )
