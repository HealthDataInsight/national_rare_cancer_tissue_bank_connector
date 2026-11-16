"""Tests for the Universal re-identifier (inbound half).

Covers the full round-trip: pseudonymise an extract (building the lookup DB),
then re-identify an applications file of pseudonyms back to real sample ids.
"""
import csv
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import lookup
import pseudonymise
import reidentify
import salts

NDRS_SALT, TISSUE_BANK_SALT = salts.load()
FIXTURES = Path(__file__).resolve().parent.parent / "fixtures"


class Reidentify(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.db = self.tmp / "lookup.sqlite"
        # Build the lookup DB from the fixture extract (outbound side).
        with lookup.open_lookup_sink(self.db) as sink:
            pseudonymise.transform(
                FIXTURES / "sample_extract.csv", self.tmp / "pseudo.csv",
                NDRS_SALT, TISSUE_BANK_SALT, lookup_sink=sink)
        # Known pseudonyms for two valid fixture samples (real CUH id format).
        self.p_228a = pseudonymise.pseudonymise_sample_id(
            "TS16-00228 A", TISSUE_BANK_SALT
        )
        self.p_51096a = pseudonymise.pseudonymise_sample_id(
            "TS20-51096 A", TISSUE_BANK_SALT
        )

    def _apps_file(self, rows, header=("pseudo_sample_id", "requested_by")):
        path = self.tmp / "apps.csv"
        with open(path, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(header)
            w.writerows(rows)
        return path

    def _reid(self, apps, **kw):
        out = self.tmp / "resolved.csv"
        with lookup.open_lookup_reader(self.db) as reader:
            stats = reidentify.reidentify(apps, out, reader, **kw)
        with open(out, newline="", encoding="utf-8") as f:
            return stats, list(csv.DictReader(f))

    def test_resolves_pseudonyms_and_passes_columns_through(self):
        apps = self._apps_file([
            [self.p_228a, "Researcher A"],
            [self.p_51096a, "Researcher B"],
        ])
        stats, rows = self._reid(apps)
        self.assertEqual((stats.read, stats.matched, stats.unmatched), (2, 2, 0))
        self.assertEqual(rows[0]["sample_id"], "TS16-00228 A")
        self.assertEqual(rows[0]["match"], "matched")
        # Input column preserved.
        self.assertEqual(rows[0]["requested_by"], "Researcher A")
        self.assertEqual(rows[1]["sample_id"], "TS20-51096 A")

    def test_unmatched_pseudonym_kept_and_flagged(self):
        apps = self._apps_file([
            [self.p_228a, "Researcher A"],
            ["deadbeef" * 8, "Researcher X"],  # not in the DB
        ])
        stats, rows = self._reid(apps)
        self.assertEqual((stats.matched, stats.unmatched), (1, 1))
        unmatched = [r for r in rows if r["match"] == "unmatched"]
        self.assertEqual(len(unmatched), 1)
        self.assertEqual(unmatched[0]["sample_id"], "")
        self.assertEqual(unmatched[0]["requested_by"], "Researcher X")

    def test_skipped_sample_does_not_reidentify(self):
        # "TS15-99999 A" was on the blank-SRI row -> never entered the lookup; its
        # pseudonym must not resolve.
        apps = self._apps_file(
            [
                [
                    pseudonymise.pseudonymise_sample_id(
                        "TS15-99999 A", TISSUE_BANK_SALT
                    ),
                    "X",
                ]
            ]
        )
        stats, _ = self._reid(apps)
        self.assertEqual((stats.matched, stats.unmatched), (0, 1))

    def test_missing_pseudo_column_raises(self):
        bad = self.tmp / "bad.csv"
        bad.write_text("foo,bar\n1,2\n", encoding="utf-8")
        with lookup.open_lookup_reader(self.db) as reader:
            with self.assertRaises(ValueError):
                reidentify.reidentify(bad, self.tmp / "o.csv", reader)

    def test_extra_fields_row_does_not_abort(self):
        # A malformed row with MORE cells than the header must be processed,
        # not crash the run (DictReader puts extras under the None restkey).
        apps = self.tmp / "apps.csv"
        apps.write_text(
            "pseudo_sample_id,requested_by\n"
            "%s,Researcher A,SPURIOUS,EXTRA\n" % self.p_228a,
            encoding="utf-8")
        with self.assertLogs("reidentify", "WARNING") as logs:
            stats, rows = self._reid(apps)
        self.assertIn("2 extra field(s)", logs.output[0])
        self.assertEqual((stats.read, stats.matched), (1, 1))
        self.assertEqual(rows[0]["sample_id"], "TS16-00228 A")

    def test_bom_in_applications_file(self):
        apps = self.tmp / "apps_bom.csv"
        body = "pseudo_sample_id,requested_by\n%s,A\n" % self.p_228a
        apps.write_bytes(b"\xef\xbb\xbf" + body.encode("utf-8"))
        stats, rows = self._reid(apps)  # must not raise 'column not found'
        self.assertEqual(stats.matched, 1)

    def test_sample_absent_from_latest_extract_still_resolves(self):
        # The lookup only accumulates: a sample from an earlier extract that
        # left the latest one must still re-identify (the SDE may hold its
        # pseudonym from an old submission).
        import csv as _csv
        trimmed = self.tmp / "without_228a.csv"
        with open(FIXTURES / "sample_extract.csv", newline="") as fin, \
                open(trimmed, "w", newline="") as fout:
            w = _csv.writer(fout)
            for row in _csv.reader(fin):
                if not (row and row[3] == "TS16-00228 A"):
                    w.writerow(row)
        with lookup.open_lookup_sink(self.db) as sink:  # next full extract
            pseudonymise.transform(
                trimmed,
                self.tmp / "p2.csv",
                NDRS_SALT,
                TISSUE_BANK_SALT,
                lookup_sink=sink,
            )
        apps = self._apps_file([[self.p_228a, "A"]])
        stats, rows = self._reid(apps)
        self.assertEqual(stats.matched, 1)
        self.assertEqual(rows[0]["sample_id"], "TS16-00228 A")
        self.assertEqual(rows[0]["match"], "matched")

    def test_uppercase_pseudonym_still_resolves(self):
        # Pseudonyms uppercased in transit (Excel, manual copy) must not be
        # silently reported unmatched — lookup values are lowercased.
        apps = self._apps_file([[self.p_228a.upper(), "A"]])
        stats, rows = self._reid(apps)
        self.assertEqual(stats.matched, 1)
        self.assertEqual(rows[0]["sample_id"], "TS16-00228 A")

    def test_resolved_column_collision_rejected(self):
        # An input already carrying sample_id would end up mixing the file's
        # values with ours — refuse rather than guess.
        apps = self._apps_file([[self.p_228a, "X"]],
                               header=("pseudo_sample_id", "sample_id"))
        out = self.tmp / "resolved.csv"
        with lookup.open_lookup_reader(self.db) as reader:
            with self.assertRaises(ValueError):
                reidentify.reidentify(apps, out, reader)

    def test_pseudo_column_matched_case_insensitively(self):
        # Same by-name contract as the transform: header spelling may differ in
        # case/whitespace, the column is still found.
        apps = self._apps_file([[self.p_228a, "A"]],
                               header=("Pseudo_Sample_ID", "requested_by"))
        stats, rows = self._reid(apps)
        self.assertEqual(stats.matched, 1)
        self.assertEqual(rows[0]["sample_id"], "TS16-00228 A")

    def test_custom_pseudo_column(self):
        apps = self._apps_file(
            [[self.p_228a, "A"]], header=("psid", "requested_by"))
        stats, rows = self._reid(apps, pseudo_column="psid")
        self.assertEqual(stats.matched, 1)
        self.assertEqual(rows[0]["sample_id"], "TS16-00228 A")

    def test_cli_round_trip_writes_requested_output(self):
        apps = self._apps_file([[self.p_228a, "A"]])
        custom = self.tmp / "elsewhere" / "resolved.csv"
        args = reidentify.parse_args(
            ["--input", str(apps), "--output", str(custom)])
        with mock.patch.object(reidentify.lookup, "db_path",
                               return_value=self.db):
            self.assertEqual(reidentify.run(args), 0)
        self.assertTrue(custom.is_file())
        with open(custom, newline="", encoding="utf-8") as f:
            rows = list(csv.DictReader(f))
        self.assertEqual(rows[0]["sample_id"], "TS16-00228 A")

    def test_output_inside_out_dir_refused(self):
        # The identifiable copy holds plain sample ids; out/ contents are
        # shipped to the SDE, so writing it there must be refused up front.
        import env
        apps = self._apps_file([[self.p_228a, "A"]])
        inside = env.OUT_DIR / "resolved.csv"
        args = reidentify.parse_args(
            ["--input", str(apps), "--output", str(inside)])
        with mock.patch.object(reidentify.lookup, "db_path",
                               return_value=self.db):
            with self.assertRaisesRegex(ValueError, "outside out/"):
                reidentify.run(args)
        self.assertFalse(inside.exists())


if __name__ == "__main__":
    unittest.main()
