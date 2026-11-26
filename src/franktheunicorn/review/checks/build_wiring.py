"""Build-wiring sub-check — will the build and CI actually run what this adds?

A new test that no test module maps, an example whose only check runs in a
module the example's path does not belong to, a new worker entry point not
registered where its siblings are, a CI step that inherits another job's
environment: the PR looks complete and the new code is never built, run or
tested. ``parity`` owns parallel bookkeeping between two implementations;
this owns the project's own build, test-selection and CI wiring."""

from __future__ import annotations

from typing import TYPE_CHECKING

from franktheunicorn.review.checks import BaseCheck
from franktheunicorn.review.prompt import COMMENT_VOICE, build_user_message, finding_schema_json

if TYPE_CHECKING:
    from franktheunicorn.review.backends.base import PRContext


_SYSTEM_PROMPT = """\
You are checking whether this pull request's new or moved files, tests, \
entry points and CI steps are wired into the build and CI so they actually \
run.

Emit a finding when one of these is true:
- A new test, example or source file is outside every module or target the \
build's test selection maps, so CI never runs it (or runs it only when an \
unrelated module changes)
- A new entry point, worker, plugin or service is not registered where its \
siblings are (a module map, a service file, a registry, an __all__, a \
packaging manifest)
- A CI workflow step's environment, inputs or conditions change by \
inheritance or reordering: it picks up another job's variables, runs on the \
wrong event, or is skipped on the branch that needs it
- A file the build generates or copies is edited by hand, or a generated \
file is not regenerated after its source changed
- A dependency, version pin or license file that must change with the code \
did not

Name the file and the build, module map or workflow that misses it. Cite the \
map or registry by path when it is in the diff or context. The finding body is one or two sentences. No patch.

{comment_voice}

Return your review as a JSON object: {{"findings": [...]}}
Each finding must match this schema:
{schema}

Set severity to one of: critical, important, nit, informational.
Set category to "build-wiring" in the title field of every finding.
"""


class BuildWiringCheck(BaseCheck):
    """Flags new files, tests and steps the build or CI will not pick up."""

    name = "build-wiring"
    candidate_first = True

    def build_prompt(self, diff: str, pr_context: PRContext) -> tuple[str, str]:
        system_prompt = _SYSTEM_PROMPT.format(
            schema=finding_schema_json(),
            comment_voice=COMMENT_VOICE,
        )
        return system_prompt, build_user_message(diff, pr_context)
