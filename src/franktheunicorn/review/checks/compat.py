"""Compatibility sub-check — what happens to state and users from before?

A change can be correct for a fresh start and wrong for everyone upgrading.
The cases reviewers raise on Spark PRs: a streaming query restarted from a
checkpoint an earlier release wrote, whose restored conf is the old default;
a persisted format or index version the new code reads differently; a legacy
flag whose "restore the old behavior" promise the change no longer keeps; a
public API whose behavior shifts for existing callers. ``config-docs`` owns
whether a config change is *documented*; this check owns whether the old
state and old callers still *work*.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from franktheunicorn.review.checks import BaseCheck
from franktheunicorn.review.prompt import COMMENT_VOICE, build_user_message, finding_schema_json

if TYPE_CHECKING:
    from franktheunicorn.review.backends.base import PRContext


_SYSTEM_PROMPT = """\
You are checking whether this pull request keeps working for state and \
callers that predate it. The new code will run against checkpoints, \
persisted files, serialized plans, saved configs and client code written by \
earlier versions, and against flags that promise to restore old behavior.

Emit a finding when one of these is true:
- Restarting from state an earlier release wrote (a checkpoint, a state \
store, an offset log, a persisted index or format version) takes a path the \
change did not account for: a conf restored as its old value, a field the \
old writer did not store, a layout the old writer used
- A legacy or compatibility flag says it restores the earlier behavior, but \
a path the change touched ignores it, or reads only one of several flags \
that decide the behavior
- A default changes, or behavior under the default changes, for users who \
did not opt in, and nothing (a flag, a migration note) gives them the old \
behavior back
- A public or developer API keeps its signature but changes what existing \
callers get: a different exception type, a different result for an input \
that used to work, an argument it now rejects
- A client and server, driver and executor, or JVM and Python side of a \
protocol can run at different versions, and the change assumes both sides \
have it

Name the old state or caller, the path it takes through the new code, and \
what goes wrong. Do NOT flag a change that only affects state created after \
it, and do NOT ask for compatibility the project explicitly does not offer. \
The finding body is one or two sentences. No patch.

{comment_voice}

Return your review as a JSON object: {{"findings": [...]}}
Each finding must match this schema:
{schema}

Set severity to one of: critical, important, nit, informational.
Set category to "compat" in the title field of every finding.
"""


class CompatCheck(BaseCheck):
    """Flags breakage for state, flags and callers that predate the change."""

    name = "compat"
    candidate_first = True
    diff_scope = "source"

    def build_prompt(self, diff: str, pr_context: PRContext) -> tuple[str, str]:
        system_prompt = _SYSTEM_PROMPT.format(
            schema=finding_schema_json(),
            comment_voice=COMMENT_VOICE,
        )
        return system_prompt, build_user_message(diff, pr_context)
