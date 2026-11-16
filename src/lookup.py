"""Lab-side sample lookup table: plain ``sample_id`` <-> ``pseudo_sample_id``.

When the SDE requests a sample from the catalogue it refers to it by its
``pseudo_sample_id`` (the raw sample id never reaches the SDE). This table lets
the originating lab resolve that pseudonym back to the real ``sample_id`` so they
can pull the physical sample.

It holds the PLAIN sample id, so it is **lab-side only** — it is written outside
``out/`` and is NEVER part of the TO_COPY bundle shipped to the SDE.

The table only ever ACCUMULATES: every batch upserts its rows (``date_added``
on first sight, ``last_seen_at`` refreshed each time). Nothing is deactivated
or deleted — a pseudonym the SDE holds from any earlier submission must stay
resolvable for as long as the lab keeps the DB.

The real catalogue database and its connection details aren't available yet, so
the default (and only implemented) sink is a portable **SQLite** file: a real
relational table, stdlib-only, no server or credentials. The sink is a small
interface (``add`` / context manager), so a networked-DB sink (Postgres, etc.)
can be dropped in later via :func:`open_lookup_sink` without touching the
pipeline.
"""
import logging
import os
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import env

# The lookup DB holds PLAIN sample ids: lab-side only, never shipped. It
# defaults to db/ at the repo root (git-ignored apart from db/.keep); set
# TISSUE_BANK_LOOKUP_DB in .env to keep it elsewhere, e.g. an absolute path
# on backed-up storage (a relative path is relative to the repo root).
DB_ENV_VAR = "TISSUE_BANK_LOOKUP_DB"
DEFAULT_DB = env.REPO_ROOT / "db" / "sample_lookup.sqlite"
DEFAULT_TABLE = "sample_lookup"
_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

log = logging.getLogger("lookup")


def db_path():
    """Where the lookup DB lives: $TISSUE_BANK_LOOKUP_DB, else db/."""
    env.load_dotenv()
    override = os.environ.get(DB_ENV_VAR)
    return env.REPO_ROOT / Path(override).expanduser() if override else DEFAULT_DB


class LookupConflictError(Exception):
    """A pseudo_sample_id was offered with a different sample_id than stored.

    Under the deterministic hash this can't happen without a SHA-256 collision
    or a logic bug (same sample_id always yields the same pseudonym), so it's a
    data-quality / integrity tripwire: catching it beats silently overwriting
    one sample's mapping, which would mis-re-identify it later.
    """


