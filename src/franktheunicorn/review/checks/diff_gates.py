"""Deterministic "can this check's subject be in this diff?" gates.

The gateway's per-minute token budget, not latency, is what bounds how many
PRs a day frank can review (see LLMBackendConfig.max_tokens_per_minute), and
every check call spends a whole PR's worth of tokens. A narrow check — one
about config docs, error conditions, logging, the build — asked about a diff
that touches none of that can only answer "nothing" or invent something. So,
as with ``relevance.check_applies`` for file types, a cheap regex decides
whether to ask at all.

The gates are written to over-include: each skips only when nothing in the
changed lines or paths could be the check's subject. A pattern that misses a
real case costs that check's findings on that PR; one that over-matches only
costs tokens. When in doubt, widen the pattern.
"""

from __future__ import annotations

import re

#: Changed lines only (added or removed), not context or headers.
_CHANGED_LINE_RE = re.compile(r"(?m)^[+-](?![+-]{2} )(.*)$")
_PATH_RE = re.compile(r"(?m)^diff --git a/\S+ b/(\S+)$")


def changed_text(diff: str) -> str:
    """Every added or removed line of *diff*, joined."""
    return "\n".join(_CHANGED_LINE_RE.findall(diff))


def changed_paths(diff: str) -> list[str]:
    return _PATH_RE.findall(diff)


#: (lines pattern, paths pattern, what the check needs) per check name.
GATES: dict[str, tuple[re.Pattern[str] | None, re.Pattern[str] | None, str]] = {
    "config-docs": (
        re.compile(
            r"buildConf\(|buildStaticConf\(|ConfigBuilder\(|createWithDefault|createOptional"
            r"|\.version\(\"|\"spark\.[a-z]|'spark\.[a-z]|\bconf\.(get|set)\b|\.internal\(\)",
        ),
        re.compile(r"(?i)(conf|config|configuration|settings)[^/]*$|migration[^/]*\.md$|/docs/"),
        "a config definition, a config key, or config / migration docs",
    ),
    "error-framework": (
        re.compile(
            r"\bthrow\b|\braise\b|Exception\(|Error\(|errorClass|error_class|"
            r"\bcondition\s*=|QueryExecutionErrors|QueryCompilationErrors|SparkException"
            r"|PySpark\w*Error|intercept\[|assertRaises|checkError",
        ),
        re.compile(r"error[-_](conditions|classes)|errors?\.(scala|py|java)$"),
        "a raised or thrown error, an error condition, or an error assertion",
    ),
    "plan-rules": (
        re.compile(
            r"Rule\[|\btransform(Up|Down|WithPruning|Expressions|AllExpressions)?\b|foldable"
            r"|deterministic|nullable|nullIntolerant|NullIntolerant|doGenCode|lazy val"
            r"|Strategy|SparkPlan|LogicalPlan|Expression\b|canonicalized|semanticEquals"
            r"|outputPartitioning|outputOrdering|Batch\(",
        ),
        re.compile(r"catalyst/|/optimizer/|/analysis/|/planning/|/execution/|/planner/"),
        "planner, rule or expression code",
    ),
    "platform": (
        re.compile(
            r"\bos\.|subprocess|socket|select\.|\bsignal\b|fcntl|platform\.|sys\.platform"
            r"|System\.(getProperty|getenv|lineSeparator)|ProcessBuilder|Runtime\.getRuntime"
            r"|getenv|environ|\bfork\b|\bpipe\b|fileno|Windows|win32|locale|[Cc]harset"
            r"|encoding=|File(Input|Output)?Stream|\bFiles\.|Paths?\.get|java\.io\.File|"
            r"Thread\.|Executors\.|\bdaemon\b|ulimit|setsockopt|TCP_NODELAY",
        ),
        re.compile(r"\.(sh|cmd|bat|ps1)$|/bin/|/sbin/|Dockerfile|/worker/|daemon"),
        "OS, process, socket, file, thread or environment code",
    ),
    "observability": (
        re.compile(
            r"log(Info|Warning|Error|Debug|Trace)\b|\blogger\.|\blogging\.|\blog\.(info|warn"
            r"|error|debug)|[Mm]etric|Accumulator|[Ll]istener|postToAll|\bEvent\b|Event\("
            r"|[Pp]rogress|Status\b|\bUI\b|/ui/|SparkUI|counter|gauge|histogram",
        ),
        re.compile(r"/ui/|metrics|status|listener|log4j|logging"),
        "logging, metrics, listeners, events or UI",
    ),
    "build-wiring": (
        re.compile(r"(?m)^new file mode|^deleted file mode|^rename (from|to) "),
        re.compile(
            r"pom\.xml$|build\.sbt$|\.sbt$|/project/|\.github/workflows/|modules\.py$|setup\.py$"
            r"|pyproject\.toml$|MANIFEST|META-INF/services|__init__\.py$|requirements[^/]*\.txt$"
            r"|Dockerfile|\.gradle$|Makefile$|/dev/",
        ),
        "an added, removed or renamed file, or a build / CI / packaging file",
    ),
}


def gate_skip_reason(check_name: str, diff: str) -> str:
    """Why *check_name* has nothing to look at in *diff*, or "" to run it.

    An empty diff means unknown, never "skip": the gate may only skip on
    positive evidence, like ``relevance.check_applies``.
    """
    gate = GATES.get(check_name)
    if gate is None or not diff.strip():
        return ""
    lines_re, paths_re, needs = gate
    if lines_re is not None:
        # build-wiring's markers are diff headers, so it reads the raw diff.
        haystack = diff if check_name == "build-wiring" else changed_text(diff)
        if lines_re.search(haystack):
            return ""
    if paths_re is not None and any(paths_re.search(p) for p in changed_paths(diff)):
        return ""
    return f"no {needs} in the diff"


__all__ = ["GATES", "changed_paths", "changed_text", "gate_skip_reason"]
