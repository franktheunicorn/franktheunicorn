"""Platform sub-check — does the change hold on every platform it ships to?

The code runs on Linux, macOS and Windows, on several JDK and Python
versions, inside daemons that fork and reuse workers. Reviewers on Spark PRs
catch the assumptions: a Windows worker started differently, `select.select`
refusing a descriptor of 1024 or more once a reused worker has opened enough
files, a socket timeout inherited from connect and never cleared. ``test-
pinning`` covers tests that only pass under one CI configuration; this covers
production code that only works under one environment."""

from __future__ import annotations

from typing import TYPE_CHECKING

from franktheunicorn.review.checks import BaseCheck
from franktheunicorn.review.prompt import COMMENT_VOICE, build_user_message, finding_schema_json

if TYPE_CHECKING:
    from franktheunicorn.review.backends.base import PRContext


_SYSTEM_PROMPT = """\
You are checking whether this pull request's code assumes one platform or \
process environment when it ships to several: operating systems, JDK / \
Python / interpreter versions, forked or reused worker processes, and the \
environment a process inherits (file descriptors, sockets, signals, locale, \
environment variables).

Emit a finding when one of these is true:
- A code path behaves differently, or does not exist, on another OS the \
project supports (Windows process and socket handling, path separators, \
signals, file locking)
- An API has a platform limit the change can reach (a select() descriptor \
limit, a path length, a max open files, a pipe buffer size) — especially in \
a long-lived or reused process
- State inherited from a parent or earlier use (a socket timeout, an \
environment variable, a working directory, an open descriptor, a umask) \
changes what the new code does
- The change uses an API, flag or behavior of one runtime version (JDK, \
Python, a library) that the project's supported range does not all have
- Locale, encoding, or default charset decides the result

Name the platform or environment, the path that differs, and what happens \
there. Do NOT flag platforms the project does not support. The finding body is one or two sentences. No patch.

{comment_voice}

Return your review as a JSON object: {{"findings": [...]}}
Each finding must match this schema:
{schema}

Set severity to one of: critical, important, nit, informational.
Set category to "platform" in the title field of every finding.
"""


class PlatformCheck(BaseCheck):
    """Flags code that assumes one OS, runtime version or process environment."""

    name = "platform"
    candidate_first = True
    diff_scope = "source"

    def build_prompt(self, diff: str, pr_context: PRContext) -> tuple[str, str]:
        system_prompt = _SYSTEM_PROMPT.format(
            schema=finding_schema_json(),
            comment_voice=COMMENT_VOICE,
        )
        return system_prompt, build_user_message(diff, pr_context)