class SqliteLookupSink:
    """Writes (pseudo_sample_id, sample_id) rows into SQLite.

    The DB is local to the lab that owns the samples, so the provider is
    implied by where the file lives — no provider column.

    Keyed on ``pseudo_sample_id`` (unique); re-running upserts, so a replayed
    extract refreshes rather than duplicates. Rows accumulate: ``date_added``
    records first sight, ``last_seen_at`` the latest batch that carried the
    mapping; nothing is ever deactivated or deleted. Use as a context manager —
    all inserts commit once on a clean exit, roll back on error.
    """

    def __init__(self, db_path, table=DEFAULT_TABLE):
        if not _IDENT.match(table):
            raise ValueError("invalid table name: %r" % table)
        self.db_path = str(Path(db_path).expanduser())
        self.table = table
        self.written = 0      # NEW rows added to the table this run
        self.refreshed = 0    # existing identical mappings re-offered (upserts)
        self.run_stamp = None
        self._conn = None

    def __enter__(self):
        self._conn = sqlite3.connect(self.db_path)
        self.run_stamp = datetime.now(timezone.utc).isoformat()
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS %s ("
            " pseudo_sample_id TEXT PRIMARY KEY,"
            " sample_id TEXT NOT NULL,"
            " date_added TEXT,"
            " last_seen_at TEXT)" % self.table
        )
        # Migrate an earlier-schema DB in place (each ALTER fails harmlessly
        # when already applied).
        for ddl in ("ALTER TABLE %s ADD COLUMN date_added TEXT",
                    "ALTER TABLE %s ADD COLUMN last_seen_at TEXT",
                    "ALTER TABLE %s DROP COLUMN active",
                    "ALTER TABLE %s DROP COLUMN provider_code"):
            try:
                self._conn.execute(ddl % self.table)
            except sqlite3.OperationalError:
                pass
        return self

    def add(self, sample_id, pseudo_sample_id):
        """Store the mapping; raises LookupConflictError on a clash.

        A clash (same pseudonym offered for a different sample) would
        mis-re-identify a sample later, so the run aborts and the transaction
        rolls back — there is no override.
        """
        if self._conn is None:
            raise RuntimeError(
                "lookup sink is not open — use it as a context manager"
                " (with open_lookup_sink(...) as sink)")
        # Tripwire: refuse to let one pseudo_sample_id map to two different
        # sample_ids. Check the stored mapping first (indexed PK lookup, cheap).
        existing = self._conn.execute(
            "SELECT sample_id FROM %s WHERE pseudo_sample_id=?" % self.table,
            (pseudo_sample_id,),
        ).fetchone()
        if existing is not None and existing[0] != sample_id:
            raise LookupConflictError(
                "lookup conflict: pseudo_sample_id %s already maps to "
                "sample_id %r but got %r — not overwriting"
                % (pseudo_sample_id, existing[0], sample_id))
        # Same sample_id (or brand new): upsert, refreshing last_seen_at;
        # date_added keeps its first-sight value.
        self._conn.execute(
            "INSERT INTO %s (pseudo_sample_id, sample_id, date_added,"
            " last_seen_at) VALUES (?, ?, ?, ?)"
            " ON CONFLICT(pseudo_sample_id) DO UPDATE SET"
            " last_seen_at=excluded.last_seen_at,"
            # Backfill first-sight for rows migrated from an earlier schema
            # (their date_added is NULL); never move an existing date.
            " date_added=COALESCE(date_added, excluded.date_added)"
            % self.table,
            (pseudo_sample_id, sample_id, self.run_stamp, self.run_stamp),
        )
        # Count new rows and refreshes separately so the run summary matches
        # what is actually in the table.
        if existing is None:
            self.written += 1
        else:
            self.refreshed += 1
        return True

    def __exit__(self, exc_type, exc, tb):
        if self._conn is not None:
            if exc_type is None:
                self._conn.commit()
            else:
                self._conn.rollback()
            self._conn.close()
            self._conn = None
        return False


class SqliteLookupReader:
    """Reads the lookup table in reverse: ``pseudo_sample_id`` -> plain sample.

    For the future inbound re-identifier: resolves a pseudonym from an SDE
    sample-applications file back to the originating lab's real ``sample_id``.
    Use as a context manager.
    """

    def __init__(self, db_path, table=DEFAULT_TABLE):
        if not _IDENT.match(table):
            raise ValueError("invalid table name: %r" % table)
        self.db_path = str(Path(db_path).expanduser())
        self.table = table
        self._conn = None

    def resolve(self, pseudo_sample_id):
        """Return the plain ``sample_id`` for a pseudonym, or None."""
        if self._conn is None:
            raise RuntimeError(
                "lookup reader is not open — use it as a context manager"
                " (with open_lookup_reader(...) as reader)")
        cur = self._conn.execute(
            "SELECT sample_id FROM %s WHERE pseudo_sample_id=?" % self.table,
            (pseudo_sample_id,),
        )
        row = cur.fetchone()
        return row[0] if row is not None else None

    def __enter__(self):
        self._conn = sqlite3.connect(self.db_path)
        return self

    def __exit__(self, exc_type, exc, tb):
        if self._conn is not None:
            self._conn.close()
            self._conn = None
        return False


def open_lookup_sink(db_path, table=DEFAULT_TABLE):
    """Return a lookup WRITER for the configured target.

    A ``pseudo_sample_id`` arriving with a different ``sample_id`` than stored
    raises :class:`LookupConflictError` and the run aborts — never overwritten.

    Today this is always SQLite at ``db_path``. When a networked catalogue DB
    and its credentials become available, branch here on a connection URL (e.g.
    ``postgresql://...``) and return the matching sink — callers only need the
    ``add`` / context-manager contract, so nothing else changes.
    """
    return SqliteLookupSink(db_path, table=table)


def open_lookup_reader(db_path, table=DEFAULT_TABLE):
    """Return a lookup READER for the configured target (SQLite today)."""
    return SqliteLookupReader(db_path, table=table)
