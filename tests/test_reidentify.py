"""Tests for the inbound sample re-identifier (reidentify.py + CLI)."""

import csv
import io
import logging
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import env
import lookup
import pseudonymise
import reidentify
import reidentify_from_sde
import salts

SRI_SALT, TISSUE_BANK_SALT = salts.load()
FIXTURES = Path(__file__).resolve().parent.parent / "fixtures"

# Four sample ids from fixtures/sample_extract.csv whose rows carry all three
# required identifier fields, so they are shipped and land in the lookup table.
RESOLVABLE = [
    "TS16-00228 A",
    "RGT12345678-001",
    "TS20-51096 A",
    "RGT87654321-001",
]
# A sample id on a skipped fixture row (blank SRI) — never written to the lookup.
UNKNOWN_SAMPLE = "TS15-99999 A"


def pseudo(sample_id):
    return pseudonymise.pseudonymise_sample_id(sample_id, TISSUE_BANK_SALT)


def build_lookup_db():
    """A lookup DB populated from the fixture extract (4 resolvable mappings)."""
    tmp = Path(tempfile.mkdtemp())
    db = tmp / "lookup.sqlite"
    with lookup.open_lookup_sink(db) as sink:
        pseudonymise.transform(
            FIXTURES / "sample_extract.csv",
            tmp / "pseudo.csv",
            SRI_SALT,
            TISSUE_BANK_SALT,
            lookup_sink=sink,
        )
    return db


def write_csv(path, header, rows):
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(header)
        writer.writerows(rows)


def read_csv(path):
    with open(path, newline="", encoding="utf-8") as f:
        reader = csv.reader(f)
        return list(reader)


