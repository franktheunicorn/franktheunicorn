"""Which database the settings pick, and what a SQLite one is given.

The options matter: without them two threads that read and then write collide,
and one fails at once with "database is locked". The default database always
had them. A ``DATABASE_URL`` that named a SQLite file did not.
"""

from __future__ import annotations

import itertools
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import dj_database_url
import pytest
from django.conf import settings
from django.db import Error as DatabaseError
from django.db import connections, transaction
from django.db.utils import ConnectionHandler

from franktheunicorn.config.database import SQLITE_ENGINE, SQLITE_OPTIONS, database_settings

Register = Callable[[dict[str, Any]], str]

#: Aliases are never reused: Django keeps one connection object per alias per thread.
_alias_numbers = itertools.count()


class TestDatabaseSettings:
    def test_the_default_is_frank_sqlite3_under_the_data_dir(self, tmp_path: Path) -> None:
        assert database_settings(None, tmp_path) == {
            "ENGINE": SQLITE_ENGINE,
            "NAME": str(tmp_path / "frank.sqlite3"),
            "OPTIONS": SQLITE_OPTIONS,
        }

    def test_a_blank_url_is_the_default(self, tmp_path: Path) -> None:
        # DATABASE_URL= in a .env file.
        assert database_settings("", tmp_path) == database_settings(None, tmp_path)

    def test_the_options_are_the_three_that_stop_database_is_locked(self) -> None:
        assert SQLITE_OPTIONS["transaction_mode"] == "IMMEDIATE"
        assert "journal_mode=WAL" in SQLITE_OPTIONS["init_command"]
        assert SQLITE_OPTIONS["timeout"] >= 20

    @pytest.mark.parametrize(
        ("url", "name"),
        [
            ("sqlite:////var/lib/frank/frank.sqlite3", "/var/lib/frank/frank.sqlite3"),
            ("sqlite:///relative.sqlite3", "relative.sqlite3"),
            ("sqlite://:memory:", ":memory:"),
        ],
    )
    def test_a_sqlite_url_gets_what_the_default_gets(
        self, tmp_path: Path, url: str, name: str
    ) -> None:
        database = database_settings(url, tmp_path)
        assert database["ENGINE"] == SQLITE_ENGINE
        assert database["NAME"] == name
        assert database["OPTIONS"] == database_settings(None, tmp_path)["OPTIONS"]

    def test_an_option_the_url_sets_itself_is_kept(self, tmp_path: Path) -> None:
        database = database_settings("sqlite:////var/lib/frank/frank.sqlite3?timeout=60", tmp_path)
        assert database["OPTIONS"] == {**SQLITE_OPTIONS, "timeout": 60}

    @pytest.mark.parametrize(
        "url",
        [
            "postgres://frank:secret@db.example:5432/frank",
            "postgresql://frank:secret@db.example/frank?sslmode=require",
        ],
    )
    def test_postgres_is_handed_through_as_parsed(self, tmp_path: Path, url: str) -> None:
        # init_command and transaction_mode mean nothing to psycopg.
        assert database_settings(url, tmp_path) == dict(dj_database_url.parse(url))

    def test_each_caller_gets_its_own_options(self, tmp_path: Path) -> None:
        first = database_settings(None, tmp_path)
        first["OPTIONS"]["timeout"] = 1
        via_url = database_settings("sqlite:///x.sqlite3", tmp_path)
        via_url["OPTIONS"]["timeout"] = 2
        assert SQLITE_OPTIONS["timeout"] == 20
        assert database_settings(None, tmp_path)["OPTIONS"]["timeout"] == 20

    def test_the_settings_module_uses_it(self) -> None:
        database = settings.DATABASES["default"]
        if database["ENGINE"] != SQLITE_ENGINE:
            pytest.skip("the suite is running against a DATABASE_URL that is not SQLite")
        assert database["OPTIONS"] == SQLITE_OPTIONS


@pytest.fixture
def register(django_db_blocker: Any) -> Iterator[Register]:
    """Register a throwaway database from a settings dict; hands back its alias."""
    aliases: list[str] = []

    def _register(database: dict[str, Any]) -> str:
        alias = f"probe{next(_alias_numbers)}"
        # A handler of its own fills in the keys Django expects (AUTOCOMMIT, TEST, ...).
        connections.settings[alias] = ConnectionHandler({"default": database}).settings["default"]
        aliases.append(alias)
        return alias

    with django_db_blocker.unblock():
        yield _register
        for alias in aliases:
            _forget(alias)
    for alias in aliases:
        del connections.settings[alias]


