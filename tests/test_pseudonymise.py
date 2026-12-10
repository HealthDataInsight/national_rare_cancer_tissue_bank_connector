"""Tests for the pseudonymisation recipe and CSV transform.

Run with: mise run tests
(or: PYTHONPATH=src python -m unittest discover -s tests). Uses only stdlib so
it runs anywhere pytest is unavailable.
"""

import csv
import hashlib
import unittest
from pathlib import Path

import pseudonymise
import salts

# The recipe is restated here independently of pseudonymise.py: a failure means
# the code no longer derives pseudonyms the way the SDE (and the lookup table)
# expect, under whatever production salts are configured.
SRI_SALT, TISSUE_BANK_SALT = salts.load()
FIXTURES = Path(__file__).resolve().parent.parent / "fixtures"


def sha256_hex(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class PseudonymVectors(unittest.TestCase):
    def test_pseudonymise_sri(self):
        self.assertEqual(
            pseudonymise.pseudonymise_sri("ABC123", SRI_SALT),
            sha256_hex("servicereportidentifier_ABC123" + SRI_SALT),
        )

    def test_pseudonymise_sample_id(self):
        # Internal per-sample key: hashes sample_id ALONE with the "sampleid_"
        # prefix (SRI is not mixed in).
        self.assertEqual(
            pseudonymise.pseudonymise_sample_id("S1", TISSUE_BANK_SALT),
            sha256_hex("sampleid_S1" + TISSUE_BANK_SALT),
        )

    def test_pseudonymise_sample_id_ignores_sri(self):
        # Same sample_id -> same pseudonym regardless of any SRI context. Uses
        # the real CUH format (SRI + " A"); the embedded space is hashed as-is.
        self.assertEqual(
            pseudonymise.pseudonymise_sample_id("TS16-00228 A", TISSUE_BANK_SALT),
            sha256_hex("sampleid_TS16-00228 A" + TISSUE_BANK_SALT),
        )

    def test_sri_not_trimmed(self):
        # Whitespace is significant: the SRI is hashed as-is; any trimming
        # would change the hash and break linkage.
        self.assertNotEqual(
            pseudonymise.pseudonymise_sri("ABC123", SRI_SALT),
            pseudonymise.pseudonymise_sri(" ABC123 ", SRI_SALT),
        )


class Transform(unittest.TestCase):
    def _run(self):
        import tempfile

        out = Path(tempfile.mkdtemp()) / "out.csv"
        stats = pseudonymise.transform(
            FIXTURES / "sample_extract.csv", out, SRI_SALT, TISSUE_BANK_SALT
        )
        with open(out, newline="", encoding="utf-8") as f:
            rows = list(csv.reader(f))
        return stats, rows

    def test_counts(self):
        stats, rows = self._run()
        # fixture: 7 data rows -> 4 valid, 3 skipped (1 each: blank SRI,
        # blank provider, blank sample_id).
        self.assertEqual(stats.read, 7)
        self.assertEqual(stats.sent, 4)
        self.assertEqual(stats.skipped, 3)
        self.assertEqual(len(rows), 1 + 4)  # header + sent

    def test_skip_breakdown(self):
        stats, _ = self._run()
        self.assertEqual(stats.skipped_missing_sri, 1)
        self.assertEqual(stats.skipped_missing_sri_provider, 1)
        self.assertEqual(stats.skipped_missing_sample_id, 1)

    def test_utf8_bom_header_still_detected(self):
        import tempfile

        src = Path(tempfile.mkdtemp()) / "bom.csv"
        body = (
            ",".join(pseudonymise.INPUT_HEADER) + "\n"
            "TSOK,RGT,2020,S1,site,ffpe,spec\n"
        )
        src.write_bytes(b"\xef\xbb\xbf" + body.encode("utf-8"))  # Excel CSV UTF-8
        out = src.parent / "out.csv"
        stats = pseudonymise.transform(src, out, SRI_SALT, TISSUE_BANK_SALT)
        # Header must be recognised despite the BOM — 1 data row, not 2.
        self.assertEqual((stats.read, stats.sent), (1, 1))

    def _transform_text(self, text):
        """Pseudonymise extract ``text``; return ``(stats, output rows)``."""
        import tempfile

        src = Path(tempfile.mkdtemp()) / "in.csv"
        src.write_text(text, encoding="utf-8")
        out = src.parent / "out.csv"
        stats = pseudonymise.transform(src, out, SRI_SALT, TISSUE_BANK_SALT)
        with open(out, newline="", encoding="utf-8") as f:
            return stats, list(csv.reader(f))

    def test_reordered_header_reads_by_name(self):
        # Values are read by column NAME, so a reordered header must map each
        # value to the right field — the raw sample_id is hashed, never shipped.
        cols = list(pseudonymise.INPUT_HEADER)
        cols[3], cols[4] = cols[4], cols[3]  # sample_id <-> anatomical_site
        stats, rows = self._transform_text(
            ",".join(cols) + "\nTSOK,RGT,2020,site,S1,ffpe,spec\n"
        )
        self.assertEqual(stats.sent, 1)
        self.assertEqual(
            rows[1][1], pseudonymise.pseudonymise_sample_id("S1", TISSUE_BANK_SALT)
        )
        self.assertEqual(rows[1][4], "site")  # anatomical_site, despite the swap
        self.assertNotIn("S1", [c for r in rows for c in r])  # raw id not shipped

    def test_header_with_sri_not_first_maps_correctly(self):
        # Review finding: positional reading shipped the raw SRI in the
        # sri_provider_code column when the SRI column had moved. By-name reading
        # must map it correctly instead.
        stats, rows = self._transform_text(
            "sri_provider_code,service_report_identifier,sample_collection_year,"
            "sample_id,anatomical_site,ffpe_frozen,specimen_type\n"
            "RGT,TS16-00228,2016,TS16-00228 A,719443008,441652008,123038009\n"
        )
        self.assertEqual(stats.sent, 1)
        self.assertEqual(
            rows[1][0], pseudonymise.pseudonymise_sri("TS16-00228", SRI_SALT)
        )
        self.assertEqual(rows[1][2], "RGT")  # provider, not the raw SRI
        flat = ",".join(rows[1])
        self.assertNotIn("TS16-00228", flat)  # raw SRI nowhere in the output

    def test_short_row_skipped_never_shipped(self):
        # Review lens finding: a row missing a cell shifts later values across
        # columns — the raw sample_id would land in a pass-through field. Such
        # rows must be skipped and tallied, never shipped.
        import tempfile

        src = Path(tempfile.mkdtemp()) / "short.csv"
        src.write_text(
            ",".join(pseudonymise.INPUT_HEADER) + "\n"
            "RGT,2016,TS16-1 A,719443008,441652008,123038009\n"  # 6 cells
            "TSOK,RGT,2020,S1,site,ffpe,spec\n",  # valid
            encoding="utf-8",
        )
        out = src.parent / "out.csv"
        stats = pseudonymise.transform(src, out, SRI_SALT, TISSUE_BANK_SALT)
        self.assertEqual(stats.skipped_malformed, 1)
        self.assertEqual(stats.sent, 1)
        flat = out.read_text(encoding="utf-8")
        self.assertNotIn("TS16-1 A", flat)  # raw id from the shifted row absent

    def test_long_row_skipped(self):
        import tempfile

        src = Path(tempfile.mkdtemp()) / "long.csv"
        src.write_text(
            ",".join(pseudonymise.INPUT_HEADER) + "\n"
            "TSOK,RGT,2020,S1,site,ffpe,spec,SPURIOUS\n",  # 8 cells
            encoding="utf-8",
        )
        stats = pseudonymise.transform(
            src, src.parent / "out.csv", SRI_SALT, TISSUE_BANK_SALT
        )
        self.assertEqual(stats.skipped_malformed, 1)
        self.assertEqual(stats.sent, 0)

    def test_unnamed_trailing_header_column_rejected(self):
        # Data under an unnamed column could only be dropped silently — abort.
        import tempfile

        src = Path(tempfile.mkdtemp()) / "trailing.csv"
        src.write_text(
            ",".join(pseudonymise.INPUT_HEADER) + ",\n"
            "TSOK,RGT,2020,S1,site,ffpe,spec,notes\n",
            encoding="utf-8",
        )
        with self.assertRaises(ValueError):
            pseudonymise.transform(
                src, src.parent / "out.csv", SRI_SALT, TISSUE_BANK_SALT
            )

    def test_missing_column_rejected(self):
        import tempfile

        src = Path(tempfile.mkdtemp()) / "missing.csv"
        cols = [c for c in pseudonymise.INPUT_HEADER if c != "sample_id"]
        src.write_text(
            ",".join(cols) + "\nTSOK,RGT,2020,site,ffpe,spec\n", encoding="utf-8"
        )
        with self.assertRaises(ValueError):
            pseudonymise.transform(
                src, src.parent / "out.csv", SRI_SALT, TISSUE_BANK_SALT
            )

    def test_unexpected_extra_column_rejected(self):
        # An unknown column signals upstream drift and may carry identifying
        # data we must not guess about — abort rather than ship around it.
        import tempfile

        src = Path(tempfile.mkdtemp()) / "extra.csv"
        src.write_text(
            ",".join(pseudonymise.INPUT_HEADER) + ",patient_name\n"
            "TSOK,RGT,2020,S1,site,ffpe,spec,Jane\n",
            encoding="utf-8",
        )
        with self.assertRaises(ValueError):
            pseudonymise.transform(
                src, src.parent / "out.csv", SRI_SALT, TISSUE_BANK_SALT
            )

    def test_headerless_file_rejected(self):
        # The header is REQUIRED: without it there is no proof the column
        # positions are right, and a wrong guess could ship a raw identifier.
        import tempfile

        src = Path(tempfile.mkdtemp()) / "noheader.csv"
        src.write_text(
            "TS16-00228,RGT,2016,TS16-00228 A,719443008,441652008,123038009\n",
            encoding="utf-8",
        )
        with self.assertRaises(ValueError):
            pseudonymise.transform(
                src, src.parent / "out.csv", SRI_SALT, TISSUE_BANK_SALT
            )

    def test_empty_file_rejected(self):
        import tempfile

        src = Path(tempfile.mkdtemp()) / "empty.csv"
        src.write_text("", encoding="utf-8")
        with self.assertRaises(ValueError):
            pseudonymise.transform(
                src, src.parent / "out.csv", SRI_SALT, TISSUE_BANK_SALT
            )

    def test_lookup_conflict_aborts_the_transform(self):
        # A conflicting mapping is a hard error: the whole run stops rather
        # than shipping a pseudonym the lookup can't honestly resolve.
        import lookup

        class ConflictingSink:
            def add(self, sample_id, pseudo_sample_id):
                if sample_id == "TS16-00228 A":
                    raise lookup.LookupConflictError("conflict")

        import tempfile

        out = Path(tempfile.mkdtemp()) / "out.csv"
        with self.assertRaises(lookup.LookupConflictError):
            pseudonymise.transform(
                FIXTURES / "sample_extract.csv",
                out,
                SRI_SALT,
                TISSUE_BANK_SALT,
                lookup_sink=ConflictingSink(),
            )

    def test_missing_any_required_field_is_skipped(self):
        import tempfile

        src = Path(tempfile.mkdtemp()) / "in.csv"
        # One row missing two required fields at once -> skipped once, two
        # per-field counters incremented.
        src.write_text(
            ",".join(pseudonymise.INPUT_HEADER) + "\n"
            "TSOK,RGT,2020,S1,site,ffpe,spec\n"  # valid
            ",RGT,2020,,site,ffpe,spec\n",  # missing SRI AND sample_id
            encoding="utf-8",
        )
        out = src.parent / "out.csv"
        stats = pseudonymise.transform(src, out, SRI_SALT, TISSUE_BANK_SALT)
        self.assertEqual(stats.read, 2)
        self.assertEqual(stats.sent, 1)
        self.assertEqual(stats.skipped, 1)
        self.assertEqual(stats.skipped_missing_sri, 1)
        self.assertEqual(stats.skipped_missing_sample_id, 1)
        self.assertEqual(stats.skipped_missing_sri_provider, 0)

    def test_header_and_no_raw_identifiers(self):
        _, rows = self._run()
        self.assertEqual(rows[0], pseudonymise.OUTPUT_HEADER)
        flat = "\n".join(",".join(r) for r in rows)
        self.assertNotIn("TS16-00228", flat)  # raw SRI gone
        self.assertNotIn("RGT12345678-001", flat)  # raw sample_id gone

    def test_quoted_comma_field_round_trips(self):
        _, rows = self._run()
        sites = [r[4] for r in rows[1:]]
        self.assertIn("Skin of trunk, lower", sites)

    def test_known_vector_row(self):
        _, rows = self._run()
        # First fixture data row is TS16-00228 / "TS16-00228 A".
        self.assertEqual(
            rows[1][0], pseudonymise.pseudonymise_sri("TS16-00228", SRI_SALT)
        )
        self.assertEqual(
            rows[1][1],
            pseudonymise.pseudonymise_sample_id("TS16-00228 A", TISSUE_BANK_SALT),
        )


if __name__ == "__main__":
    unittest.main()
