"""Observability sub-check — will an operator see what the change says they will?

A log line at a level that is off by default, a metric that sums the bytes of
a worker that was replaced, an event listener whose thread is created on the
first query that happens to need it: the feature works, and the person
debugging it at 2am sees nothing or the wrong number. Reviewers on Spark PRs
raise these; nothing here looked at logs, metrics and UI as a subject."""

from __future__ import annotations

from typing import TYPE_CHECKING

from franktheunicorn.review.checks import BaseCheck
from franktheunicorn.review.prompt import COMMENT_VOICE, build_user_message, finding_schema_json

if TYPE_CHECKING:
    from franktheunicorn.review.backends.base import PRContext


_SYSTEM_PROMPT = """\
You are checking whether the logs, metrics, events and UI the pull request \
adds or changes report what they claim to whoever reads them: an operator, a \
user debugging a failure, or a dashboard.

Emit a finding when one of these is true:
- A log record the PR relies on is written at a level, or to a logger, that \
is off by default, so the event the PR describes is invisible
- A metric counts the wrong thing: it includes work that was discarded or \
replaced, double-counts on retry, misses a path, or resets where the \
description says it accumulates
- An event, listener or reporter is created, registered or torn down on the \
wrong thread or at the wrong time (on a user's query thread, never \
unregistered, before the thing it reports exists)
- A failure path logs nothing, or logs at a level that hides it, so a user \
sees the symptom with no cause
- A UI field, status or progress value now shows something different from \
what its label says

Name the log, metric or event and what a reader will actually see. Do NOT \
ask for more logging in general, and do NOT comment on log wording. The finding body is one or two sentences. No patch.

{comment_voice}

Return your review as a JSON object: {{"findings": [...]}}
Each finding must match this schema:
{schema}

Set severity to one of: critical, important, nit, informational.
Set category to "observability" in the title field of every finding.
"""


class ObservabilityCheck(BaseCheck):
    """Flags logs, metrics and events that do not report what the change claims."""

    name = "observability"
    candidate_first = True
    diff_scope = "source"

    def build_prompt(self, diff: str, pr_context: PRContext) -> tuple[str, str]:
        system_prompt = _SYSTEM_PROMPT.format(
            schema=finding_schema_json(),
            comment_voice=COMMENT_VOICE,
        )
        return system_prompt, build_user_message(diff, pr_context)