class TransformCore(unittest.TestCase):
    def setUp(self):
        # The transform logs a WARNING per un-re-identified id; keep output quiet.
        logging.getLogger("reidentify").setLevel(logging.ERROR)
        self.db = build_lookup_db()
        self.tmp = Path(tempfile.mkdtemp())

    def _run(self, header, rows):
        inp = self.tmp / "req.csv"
        out = self.tmp / "out.csv"
        self.errors = self.tmp / "errors.csv"
        write_csv(inp, header, rows)
        with lookup.open_lookup_reader(self.db) as reader:
            stats = reidentify.transform(inp, out, reader, errors_path=self.errors)
        return stats, read_csv(out)

    def test_reidentifies_and_renames_column_preserving_others(self):
        header = ["request_id", "researcher_name", "pseudo_sample_id"]
        cell = ", ".join(pseudo(s) for s in RESOLVABLE)
        stats, out = self._run(header, [["REQ-1", "Dr X", cell]])
        # pseudo_sample_id column renamed to sample_id; others pass through.
        self.assertEqual(out[0], ["request_id", "researcher_name", "sample_id"])
        self.assertEqual(out[1][0], "REQ-1")
        self.assertEqual(out[1][1], "Dr X")
        # sample_id cell now the plain ids, same order.
        self.assertEqual(out[1][2], ", ".join(RESOLVABLE))
        self.assertEqual(
            (stats.rows, stats.reidentified, stats.not_reidentified),
            (1, len(RESOLVABLE), 0),
        )

    def test_order_and_duplicates_preserved(self):
        header = ["pseudo_sample_id"]
        ids = ["RGT12345678-001", "TS16-00228 A", "RGT12345678-001"]
        cell = ", ".join(pseudo(s) for s in ids)
        _, out = self._run(header, [[cell]])
        self.assertEqual(out[0], ["sample_id"])
        self.assertEqual(out[1][0], "RGT12345678-001, TS16-00228 A, RGT12345678-001")

    def test_not_reidentified_omitted_from_sample_id_cell(self):
        header = ["pseudo_sample_id"]
        unknown = pseudo(UNKNOWN_SAMPLE)
        cell = "%s, %s" % (pseudo("TS16-00228 A"), unknown)
        stats, out = self._run(header, [[cell]])
        # Row kept; the sample_id cell holds ONLY the re-identified id — the miss
        # is left out entirely (it goes to the error file, not inline).
        self.assertEqual(out[1][0], "TS16-00228 A")
        self.assertEqual(
            (stats.reidentified, stats.not_reidentified, stats.rows_with_errors),
            (1, 1, 1),
        )

    def test_all_not_reidentified_gives_empty_cell_but_keeps_row(self):
        header = ["request_id", "pseudo_sample_id"]
        stats, out = self._run(header, [["REQ-1", "%s, %s" % ("f" * 64, "e" * 64)]])
        self.assertEqual(out[1], ["REQ-1", ""])  # row kept, cell emptied
        self.assertEqual((stats.reidentified, stats.not_reidentified), (0, 2))

    def test_error_file_keeps_pseudo_column_and_lists_only_problem_rows(self):
        header = ["request_id", "pseudo_sample_id"]
        unknown1 = pseudo(UNKNOWN_SAMPLE)
        unknown2 = "f" * 64
        rows = [
            ["REQ-1", pseudo("TS16-00228 A")],  # all re-identified -> not in errors
            ["REQ-2", "%s, %s" % (pseudo("RGT12345678-001"), unknown1)],  # one miss
            ["REQ-3", "%s, %s" % (unknown2, unknown1)],  # two misses
        ]
        self._run(header, rows)
        err = read_csv(self.errors)
        # Error file keeps the INPUT header (pseudo_sample_id, not sample_id);
        # only the two rows that had misses, with the FULL un-re-identified ids.
        self.assertEqual(err[0], ["request_id", "pseudo_sample_id"])
        self.assertEqual([r[0] for r in err[1:]], ["REQ-2", "REQ-3"])
        self.assertEqual(err[1][1], unknown1)
        self.assertEqual(err[2][1], "%s, %s" % (unknown2, unknown1))

    def test_no_error_file_when_all_reidentified(self):
        header = ["pseudo_sample_id"]
        self._run(header, [[pseudo("TS16-00228 A")]])
        self.assertFalse(self.errors.exists())

    def test_blank_pseudo_cell(self):
        header = ["request_id", "pseudo_sample_id"]
        stats, out = self._run(header, [["REQ-1", ""]])
        self.assertEqual(out[1], ["REQ-1", ""])
        self.assertEqual(
            (stats.rows, stats.pseudo_sample_ids, stats.rows_without_ids), (1, 0, 1)
        )

    def test_header_match_is_case_insensitive(self):
        header = ["Request_ID", "Pseudo_Sample_ID"]
        stats, out = self._run(header, [["REQ-1", pseudo("TS16-00228 A")]])
        # Other columns keep their spelling; the matched pseudo column becomes
        # the canonical lowercase sample_id.
        self.assertEqual(out[0], ["Request_ID", "sample_id"])
        self.assertEqual(out[1], ["REQ-1", "TS16-00228 A"])
        self.assertEqual(stats.reidentified, 1)

    def test_whitespace_and_empty_ids_ignored(self):
        header = ["pseudo_sample_id"]
        # Leading/trailing spaces and stray empties around the separators.
        cell = "  %s ,, %s ,  " % (pseudo("TS16-00228 A"), pseudo("TS20-51096 A"))
        stats, out = self._run(header, [[cell]])
        self.assertEqual(out[1][0], "TS16-00228 A, TS20-51096 A")
        self.assertEqual((stats.pseudo_sample_ids, stats.reidentified), (2, 2))