def _forget(alias: str) -> None:
    """Close this thread's connection to *alias* and drop Django's handle on it."""
    connections[alias].close()
    del connections[alias]


def _url(tmp_path: Path) -> str:
    return f"sqlite:///{tmp_path / 'frank.sqlite3'}"


class TestOnARealFile:
    """What Django and SQLite do with the settings, since that is the point."""

    def test_a_sqlite_url_connects_in_wal_with_a_busy_timeout_and_immediate(
        self, tmp_path: Path, register: Register
    ) -> None:
        connection = connections[register(database_settings(_url(tmp_path), tmp_path))]
        with connection.cursor() as cursor:
            journal_mode = cursor.execute("PRAGMA journal_mode").fetchone()[0]
            busy_timeout_ms = cursor.execute("PRAGMA busy_timeout").fetchone()[0]
        assert journal_mode == "wal"
        assert busy_timeout_ms == 20_000
        assert connection.transaction_mode == "IMMEDIATE"

    def _read_then_write_on_two_threads(self, alias: str, *, patience: float) -> list[str]:
        """Two transactions that each read, then write; the second writes first.

        ``get_or_create`` inside ``atomic()`` is this shape, and the poll runs
        four of them at a time. Returns what failed, as ``"<thread>: <error>"``.
        """
        with connections[alias].cursor() as cursor:
            cursor.execute("CREATE TABLE probe (id INTEGER PRIMARY KEY, who TEXT)")

        first_has_read = threading.Event()
        second_has_written = threading.Event()
        errors: list[str] = []

        def read_then_write(who: str, before: Callable[[], Any], after: Callable[[], Any]) -> None:
            try:
                with transaction.atomic(using=alias):
                    with connections[alias].cursor() as cursor:
                        cursor.execute("SELECT COUNT(*) FROM probe").fetchone()
                    before()
                    with connections[alias].cursor() as cursor:
                        cursor.execute("INSERT INTO probe (who) VALUES (%s)", [who])
                    after()
            except DatabaseError as exc:
                errors.append(f"{who}: {exc}")
            finally:
                _forget(alias)
                # Whatever happened, never leave the other thread waiting.
                first_has_read.set()
                second_has_written.set()

        def first() -> None:
            # Read, then hold the transaction open until the other thread has
            # written (or, where it must wait for this one, until patience runs out).
            read_then_write(
                "first",
                before=lambda: (first_has_read.set(), second_has_written.wait(patience)),
                after=lambda: None,
            )

        def second() -> None:
            first_has_read.wait(30)
            read_then_write("second", before=lambda: None, after=second_has_written.set)

        threads = [threading.Thread(target=first), threading.Thread(target=second)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)
        assert not any(thread.is_alive() for thread in threads)
        return errors

    def _rows(self, alias: str) -> list[str]:
        with connections[alias].cursor() as cursor:
            return [row[0] for row in cursor.execute("SELECT who FROM probe ORDER BY id")]

    def test_a_reader_that_turns_writer_waits_its_turn(
        self, tmp_path: Path, register: Register
    ) -> None:
        alias = register(database_settings(_url(tmp_path), tmp_path))
        # The second thread cannot begin until the first commits, so the first
        # only ever waits out its patience.
        assert self._read_then_write_on_two_threads(alias, patience=0.2) == []
        assert self._rows(alias) == ["first", "second"]

    def test_without_the_options_the_same_two_threads_collide(
        self, tmp_path: Path, register: Register
    ) -> None:
        # The control: what DATABASE_URL=sqlite:///... was before it got the
        # options, and proof the test above exercises the collision. If this
        # ever stops failing, Django's or SQLite's defaults changed and the
        # options may no longer be needed.
        alias = register(dict(dj_database_url.parse(_url(tmp_path))))
        errors = self._read_then_write_on_two_threads(alias, patience=30)
        assert errors == ["first: database is locked"]
        assert self._rows(alias) == ["second"]
