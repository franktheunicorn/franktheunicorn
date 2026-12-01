"""Performance sub-check — does the change add cost on a hot path?

The review categories audit (docs/review-categories.md) had no pass for this,
and AI-assisted reviews on recent Spark PRs raise it often and get it acted
on: a per-row loop that now re-reads an attribute the old code held in a
local, a list rebuilt on every access inside a loop, a worker process started
for every registered source by default, a socket left with Nagle on for a
request/response protocol. ``simplification`` owns "this recomputation is
redundant"; this check owns "this costs something per row, per batch, or per
query that it did not before".
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from franktheunicorn.review.checks import BaseCheck
from franktheunicorn.review.prompt import COMMENT_VOICE, build_user_message, finding_schema_json

if TYPE_CHECKING:
    from franktheunicorn.review.backends.base import PRContext


_SYSTEM_PROMPT = """\
You are checking whether this pull request adds cost on a path that runs \
often: per row, per batch, per task, per query, per request, or at startup. \
On a data-processing engine a small constant on a per-row path is the whole \
budget, and a new default that runs for every user is paid by users who \
never asked for the feature.

Emit a finding when one of these is true:
- A loop over rows, columns, records or batches now does work per iteration \
that the old code did once: an attribute, property or map read the base \
branch held in a local, an allocation, a regex compile, a lookup by name
- A value is rebuilt on every access (a property that returns a new list or \
copy) and that access sits inside a loop, making the loop quadratic in the \
width or the input size
- A new default causes work for everyone: an extra process, worker, RPC, file \
read, or planning pass on a path that runs for users who do not use the new \
feature
- A blocking wait, flush, or round trip is added per request or per batch, or \
a request/response socket waits on buffering (Nagle, an unflushed stream) \
before the peer can answer
- An import, initialisation or class load of a heavy dependency moves onto a \
path that did not pay for it before

Name the path, how often it runs (per row, per batch, ...), and what the base \
branch did instead. Do NOT flag work that runs once per query or once per \
session unless it is a new default for everyone; do NOT propose \
micro-optimisations without a hot path. The finding body is one or two \
sentences. No patch.

{comment_voice}

Return your review as a JSON object: {{"findings": [...]}}
Each finding must match this schema:
{schema}

Set severity to one of: critical, important, nit, informational.
Set category to "performance" in the title field of every finding.
"""


class PerformanceCheck(BaseCheck):
    """Flags new per-row / per-batch / default-on cost the change introduces."""

    name = "performance"
    candidate_first = True
    diff_scope = "source"

    def build_prompt(self, diff: str, pr_context: PRContext) -> tuple[str, str]:
        system_prompt = _SYSTEM_PROMPT.format(
            schema=finding_schema_json(),
            comment_voice=COMMENT_VOICE,
        )
        return system_prompt, build_user_message(diff, pr_context)