class TransformErrors(unittest.TestCase):
    def setUp(self):
        self.db = build_lookup_db()
        self.tmp = Path(tempfile.mkdtemp())

    def _transform(self, text):
        inp = self.tmp / "req.csv"
        inp.write_text(text, encoding="utf-8")
        out = self.tmp / "out.csv"
        with lookup.open_lookup_reader(self.db) as reader:
            return reidentify.transform(inp, out, reader)

    def test_missing_pseudo_column_raises(self):
        with self.assertRaises(ValueError) as ctx:
            self._transform("request_id,researcher_name\nREQ-1,Dr X\n")
        self.assertIn("pseudo_sample_id", str(ctx.exception))

    def test_empty_file_raises(self):
        with self.assertRaises(ValueError):
            self._transform("")

    def test_unnamed_column_raises(self):
        with self.assertRaises(ValueError):
            self._transform("pseudo_sample_id,\nabc,def\n")

    def test_output_column_collision_raises(self):
        # Input already carrying a sample_id column would collide with the rename.
        text = "pseudo_sample_id,sample_id\n%s,x\n" % pseudo("TS16-00228 A")
        with self.assertRaises(ValueError) as ctx:
            self._transform(text)
        self.assertIn("sample_id", str(ctx.exception))

    def test_long_row_raises(self):
        # pseudo_sample_id left UNQUOTED: its commas spill into extra cells, so
        # the row is wider than the header — must abort, not mangle.
        pa = pseudo("TS16-00228 A")
        pb = pseudo("RGT12345678-001")
        text = "request_id,pseudo_sample_id\nREQ-1,%s, %s\n" % (pa, pb)
        with self.assertRaises(ValueError) as ctx:
            self._transform(text)
        self.assertIn("row 1", str(ctx.exception))

    def test_short_row_raises(self):
        text = "request_id,researcher_name,pseudo_sample_id\nREQ-1,Dr X\n"
        with self.assertRaises(ValueError):
            self._transform(text)

    def test_duplicate_pseudo_column_raises(self):
        with self.assertRaises(ValueError):
            self._transform("pseudo_sample_id,pseudo_sample_id\na,b\n")

    def test_abort_mid_file_leaves_previous_outputs_untouched(self):
        # Good rows, then a malformed one: the abort must not leave a truncated
        # (but valid-looking) output of plain ids, nor clobber an earlier run's
        # files, nor leak temp files.
        out = self.tmp / "out.csv"
        errors = self.tmp / "errors.csv"
        out.write_text("previous,output\n", encoding="utf-8")
        errors.write_text("previous,errors\n", encoding="utf-8")
        inp = self.tmp / "req.csv"
        inp.write_text(
            "request_id,pseudo_sample_id\nREQ-1,%s\nREQ-2,%s\nREQ-3,a,b\n"
            % (pseudo("TS16-00228 A"), pseudo(UNKNOWN_SAMPLE)),
            encoding="utf-8",
        )
        with lookup.open_lookup_reader(self.db) as reader:
            with self.assertRaises(ValueError):
                reidentify.transform(inp, out, reader, errors_path=errors)
        self.assertEqual(out.read_text(encoding="utf-8"), "previous,output\n")
        self.assertEqual(errors.read_text(encoding="utf-8"), "previous,errors\n")
        self.assertEqual(
            sorted(p.name for p in self.tmp.iterdir()),
            ["errors.csv", "out.csv", "req.csv"],
        )


class OutputName(unittest.TestCase):
    def test_stem_plus_reidentified(self):
        # Input stem + _reidentified, no timestamp; the copy sits beside input.
        name = reidentify_from_sde.output_name(Path("/x/requests.csv"))
        self.assertEqual(name, "requests_reidentified.csv")


