"""Tests for the lab-side sample lookup table."""
import contextlib
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import env
import lookup
import pseudonymise
import salts

NDRS_SALT, TISSUE_BANK_SALT = salts.load()
FIXTURES = Path(__file__).resolve().parent.parent / "fixtures"


def query(db, sql, params=()):
    """One query on a fresh connection, closed afterwards."""
    with contextlib.closing(sqlite3.connect(db)) as conn:
        return conn.execute(sql, params).fetchall()


class LookupTable(unittest.TestCase):
    def _transform_with_lookup(self):
        tmp = Path(tempfile.mkdtemp())
        out = tmp / "out.csv"
        db = tmp / "lookup.sqlite"
        with lookup.open_lookup_sink(db) as sink:
            stats = pseudonymise.transform(
                FIXTURES / "sample_extract.csv",
                out,
                NDRS_SALT,
                TISSUE_BANK_SALT,
                lookup_sink=sink,
            )
            written = sink.written
        return stats, db, written

    def test_only_shipped_rows_recorded(self):
        stats, db, written = self._transform_with_lookup()
        # One lookup row per shipped (valid) row; skipped rows excluded.
        self.assertEqual(written, stats.sent)
        rows = query(db, "SELECT count(*) FROM sample_lookup")[0][0]
        self.assertEqual(rows, stats.sent)

    def test_maps_pseudo_back_to_plain_sample_id(self):
        _, db, _ = self._transform_with_lookup()
        # "TS16-00228 A" is a valid fixture row; its pseudonym must resolve back.
        pseudo = pseudonymise.pseudonymise_sample_id("TS16-00228 A", TISSUE_BANK_SALT)
        got = query(
            db,
            "SELECT sample_id FROM sample_lookup WHERE pseudo_sample_id=?",
            (pseudo,),
        )[0]
        self.assertEqual(got, ("TS16-00228 A",))

    def test_skipped_sample_absent(self):
        _, db, _ = self._transform_with_lookup()
        # "TS15-99999 A" is on the blank-SRI row (skipped) -> not in the lookup.
        hits = query(
            db,
            "SELECT count(*) FROM sample_lookup WHERE sample_id=?",
            ("TS15-99999 A",),
        )[0][0]
        self.assertEqual(hits, 0)

    def test_rerun_upserts_not_duplicates(self):
        _, db, _ = self._transform_with_lookup()
        before = query(db, "SELECT count(*) FROM sample_lookup")[0][0]
        # Re-run into the SAME db: same keys upsert, row count unchanged, and
        # the sink reports them as refreshes, not new rows.
        out = db.parent / "out2.csv"
        with lookup.open_lookup_sink(db) as sink:
            pseudonymise.transform(
                FIXTURES / "sample_extract.csv",
                out,
                NDRS_SALT,
                TISSUE_BANK_SALT,
                lookup_sink=sink,
            )
            self.assertEqual(sink.written, 0)
            self.assertEqual(sink.refreshed, before)
        after = query(db, "SELECT count(*) FROM sample_lookup")[0][0]
        self.assertEqual(before, after)

    def test_rejects_bad_table_name(self):
        with self.assertRaises(ValueError):
            lookup.SqliteLookupSink(":memory:", table="bad name; DROP TABLE x")


