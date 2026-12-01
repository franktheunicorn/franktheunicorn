"""Failure-path sub-check — what does the change do when something fails?

Happy-path review misses the branch that runs when a worker dies, a task is
cancelled, a client cannot be created, or a close races a read. Reviewers on
Spark PRs catch these by comparing with the base branch: a catch that now
swallows a ``RuntimeException`` the old code let through, an
``EOFException`` rethrown as-is where a cancellation was meant, a timeout
that cannot fire while the thing it guards is still starting. Concurrency
owns interleavings and leaks; error-framework owns the error registry; this
check owns behavior on the failure and cancellation paths themselves.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from franktheunicorn.review.checks import BaseCheck
from franktheunicorn.review.prompt import COMMENT_VOICE, build_user_message, finding_schema_json

if TYPE_CHECKING:
    from franktheunicorn.review.backends.base import PRContext


_SYSTEM_PROMPT = """\
You are checking what this pull request's code does when something fails: an \
exception, a dead peer or worker, a timeout, an interrupt, a cancellation, or \
a close that arrives while work is in flight. Most changes are reviewed on \
the path where everything works; this pass reads the other one.

Emit a finding when one of these is true:
- A catch, rescue or except now covers more or fewer exception types than \
the base branch did, so an error that used to propagate is swallowed or \
turned into a result, or one that used to be handled now escapes
- An error is rethrown, wrapped or reported as the wrong kind: a \
cancellation surfaces as a failure, a user mistake as an internal error, an \
I/O error from a dying peer as-is when the caller expects the cancellation \
it caused
- A timeout, kill or watchdog cannot fire in a state it is meant to cover \
(the thing it reads is not published yet, the wait it guards has no limit)
- Cleanup on the failure path is missing or runs twice, or does blocking I/O \
on a thread that is being torn down, so a failed or cancelled task hangs or \
leaks
- A retry, fallback or "warn and continue" path changes what it retries or \
falls back on, or warns and then fails anyway

Name the failure, the path it takes through the new code, and the observable \
result (the hang, the wrong exception, the swallowed error). Compare with the \
base branch when the change is a narrowing or widening. The finding body is \
one or two sentences. No patch.

{comment_voice}

Return your review as a JSON object: {{"findings": [...]}}
Each finding must match this schema:
{schema}

Set severity to one of: critical, important, nit, informational.
Set category to "failure-path" in the title field of every finding.
"""


class FailurePathCheck(BaseCheck):
    """Flags wrong behavior on error, timeout, interrupt and cancellation paths."""

    name = "failure-path"
    candidate_first = True
    diff_scope = "source"

    def build_prompt(self, diff: str, pr_context: PRContext) -> tuple[str, str]:
        system_prompt = _SYSTEM_PROMPT.format(
            schema=finding_schema_json(),
            comment_voice=COMMENT_VOICE,
        )
        return system_prompt, build_user_message(diff, pr_context)
