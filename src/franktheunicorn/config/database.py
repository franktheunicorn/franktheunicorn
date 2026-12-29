"""Which database this process talks to, and what a SQLite connection needs.

Kept out of ``settings.py`` so it can be called with a URL and a directory and
tested: settings are evaluated once, at import, from the environment.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import dj_database_url

SQLITE_ENGINE = "django.db.backends.sqlite3"

#: What every SQLite connection gets, however the file was named.
#:
#: The web app and worker share this file. WAL lets readers and a writer
#: coexist, and the busy timeout makes contending writers wait instead of
#: failing fast with "database is locked".
#:
#: IMMEDIATE: a transaction takes the write lock when it begins. The default
#: (DEFERRED) starts as a reader and upgrades on its first write, and an
#: upgrade that collides with another writer fails at once — SQLite cannot
#: honour the busy timeout there without risking deadlock. With the worker
#: reviewing on ten threads that collision is routine, not rare.
SQLITE_OPTIONS: dict[str, Any] = {
    "timeout": 20,
    "init_command": "PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL;",
    "transaction_mode": "IMMEDIATE",
}


def database_settings(database_url: str | None, data_dir: Path) -> dict[str, Any]:
    """Django's ``DATABASES["default"]`` for this process.

    ``DATABASE_URL`` wins when it is set (it is how Postgres is selected);
    otherwise the local-first default, ``frank.sqlite3`` under *data_dir*.

    A ``sqlite://`` URL names the same kind of file the default does, so it
    gets the same options. It used not to: only the default path had them, so
    ``DATABASE_URL=sqlite:///...`` ran with a rollback journal, deferred
    transactions and SQLite's five-second timeout, and the first cycle's
    parallel refresh logged "database is locked" and dropped those PRs until
    the next one. An option the URL sets itself (``?timeout=60``) is kept.
    """
    if not database_url:
        return {
            "ENGINE": SQLITE_ENGINE,
            "NAME": str(data_dir / "frank.sqlite3"),
            "OPTIONS": dict(SQLITE_OPTIONS),
        }
    database: dict[str, Any] = dict(dj_database_url.parse(database_url))
    if database.get("ENGINE") == SQLITE_ENGINE:
        database["OPTIONS"] = {**SQLITE_OPTIONS, **database.get("OPTIONS", {})}
    return database