class Cli(unittest.TestCase):
    def setUp(self):
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)
        self.db = build_lookup_db()
        self.tmp = Path(tempfile.mkdtemp())
        # Stand-ins for the repo's from_sde/ (where requests are dropped) and
        # to_sde/ (the shipped bundle dir, which plain ids must never enter).
        self.from_sde = self.tmp / "from_sde"
        self.from_sde.mkdir()
        self.to_sde = self.tmp / "to_sde"
        self.to_sde.mkdir()
        self.cell = "%s, %s" % (pseudo("TS16-00228 A"), pseudo("TS20-51096 A"))
        self.input = self.from_sde / "request.csv"
        write_csv(
            self.input, ["request_id", "pseudo_sample_id"], [["REQ-1", self.cell]]
        )

    def _patches(self, db=None):
        return (
            mock.patch.object(env, "TO_SDE_DIR", self.to_sde),
            mock.patch.object(env, "FROM_SDE_DIR", self.from_sde),
            mock.patch.object(lookup, "db_path", lambda: db if db else self.db),
        )

    def _run(self, input_arg, db=None):
        to_sde, from_sde, db_path = self._patches(db)
        with to_sde, from_sde, db_path:
            return reidentify_from_sde.main(["--input", input_arg])

    def test_bare_name_resolves_under_from_sde_and_writes_beside_input(self):
        rc = self._run("request.csv")  # bare name -> from_sde/request.csv
        self.assertEqual(rc, 0)
        out = self.from_sde / "request_reidentified.csv"
        self.assertTrue(out.is_file())
        rows = read_csv(out)
        self.assertEqual(rows[0], ["request_id", "sample_id"])  # column renamed
        self.assertEqual(rows[1], ["REQ-1", "TS16-00228 A, TS20-51096 A"])
        # Fully re-identified -> no companion error file.
        self.assertFalse((self.from_sde / "request_errors.csv").exists())

    def test_not_reidentified_writes_error_file_beside_output(self):
        unknown = pseudo(UNKNOWN_SAMPLE)
        write_csv(
            self.input,
            ["request_id", "pseudo_sample_id"],
            [["REQ-1", "%s, %s" % (pseudo("TS16-00228 A"), unknown)]],
        )
        rc = self._run("request.csv")
        self.assertEqual(rc, 0)  # un-re-identified ids flag loudly but don't fail
        # Main file: sample_id column, only the re-identified id (miss left out).
        main = read_csv(self.from_sde / "request_reidentified.csv")
        self.assertEqual(main[0], ["request_id", "sample_id"])
        self.assertEqual(main[1], ["REQ-1", "TS16-00228 A"])
        # Error file keeps the pseudo_sample_id column; the problem row with the
        # FULL un-re-identified pseudonym.
        err = self.from_sde / "request_errors.csv"
        self.assertTrue(err.is_file())
        rows = read_csv(err)
        self.assertEqual(rows[0], ["request_id", "pseudo_sample_id"])
        self.assertEqual(rows[1], ["REQ-1", unknown])

    def test_clean_rerun_clears_stale_error_file(self):
        # First run leaves an error file; a later clean run must remove it so a
        # lingering file never misleads the user.
        stale = self.from_sde / "request_errors.csv"
        stale.write_text("old,stale\n1,2\n", encoding="utf-8")
        rc = self._run("request.csv")  # self.input is fully resolvable
        self.assertEqual(rc, 0)
        self.assertFalse(stale.exists())

    def test_absolute_input_writes_beside_it(self):
        elsewhere = self.tmp / "elsewhere"
        elsewhere.mkdir()
        inp = elsewhere / "req.csv"
        write_csv(inp, ["pseudo_sample_id"], [[self.cell]])
        rc = self._run(str(inp))
        self.assertEqual(rc, 0)
        self.assertTrue((elsewhere / "req_reidentified.csv").is_file())

    def test_refuses_input_inside_to_sde_dir(self):
        # A request placed in the shipped to_sde/ would write its plain-id copy
        # there too — refuse it.
        inp = self.to_sde / "request.csv"
        write_csv(inp, ["pseudo_sample_id"], [[self.cell]])
        rc = self._run(str(inp))
        self.assertEqual(rc, 1)  # run_cli turns the ValueError into exit 1
        self.assertFalse((self.to_sde / "request_reidentified.csv").exists())

    def test_missing_lookup_db_fails(self):
        rc = self._run("request.csv", db=self.tmp / "absent.sqlite")
        self.assertEqual(rc, 1)

    def test_missing_input_fails(self):
        rc = self._run("nope.csv")
        self.assertEqual(rc, 1)


class Alert(unittest.TestCase):
    def test_banner_names_the_error_file_and_counts(self):
        stats = reidentify.ReidentifyStats(
            pseudo_sample_ids=5, not_reidentified=3, rows_with_errors=2
        )
        errors_csv = Path("/x/from_sde/request_errors.csv")
        stream = io.StringIO()  # not a tty -> no ANSI escapes
        reidentify_from_sde._alert(stats, errors_csv, stream=stream)
        text = stream.getvalue()
        self.assertIn("ATTENTION", text)
        self.assertIn(str(errors_csv), text)
        self.assertIn("3 of 5 pseudo_sample_id(s)", text)
        self.assertIn("could NOT be re-identified", text)
        self.assertIn("ERROR FILE containing the affected pseudo sample Ids", text)
        self.assertNotIn("\033[", text)  # plain for a non-terminal stream


if __name__ == "__main__":
    unittest.main()
