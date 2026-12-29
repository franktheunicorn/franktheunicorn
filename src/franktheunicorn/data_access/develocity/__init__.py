"""Develocity (Gradle's build-scan server) as a source of test history."""

from franktheunicorn.data_access.develocity.fetcher import DevelocityFetcher
from franktheunicorn.data_access.develocity.history import branch_history, clear_cache
from franktheunicorn.data_access.develocity.types import TestOutcomeReport, TestOutcomes

__all__ = [
    "DevelocityFetcher",
    "TestOutcomeReport",
    "TestOutcomes",
    "branch_history",
    "clear_cache",
]
