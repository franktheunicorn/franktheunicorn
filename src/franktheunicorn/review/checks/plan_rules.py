"""Plan-rules sub-check — does the change interact correctly with the passes
around it?

A query engine, compiler or framework applies rules in batches and reads
traits off nodes (foldable, deterministic, null-intolerant, lazy vs strict
fields). A change that is right in isolation can be dead because an earlier
batch already rewrote its input, or wrong because a later rule reads a trait
the change set by default. Reviewers on Spark PRs catch these by naming the
rule and the batch; nothing else here looked."""

from __future__ import annotations

from typing import TYPE_CHECKING

from franktheunicorn.review.checks import BaseCheck
from franktheunicorn.review.prompt import COMMENT_VOICE, build_user_message, finding_schema_json

if TYPE_CHECKING:
    from franktheunicorn.review.backends.base import PRContext


_SYSTEM_PROMPT = """\
You are checking whether this pull request's change interacts correctly with \
the rules, passes and phases around it: analyzer and optimizer rules and \
their batch order, planning strategies, code generation, constant folding, \
caching and canonicalization, and the traits those passes read off nodes and \
expressions.

Emit a finding when one of these is true:
- The change targets a shape that an earlier rule or batch has already \
rewritten away, so the new code never fires (or fires only when that rule is \
excluded)
- A later rule or pass reads a trait of a new or changed node (foldable, \
deterministic, nullable, null-intolerant, output ordering or partitioning, \
canonical form) that the change leaves at a default that does not match its \
behavior
- Work moves to a different phase than the PR assumes: an error raised at \
optimization time instead of execution, a value folded at planning time, a \
field evaluated on every node copy (a strict val) rather than once
- An interpreted and a generated / vectorized path, or a logical and a \
physical node, now disagree on the result or the trait
- A change to one rule breaks an invariant another rule relies on \
(idempotence, a fixed point, a plan shape a later rule pattern-matches)

Name the rule, pass or trait, where it runs relative to the change, and what \
it does to the changed node. Do NOT speculate about rules you cannot name. The finding body is one or two sentences. No patch.

{comment_voice}

Return your review as a JSON object: {{"findings": [...]}}
Each finding must match this schema:
{schema}

Set severity to one of: critical, important, nit, informational.
Set category to "plan-rules" in the title field of every finding.
"""


class PlanRulesCheck(BaseCheck):
    """Flags changes that misread how the framework's rules, passes and traits apply to them."""

    name = "plan-rules"
    candidate_first = True
    diff_scope = "source"

    def build_prompt(self, diff: str, pr_context: PRContext) -> tuple[str, str]:
        system_prompt = _SYSTEM_PROMPT.format(
            schema=finding_schema_json(),
            comment_voice=COMMENT_VOICE,
        )
        return system_prompt, build_user_message(diff, pr_context)
