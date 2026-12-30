"""What a Develocity server says about a project's tests."""

from __future__ import annotations

from dataclasses import dataclass, field
from urllib.parse import urlencode

from franktheunicorn.data_access.base import FetchResult


@dataclass(frozen=True)
class TestOutcomes:
    """How one test class did across the builds of a window.

    Counts are builds. ``flaky`` is Develocity's word for "failed, then passed
    on a retry inside the same build"; a project that does not retry (Spark)
    never has any, and a class that fails in some builds and passes in others
    shows up as ``failed`` beside ``passed`` instead.
    """

    __test__ = False  # not a pytest class, whatever the name says

    name: str
    failed: int = 0
    flaky: int = 0
    passed: int = 0
    skipped: int = 0

    @property
    def simple_name(self) -> str:
        return self.name.rsplit(".", 1)[-1]

    @property
    def bad(self) -> int:
        """Builds in which it failed at least once."""
        return self.failed + self.flaky

    @property
    def runs(self) -> int:
        """Builds in which it ran to a verdict."""
        return self.failed + self.flaky + self.passed

    @property
    def never_passed(self) -> bool:
        """Failed outright every time it ran: broken, not intermittent."""
        return self.failed > 0 and self.passed == 0 and self.flaky == 0


@dataclass(frozen=True)
class TestOutcomeReport(FetchResult):
    """The test classes that failed in a project's builds, and how often.

    Only classes with at least one failed or flaky build are listed, and only
    builds that published a scan are counted, so a class that is absent has
    not been shown to be stable.
    """

    __test__ = False

    server: str = ""
    project: str = ""
    tags: tuple[str, ...] = ()
    window_days: int = 0
    tests: tuple[TestOutcomes, ...] = field(default_factory=tuple)
    #: Builds in the window that ran tests. The dashboard says; the API does not.
    build_count: int | None = None

    def lookup(self, test: str) -> TestOutcomes | None:
        """The class *test* names, or ``None``.

        A CI log usually gives a suite without its package, so a bare name
        matches on the class's simple name, but only when exactly one listed
        class has it: two ``JoinSuite``s in different packages are not
        evidence about either.
        """
        test = test.strip()
        if not test or any(ch.isspace() for ch in test):
            return None
        for outcomes in self.tests:
            if outcomes.name == test:
                return outcomes
        if "." in test:
            return None
        matches = [o for o in self.tests if o.simple_name == test]
        return matches[0] if len(matches) == 1 else None

    def url_for(self, outcomes: TestOutcomes) -> str:
        """The server's Tests dashboard page for one class over this window."""
        params: list[tuple[str, str]] = [("search.rootProjectNames", self.project)]
        params += [("search.tags", tag) for tag in self.tags]
        params += [
            ("search.relativeStartTime", f"P{self.window_days}D"),
            ("search.timeZoneId", "UTC"),
            ("tests.container", outcomes.name),
        ]
        return f"{self.server}/scans/tests?{urlencode(params)}"
