"""Type-semantics sub-check — does a value keep its meaning across types?

Edge-case owns null / NaN / overflow at a boundary. This owns the type itself:
an implicit widening that changes the result (tinyint + 1 widened to int where
the native side wraps), a precision or scale the representation does not
hold (a compact Decimal kept at a scale above 18), a TIMESTAMP that becomes
local time and collides at a DST fold, Arrow inferring a column type from the
values (and getting `null` from an empty list), an unsigned value cast into a
signed type. Reviewers on Spark PRs raise these constantly and they are a
distinct reading from "what if it is null"."""

from __future__ import annotations

from typing import TYPE_CHECKING

from franktheunicorn.review.checks import BaseCheck
from franktheunicorn.review.prompt import COMMENT_VOICE, build_user_message, finding_schema_json

if TYPE_CHECKING:
    from franktheunicorn.review.backends.base import PRContext


_SYSTEM_PROMPT = """\
You are checking whether values in this pull request keep their meaning as \
they move between types, representations and systems: SQL types, JVM types, \
Python and NumPy/pandas types, Arrow types, and serialized forms. A value \
that changes type silently changes the answer.

Emit a finding when one of these is true:
- An implicit or explicit conversion widens, narrows, rounds or truncates a \
value so the result differs from what the user or the other side of the \
boundary expects (integral widening, float to decimal, decimal \
precision/scale, signed vs unsigned)
- A representation choice (compact vs wide, inline vs boxed, a cached form) \
holds for the values tested but not for every value the type allows, so a \
later operation reads it wrongly
- A timestamp, date or interval is converted between time zones, local and \
UTC, or with and without zone, so two instants collapse to one or one \
instant shifts (DST folds, session vs JVM vs OS time zone)
- A type is inferred from values instead of declared, so an empty input, an \
all-null input, or a first value of another kind gives the wrong type
- A type flag or metadata the engine relies on (nullability, a \
null-intolerant or deterministic marker, a declared return type, an element \
type) does not match what the code actually does
- The same value is typed one way on one side of a boundary (JVM / Python / \
Arrow / a connector) and another way on the other

Name the value, the types it passes through, and the input where the meaning \
changes. Do NOT restate null / NaN / overflow at a boundary unless the type \
conversion is what causes it. The finding body is one or two sentences. No patch.

{comment_voice}

Return your review as a JSON object: {{"findings": [...]}}
Each finding must match this schema:
{schema}

Set severity to one of: critical, important, nit, informational.
Set category to "type-semantics" in the title field of every finding.
"""


class TypeSemanticsCheck(BaseCheck):
    """Flags values whose type, precision, time zone or representation changes meaning."""

    name = "type-semantics"
    candidate_first = True
    diff_scope = "source"

    def build_prompt(self, diff: str, pr_context: PRContext) -> tuple[str, str]:
        system_prompt = _SYSTEM_PROMPT.format(
            schema=finding_schema_json(),
            comment_voice=COMMENT_VOICE,
        )
        return system_prompt, build_user_message(diff, pr_context)