class LookupAccumulates(unittest.TestCase):
    """The table only grows: batches upsert, nothing is removed or flagged."""

    def _db(self):
        return Path(tempfile.mkdtemp()) / "lookup.sqlite"

    def _rows(self, db):
        return query(db, "SELECT sample_id, date_added, last_seen_at"
                         " FROM sample_lookup ORDER BY sample_id")

    def test_unseen_mappings_kept_untouched(self):
        db = self._db()
        with lookup.open_lookup_sink(db) as s1:        # batch 1: A, B, C
            s1.add("A", "PA")
            s1.add("B", "PB")
            s1.add("C", "PC")
        with lookup.open_lookup_sink(db) as s2:        # batch 2: A, B, D
            s2.add("A", "PA")
            s2.add("B", "PB")
            s2.add("D", "PD")
        self.assertEqual((s2.written, s2.refreshed), (1, 2))
        # C, absent from batch 2, is still there and completely unchanged.
        rows = {r[0]: r for r in self._rows(db)}
        self.assertEqual(sorted(rows), ["A", "B", "C", "D"])
        self.assertEqual(rows["C"][1], rows["C"][2])  # never re-seen

    def test_date_added_fixed_last_seen_refreshed(self):
        db = self._db()
        with lookup.open_lookup_sink(db) as s1:
            s1.add("A", "PA")
            first_stamp = s1.run_stamp
        with lookup.open_lookup_sink(db) as s2:        # A re-offered later
            s2.add("A", "PA")
            second_stamp = s2.run_stamp
        ((_, date_added, last_seen),) = self._rows(db)
        self.assertEqual(date_added, first_stamp)   # first sight, kept
        self.assertEqual(last_seen, second_stamp)   # refreshed per batch
        self.assertNotEqual(first_stamp, second_stamp)

    def test_earlier_schema_db_is_migrated(self):
        # A DB created with the earlier columns must keep working.
        db = self._db()
        conn = sqlite3.connect(db)
        conn.execute("CREATE TABLE sample_lookup ("
                     "pseudo_sample_id TEXT PRIMARY KEY,"
                     "sample_id TEXT NOT NULL, provider_code TEXT,"
                     "active INTEGER NOT NULL DEFAULT 1)")
        conn.execute(
            "INSERT INTO sample_lookup VALUES ('POLD', 'OLD', 'RGT', 0)")
        conn.commit()
        conn.close()
        with lookup.open_lookup_sink(db) as s:
            s.add("NEW", "PNEW")
        # Legacy row survives (active/provider_code dropped), new row lands.
        self.assertEqual([r[0] for r in self._rows(db)], ["NEW", "OLD"])
        with lookup.open_lookup_reader(db) as reader:
            self.assertEqual(reader.resolve("POLD"), "OLD")
        # Re-offering the legacy mapping backfills its NULL date_added.
        with lookup.open_lookup_sink(db) as s:
            s.add("OLD", "POLD")
            stamp = s.run_stamp
        rows = {r[0]: r for r in self._rows(db)}
        self.assertEqual(rows["OLD"][1], stamp)   # date_added backfilled
        self.assertEqual(rows["OLD"][2], stamp)   # last_seen_at refreshed


class LookupConflictTripwire(unittest.TestCase):
    """Same pseudo_sample_id arriving with a different sample_id."""

    def _db(self):
        return Path(tempfile.mkdtemp()) / "lookup.sqlite"

    def test_error_mode_raises_and_keeps_first(self):
        db = self._db()
        with self.assertRaises(lookup.LookupConflictError):
            with lookup.open_lookup_sink(db) as sink:
                sink.add("S1", "PSEUDO_X")
                sink.add("S2", "PSEUDO_X")  # same pseudo, different sample
        # The aborting transaction rolls back, so nothing is committed.
        rows = query(db, "SELECT count(*) FROM sample_lookup")[0][0]
        self.assertEqual(rows, 0)

    def test_same_sample_id_is_not_a_conflict(self):
        db = self._db()
        with lookup.open_lookup_sink(db) as sink:
            sink.add("S1", "PSEUDO_X")
            sink.add("S1", "PSEUDO_X")  # same mapping re-offered: a refresh
            self.assertEqual((sink.written, sink.refreshed), (1, 1))
        got = query(db, "SELECT sample_id FROM sample_lookup")[0]
        self.assertEqual(got, ("S1",))


class DbPath(unittest.TestCase):
    def _db_path(self, override=None):
        no_dotenv = Path(tempfile.mkdtemp()) / "absent.env"  # ignore the real .env
        with mock.patch.dict(os.environ), mock.patch.object(env, "DOTENV", no_dotenv):
            os.environ.pop(lookup.DB_ENV_VAR, None)
            if override is not None:
                os.environ[lookup.DB_ENV_VAR] = override
            return lookup.db_path()

    def test_defaults_to_repo_db_dir(self):
        self.assertEqual(
            self._db_path(), env.REPO_ROOT / "db" / "sample_lookup.sqlite")

    def test_absolute_override_used_as_is(self):
        elsewhere = Path(tempfile.mkdtemp()) / "lookup.sqlite"
        self.assertEqual(self._db_path(str(elsewhere)), elsewhere)

    def test_relative_override_is_relative_to_repo_root(self):
        self.assertEqual(
            self._db_path("store/lookup.sqlite"),
            env.REPO_ROOT / "store" / "lookup.sqlite")


if __name__ == "__main__":
    unittest.main()
