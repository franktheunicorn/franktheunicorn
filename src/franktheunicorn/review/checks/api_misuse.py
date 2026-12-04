"""API-misuse sub-check.

Identifies third-party function calls in the diff, fetches their
upstream docs (PyPI + readthedocs, or Maven Central + javadoc.io),
and asks the LLM to flag misuse: complexity-on-large-input, deprecated
APIs, ignored return values, wrong threading/async semantics, and
other footguns documented upstream but invisible at the call site.

Disabled by default; opt in via:

    api_misuse:
      enabled: true
    llm_checks: ["api-misuse"]

The check is a thin wrapper: heavy lifting lives in
``call_extraction`` (diff → :class:`CallSite`) and
``data_access.package_registry`` (call site → :class:`PackageDocs`).
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from franktheunicorn.data_access.package_registry import resolve_call_docs
from franktheunicorn.data_access.package_registry._helpers import format_docs_block
from franktheunicorn.review.call_extraction import extract_calls
from franktheunicorn.review.checks import BaseCheck
from franktheunicorn.review.prompt import COMMENT_VOICE, build_user_message, finding_schema_json

if TYPE_CHECKING:
    from pathlib import Path

    from franktheunicorn.config.models import APIMisuseConfig
    from franktheunicorn.data_access.package_registry import PackageDocs
    from franktheunicorn.review.backends.base import PRContext

logger = logging.getLogger(__name__)


_SYSTEM_PROMPT = """\
You are an API-misuse reviewer. You receive (1) a unified diff and (2) \
upstream documentation snippets for the third-party functions touched by \
that diff. Your ONLY job is to flag cases where the diff calls these \
functions in a way that contradicts what the upstream docs say.

Focus on:
- Complexity-on-large-input (docs say O(N^2) or worse, caller is in a \
loop or operates on a list/queryset/dataframe whose size is unbounded)
- Calls to functions documented as deprecated, removed, or scheduled for \
removal in a future version
- Ignored return values that the docs flag as significant
- Wrong threading / async / blocking semantics (e.g. calling a sync \
function inside an async coroutine without an executor)
- Argument values that contradict documented constraints (allowed values, \
required types, deprecated kwargs)
- Missing required cleanup (close/release/__exit__) the docs prescribe

Do NOT comment on style, naming, test coverage, security, architecture, \
or anything unrelated to documented misuse. If the calls all look correct \
per the supplied docs, return an empty findings array.

If the supplied docs are sparse or empty for a call, do NOT speculate — \
say nothing about that call.

Return your review as a JSON object: {{"findings": [...]}}
Each finding must match this schema:
{schema}

Set severity to one of: critical, important, nit, informational.
- "critical" for calls to deprecated/removed APIs whose replacement \
behaviour is not equivalent.
- "important" for documented complexity issues likely to bite at scale, \
or wrong concurrency semantics.
- "nit" only for a real misuse that is minor, such as an ignored return the
  docs say matters, on a cold path. Do not flag preferred kwarg names,
  naming, or other doc style hints.

Prefix every finding's title with "api-misuse:". Cite the doc URL in the \
body when one is supplied. The body is a short maintainer comment, not a \
doc summary.

{comment_voice}

If you have no findings, return: {{"findings": []}}
"""


_DOCS_BLOCK_HEADER = "\n[Upstream docs for third-party calls in this PR]\n"


class APIMisuseCheck(BaseCheck):
    """Detects misuse of third-party APIs by consulting upstream docs.

    ``package_roots`` is the list of first-party Python / Java package
    prefixes (sourced from ``ProjectConfig.context.package_roots``).
    Calls under any of these prefixes are skipped — they are not external
    APIs and don't have upstream docs to consult.
    """

    name = "api-misuse"

    def __init__(
        self,
        config: APIMisuseConfig | None = None,
        *,
        package_roots: list[str] | None = None,
        repo_path: Path | str | None = None,
    ) -> None:
        from franktheunicorn.config.models import APIMisuseConfig as _Cfg

        self._config = config if config is not None else _Cfg()
        self._package_roots = list(package_roots or [])
        self._repo_path = repo_path

    def _resolve_docs(self, diff: str) -> list[PackageDocs]:
        if not self._config.enabled:
            return []
        sites = extract_calls(diff, project_packages=self._package_roots)
        if not sites:
            return []
        return resolve_call_docs(sites, self._config, diff=diff, repo_path=self._repo_path)

    def skip_reason(self, pr_context: PRContext, diff: str) -> str:
        """Skip when there are no upstream docs to compare the calls against.

        The prompt says to stay silent without docs, so that call can only
        answer "nothing". Measured 2026-12-02: all 854 Spark runs in a day did,
        at ~17K prompt tokens each, out of the gateway's per-minute budget.
        """
        reason = super().skip_reason(pr_context, diff)
        if reason:
            return reason
        if not self._config.enabled:
            return "api_misuse.enabled is false, so no upstream docs are looked up"
        if not self._resolve_docs(diff):
            return (
                "no upstream docs for third-party calls in this diff "
                "(see api_misuse.registries; Scala calls are not extracted)"
            )
        return ""

    def build_prompt(self, diff: str, pr_context: PRContext) -> tuple[str, str]:
        docs = self._resolve_docs(diff)

        system_prompt = _SYSTEM_PROMPT.format(
            schema=finding_schema_json(),
            comment_voice=COMMENT_VOICE,
        )
        user_message = build_user_message(diff, pr_context)
        if docs:
            user_message = user_message + _DOCS_BLOCK_HEADER + format_docs_block(docs)
        return system_prompt, user_message
