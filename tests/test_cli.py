"""CLI precondition tests: bad state must fail BEFORE the expensive stages."""

import contextlib
import csv
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import env
import lookup
import prepare_extract_for_sde
import pseudonymise
import salts
import ship_to_sde

SRI_SALT, TISSUE_BANK_SALT = salts.load()

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures"


class PrepareEarlyValidation(unittest.TestCase):
    def setUp(self):
        # Point to_sde/, bin/, the key and the lookup DB at throwaway locations.
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.out = Path(tmp.name) / "to_sde"
        self.out.mkdir()
        self.bin = Path(tmp.name) / "bin"
        self.bin.mkdir()
        (self.bin / "create_manifest.sh").write_text("#!/bin/bash\n")
        key = Path(tmp.name) / "key.pem"
        key.write_text("not a real key; only existence is checked early\n")
        db = Path(tmp.name) / "db" / "sample_lookup.sqlite"
        for patcher in (
            mock.patch.object(prepare_extract_for_sde, "TO_SDE_DIR", self.out),
            mock.patch.object(env, "BIN_DIR", self.bin),
            mock.patch.dict(
                os.environ,
                {
                    lookup.DB_ENV_VAR: str(db),
                    prepare_extract_for_sde.PRIVATE_KEY_ENV_VAR: str(key),
                },
            ),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _args(self, *extra, input_path=None):
        src = input_path or str(FIXTURES / "sample_extract.csv")
        return prepare_extract_for_sde.parse_args(["--input", src, *extra])

    def _metadata_file(self, text):
        """Write a throwaway metadata CSV and return its path."""
        p = Path(tempfile.mkdtemp()) / "metadata.csv"
        p.write_text(text, encoding="utf-8")
        return p

    def _paired_input(self, metadata_text):
        """Temp extract.csv (copy of the fixture) + its paired extract_metadata.csv.

        Returns the extract path to pass as --input; the connector derives the
        metadata name (<stem>_metadata.csv) from it.
        """
        d = Path(tempfile.mkdtemp())
        extract = d / "extract.csv"
        extract.write_bytes((FIXTURES / "sample_extract.csv").read_bytes())
        (d / "extract_metadata.csv").write_text(metadata_text, encoding="utf-8")
        return str(extract)

    def test_cli_surface_requires_input(self):
        # The prepare step accepts only --input (and -v); --input is required,
        # and removed/unknown switches (including the dropped --metadata, now
        # paired by name) must be rejected, not silently ignored.
        with self.assertRaises(SystemExit):  # --input is required
            prepare_extract_for_sde.parse_args([])
        for flag in (
            "--metadata=m.csv",
            "--no-ship",
            "--output-name=x.csv",
            "--sftp-host=h",
            "--manifest-script=s",
            "--no-lookup",
            "--prune-stale",
        ):
            with self.subTest(flag=flag), self.assertRaises(SystemExit):
                self._args(flag)

    def test_default_output_name_is_provider_plus_utc_timestamp(self):
        from datetime import datetime, timezone

        fixed = datetime(2026, 11, 6, 12, 0, 0, tzinfo=timezone.utc)
        self.assertEqual(
            prepare_extract_for_sde.default_output_name("RGT", fixed),
            "tissue_extract_RGT_20261106T120000Z.csv",
        )
        # The live default matches the pattern (sortable, no colons).
        self.assertRegex(
            prepare_extract_for_sde.default_output_name("RGT"),
            r"^tissue_extract_RGT_\d{8}T\d{6}Z\.csv$",
        )
        # A non-alphanumeric provider must not reach a filename.
        with self.assertRaises(ValueError):
            prepare_extract_for_sde.default_output_name("R GT/..")

    def test_default_metadata_name_pairs_with_extract(self):
        # The metadata is named from the extract by a shared stem:
        # <name>.csv -> <name>_metadata.csv.
        self.assertEqual(
            prepare_extract_for_sde.default_metadata_name(
                "tissue_extract_RGT_20261106T120000Z.csv"
            ),
            "tissue_extract_RGT_20261106T120000Z_metadata.csv",
        )
        with self.assertRaises(ValueError):
            prepare_extract_for_sde.default_metadata_name("not_a_csv.txt")

    _GOOD_META_HEADER = (
        "snomed_ct_version,created,tissue_bank,mailbox,"
        "contact_name,contact_email,provider_code\n"
    )

    def test_read_metadata_returns_submitter_provider(self):
        self.assertEqual(
            prepare_extract_for_sde.read_metadata(
                FIXTURES / "sample_extract_metadata.csv"
            ),
            "RGT",
        )

    def test_read_metadata_tolerates_trailing_blank_row(self):
        meta = self._metadata_file(
            self._GOOD_META_HEADER
            + "1.1.1,2026-11-11T09:09:15Z,CUH,m@x.org,J,j@n.net,RGT\n\n"
        )
        self.assertEqual(prepare_extract_for_sde.read_metadata(meta), "RGT")

    def test_read_metadata_bad_header_aborts(self):
        meta = self._metadata_file("a,b,c\n1,2,3\n")
        with self.assertRaisesRegex(ValueError, "metadata header"):
            prepare_extract_for_sde.read_metadata(meta)

    def test_read_metadata_empty_aborts(self):
        meta = self._metadata_file("")
        with self.assertRaisesRegex(ValueError, "metadata file is empty"):
            prepare_extract_for_sde.read_metadata(meta)

    def test_read_metadata_no_data_row_aborts(self):
        meta = self._metadata_file(self._GOOD_META_HEADER)
        with self.assertRaisesRegex(ValueError, "exactly one non-blank data row"):
            prepare_extract_for_sde.read_metadata(meta)

    def test_read_metadata_two_rows_aborts(self):
        meta = self._metadata_file(
            self._GOOD_META_HEADER
            + "1.1.1,2026-11-11T09:09:15Z,CUH,m@x.org,J,j@n.net,RGT\n"
            + "1.1.1,2026-11-11T09:09:15Z,Leeds,m@x.org,K,k@n.net,RR8\n"
        )
        with self.assertRaisesRegex(ValueError, "exactly one non-blank data row"):
            prepare_extract_for_sde.read_metadata(meta)

    def test_read_metadata_blank_provider_aborts(self):
        meta = self._metadata_file(
            self._GOOD_META_HEADER
            + "1.1.1,2026-11-11T09:09:15Z,CUH,m@x.org,J,j@n.net,\n"
        )
        with self.assertRaisesRegex(ValueError, "provider_code is blank"):
            prepare_extract_for_sde.read_metadata(meta)

    def test_read_metadata_row_width_mismatch_aborts(self):
        # Cell count must match the header: an extra cell would ship a
        # malformed file verbatim, and an unquoted comma inside a value
        # shifts every later column (so provider_code reads the wrong cell).
        for label, row in (
            ("extra cell", "1.1.1,2026-11-11T09:09:15Z,CUH,m@x.org,J,j@n.net,RGT,\n"),
            (
                "unquoted comma",
                "1.1.1,2026-11-11T09:09:15Z,Cambridge, CUH,m@x.org,J,j@n.net,RGT\n",
            ),
            ("missing cell", "1.1.1,2026-11-11T09:09:15Z,CUH,m@x.org,J,j@n.net\n"),
        ):
            with self.subTest(label):
                meta = self._metadata_file(self._GOOD_META_HEADER + row)
                with self.assertRaisesRegex(ValueError, r"cells, header has 7"):
                    prepare_extract_for_sde.read_metadata(meta)

    def test_read_metadata_quoted_comma_accepted(self):
        # A comma inside a properly quoted value is one cell, not a mismatch.
        meta = self._metadata_file(
            self._GOOD_META_HEADER
            + '1.1.1,2026-11-11T09:09:15Z,"Cambridge, CUH",m@x.org,J,j@n.net,RGT\n'
        )
        self.assertEqual(prepare_extract_for_sde.read_metadata(meta), "RGT")

    def test_missing_metadata_file_fails_before_any_work(self):
        # An extract with no paired <stem>_metadata.csv beside it aborts early.
        lonely = Path(tempfile.mkdtemp()) / "extract.csv"
        lonely.write_bytes((FIXTURES / "sample_extract.csv").read_bytes())
        with self.assertRaisesRegex(
            FileNotFoundError, "metadata file not found.*extract_metadata.csv"
        ):
            prepare_extract_for_sde.run(self._args(input_path=str(lonely)))
        self.assertEqual(list(self.out.iterdir()), [])

    def _run_capturing_bundle(self, args):
        """Run prepare up to the bundle step; capture build_bundle's call.

        Stops at the (mocked) bundle so no manifest script is needed. Returns
        the captured ``run_dir`` and ``expected_files``.
        """
        captured = {}

        def fake_build(run_dir, key, passphrase, script_path, expected_files):
            captured["run_dir"] = run_dir
            captured["expected"] = expected_files
            raise RuntimeError("stop at bundle")

        with (
            mock.patch.object(
                prepare_extract_for_sde.manifest_bundle,
                "build_bundle",
                side_effect=fake_build,
            ),
            self.assertLogs("prepare_extract_for_sde", "INFO"),
        ):
            with self.assertRaisesRegex(RuntimeError, "stop at bundle"):
                prepare_extract_for_sde.run(args)
        return captured

    def test_metadata_copied_verbatim_and_bundled_with_extract(self):
        captured = self._run_capturing_bundle(self._args())
        run_dir = captured["run_dir"]
        # Metadata copied into the run folder byte-for-byte identical, named
        # from the extract's stem with an _metadata.csv suffix.
        (meta_out,) = run_dir.glob("tissue_extract_RGT_*_metadata.csv")
        self.assertEqual(
            meta_out.read_bytes(),
            (FIXTURES / "sample_extract_metadata.csv").read_bytes(),
        )
        # Both the extract and the metadata are required in the manifest, and
        # the metadata name is the extract name with _metadata.csv.
        self.assertEqual(len(captured["expected"]), 2)
        meta = [n for n in captured["expected"] if n.endswith("_metadata.csv")]
        extract = [n for n in captured["expected"] if not n.endswith("_metadata.csv")]
        self.assertEqual(len(meta), 1)
        self.assertEqual(len(extract), 1)
        self.assertTrue(extract[0].startswith("tissue_extract_RGT_"))
        self.assertEqual(meta[0], extract[0][: -len(".csv")] + "_metadata.csv")

    def test_output_named_from_metadata_not_extract_rows(self):
        # The extract rows carry RGT, but the metadata's submitter code is RR8:
        # the output extract (and metadata) must be named from the metadata.
        src = self._paired_input(
            self._GOOD_META_HEADER
            + "1.1.1,2026-11-11T09:09:15Z,Leeds,m@x.org,K,k@n.net,RR8\n"
        )
        captured = self._run_capturing_bundle(self._args(input_path=src))
        run_dir = captured["run_dir"]
        extract = [
            p
            for p in run_dir.glob("tissue_extract_RR8_*.csv")
            if not p.name.endswith("_metadata.csv")
        ]
        self.assertEqual(len(extract), 1)
        metadata = list(run_dir.glob("tissue_extract_RR8_*_metadata.csv"))
        self.assertEqual(len(metadata), 1)
        self.assertEqual(list(run_dir.glob("tissue_extract_RGT_*.csv")), [])

    def test_extract_row_data_unchanged_by_metadata(self):
        # The per-row sri_provider_code passes through verbatim regardless of
        # the metadata's provider code.
        src = self._paired_input(
            self._GOOD_META_HEADER
            + "1.1.1,2026-11-11T09:09:15Z,Leeds,m@x.org,K,k@n.net,RR8\n"
        )
        captured = self._run_capturing_bundle(self._args(input_path=src))
        (out,) = [
            p
            for p in captured["run_dir"].glob("tissue_extract_RR8_*.csv")
            if not p.name.endswith("_metadata.csv")
        ]
        with open(out, newline="", encoding="utf-8") as f:
            rows = list(csv.reader(f))
        # Column 2 of every shipped data row is the extract's own RGT, not RR8.
        for row in rows[1:]:
            self.assertEqual(row[2], "RGT")

    @unittest.skipIf(
        prepare_extract_for_sde.manifest_bundle.missing_tools(
            Path("create_manifest.sh")
        ),
        "bash toolchain not on PATH",
    )
    def test_end_to_end_manifest_lists_extract_and_metadata(self):
        # Acceptance: a real run (stub signing script) produces a TO_COPY whose
        # Manifest.csv lists exactly the pseudonymised extract AND the metadata.
        stub = (
            "#!/bin/bash\n"
            "read -r _p\n"
            "mkdir -p TO_COPY\n"
            'echo "file_name,file_size,signed_hash" > TO_COPY/Manifest.csv\n'
            "for f in *; do\n"
            '  [ -f "$f" ] || continue\n'
            '  [ "$f" = "create_manifest.sh" ] && continue\n'
            '  gzip -c "$f" > "TO_COPY/$f.gz"\n'
            '  echo "\\"$f.gz\\",\\"1\\",\\"stub\\"" >> TO_COPY/Manifest.csv\n'
            "done\n"
        )
        (self.bin / "create_manifest.sh").write_text(stub)
        with self.assertLogs("prepare_extract_for_sde", "INFO"):
            self.assertEqual(prepare_extract_for_sde.run(self._args()), 0)
        (to_copy,) = self.out.glob("*/TO_COPY")
        with open(to_copy / "Manifest.csv", newline="", encoding="utf-8") as f:
            names = sorted(r["file_name"] for r in csv.DictReader(f))
        self.assertEqual(len(names), 2)
        self.assertTrue(all(n.startswith("tissue_extract_RGT_") for n in names))
        # One gzipped extract (<name>.csv.gz) and one gzipped metadata
        # (<stem>_metadata.csv.gz), sharing the extract's stem.
        meta = [n for n in names if n.endswith("_metadata.csv.gz")]
        extract = [n for n in names if not n.endswith("_metadata.csv.gz")]
        self.assertEqual(len(meta), 1)
        self.assertEqual(len(extract), 1)
        self.assertTrue(extract[0].endswith(".csv.gz"))

    def test_missing_script_fails_before_any_work(self):
        # No script in bin/: the run must stop with guidance BEFORE the
        # transform runs or any lookup row is written — nothing in to_sde/.
        (self.bin / "create_manifest.sh").unlink()
        with self.assertRaisesRegex(FileNotFoundError, "add your manifest script"):
            prepare_extract_for_sde.run(self._args())
        self.assertEqual(list(self.out.iterdir()), [])

    def test_missing_key_file_fails_before_any_work(self):
        with mock.patch.dict(
            os.environ, {prepare_extract_for_sde.PRIVATE_KEY_ENV_VAR: "nope.pem"}
        ):
            with self.assertRaisesRegex(FileNotFoundError, "Private key not found"):
                prepare_extract_for_sde.run(self._args())
        self.assertEqual(list(self.out.iterdir()), [])

    def test_each_run_gets_its_own_timestamped_folder(self):
        # Two runs must not share a folder: outputs land in to_sde/<UTC stamp>/.
        with (
            mock.patch.object(
                prepare_extract_for_sde.manifest_bundle,
                "build_bundle",
                side_effect=RuntimeError("stop"),
            ),
            self.assertLogs("prepare_extract_for_sde", "INFO"),
        ):
            with self.assertRaisesRegex(RuntimeError, "stop"):
                prepare_extract_for_sde.run(self._args())
        (run_dir,) = [d for d in self.out.iterdir() if d.is_dir()]
        self.assertRegex(run_dir.name, r"^\d{8}T\d{6}Z$")
        (csv_file,) = [
            p
            for p in run_dir.glob("tissue_extract_RGT_*.csv")
            if not p.name.endswith("_metadata.csv")
        ]

    def test_lookup_db_inside_to_sde_dir_rejected(self):
        # Every data file in to_sde/ is signed and shipped; a lookup DB
        # (plain sample ids) relocated in there must be refused up front.
        inside = self.out / "sample_lookup.sqlite"
        with mock.patch.dict(os.environ, {lookup.DB_ENV_VAR: str(inside)}):
            with self.assertRaisesRegex(ValueError, lookup.DB_ENV_VAR):
                prepare_extract_for_sde.run(self._args())
        self.assertEqual(list(self.out.iterdir()), [])

    def test_missing_private_key_fails_before_any_work(self):
        no_dotenv = Path(tempfile.mkdtemp()) / "absent.env"  # else .env refills it
        with mock.patch.dict(os.environ), mock.patch.object(env, "DOTENV", no_dotenv):
            os.environ.pop(prepare_extract_for_sde.PRIVATE_KEY_ENV_VAR)
            with self.assertRaisesRegex(
                ValueError, prepare_extract_for_sde.PRIVATE_KEY_ENV_VAR
            ):
                prepare_extract_for_sde.run(self._args())
        self.assertEqual(list(self.out.iterdir()), [])

    def test_missing_salt_fails_before_any_work(self):
        both = {
            salts.SRI_ENV_VAR: SRI_SALT,
            salts.TISSUE_BANK_ENV_VAR: TISSUE_BANK_SALT,
        }
        no_dotenv = Path(tempfile.mkdtemp()) / "absent.env"  # else .env refills it
        for missing in both:
            with (
                self.subTest(missing=missing),
                mock.patch.dict(os.environ, both),
                mock.patch.object(env, "DOTENV", no_dotenv),
            ):
                del os.environ[missing]
                args = self._args()
                with self.assertRaisesRegex(ValueError, missing):
                    prepare_extract_for_sde.run(args)
                self.assertEqual(list(self.out.iterdir()), [])

    def test_production_salts_reach_their_own_columns(self):
        # The real run, with the configured salts: SRI_PSEUDO_SALT ->
        # pseudo_sri, TISSUE_BANK_PSEUDO_SALT -> pseudo_sample_id. (A swap is
        # only detectable once the two salts differ.)
        args = self._args()
        # assertLogs keeps run()'s log lines (incl. any equal-salts warning)
        # off the console.
        with (
            mock.patch.object(
                prepare_extract_for_sde.manifest_bundle,
                "build_bundle",
                side_effect=RuntimeError("stop after stage 2"),
            ),
            self.assertLogs("prepare_extract_for_sde", "INFO"),
        ):
            with self.assertRaisesRegex(RuntimeError, "stop after stage 2"):
                prepare_extract_for_sde.run(args)
        (out,) = [
            p
            for p in self.out.glob("*/tissue_extract_RGT_*.csv")
            if not p.name.endswith("_metadata.csv")
        ]
        with open(out, newline="", encoding="utf-8") as f:
            row = list(csv.reader(f))[1]  # TS16-00228 / "TS16-00228 A"
        self.assertEqual(row[0], pseudonymise.pseudonymise_sri("TS16-00228", SRI_SALT))
        self.assertEqual(
            row[1],
            pseudonymise.pseudonymise_sample_id("TS16-00228 A", TISSUE_BANK_SALT),
        )


class ShipEarlyValidation(unittest.TestCase):
    """Delivery must refuse cleanly before opening any connection."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.out = Path(tmp.name) / "to_sde"
        self.to_copy = self.out / "20261116T120000Z" / "TO_COPY"
        patcher = mock.patch.object(ship_to_sde.env, "TO_SDE_DIR", self.out)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _args(self):
        return ship_to_sde.parse_args(["--sftp-host", "h", "--sftp-user", "u"])

    def test_sftp_host_and_user_are_required(self):
        with self.assertRaises(SystemExit):
            ship_to_sde.parse_args([])

    def test_ships_the_newest_prepared_run_automatically(self):
        # Several prepared runs exist; ship must pick the newest timestamped
        # one on its own (no folder argument), verified via the error that
        # names it: the newest bundle is deliberately broken, the older one
        # is valid — ship must trip on the NEWEST, proving the selection.
        old_run = self.out / "20261115T090000Z" / "TO_COPY"
        old_run.mkdir(parents=True)
        (old_run / "old.csv.gz").write_bytes(b"x")
        (old_run / "Manifest.csv").write_text(
            'file_name,file_size,signed_hash\n"old.csv.gz","1","sig"\n'
        )
        self.to_copy.mkdir(parents=True)  # 20261116T120000Z = newest
        (self.to_copy / "new.csv.gz").write_bytes(b"x")
        with self.assertRaisesRegex(FileNotFoundError, "20261116T120000Z"):
            ship_to_sde.run(self._args())  # newest lacks Manifest.csv

    def test_multiple_runs_announce_which_is_shipped(self):
        # With several prepared runs, the passed-over ones are named so the
        # choice of the newest is never silent.
        for stamp in ("20261115T090000Z", "20261116T120000Z"):
            tc = self.out / stamp / "TO_COPY"
            tc.mkdir(parents=True)
            (tc / "data.csv.gz").write_bytes(b"x")
        self._manifest("data.csv.gz")  # writes into the newest (self.to_copy)
        (self.out / "20261115T090000Z" / "TO_COPY" / "Manifest.csv").write_text(
            'file_name,file_size,signed_hash\n"data.csv.gz","1","sig"\n'
        )
        with self._without_private_key():
            with self.assertLogs("ship_to_sde", "WARNING") as logs:
                # Stops at the missing key — after the selection announcement.
                with self.assertRaises(ValueError):
                    ship_to_sde.run(self._args())
        self.assertIn("20261115T090000Z", logs.output[0])  # passed over
        self.assertIn("NEWEST (20261116T120000Z)", logs.output[0])

    def test_nothing_prepared_fails_with_guidance(self):
        with self.assertRaisesRegex(FileNotFoundError, "prepare_extract_for_sde"):
            ship_to_sde.run(self._args())

    def test_empty_to_copy_fails(self):
        self.to_copy.mkdir(parents=True)
        with self.assertRaisesRegex(FileNotFoundError, "nothing to ship"):
            ship_to_sde.run(self._args())

    def test_bundle_without_manifest_fails(self):
        self.to_copy.mkdir(parents=True)
        (self.to_copy / "data.csv.gz").write_bytes(b"x")
        with self.assertRaisesRegex(FileNotFoundError, "Manifest.csv"):
            ship_to_sde.run(self._args())

    @contextlib.contextmanager
    def _without_private_key(self):
        """No SDE_PRIVATE_KEY, and the real .env can't refill it."""
        no_dotenv = Path(tempfile.mkdtemp()) / "absent.env"
        with mock.patch.dict(os.environ), mock.patch.object(env, "DOTENV", no_dotenv):
            os.environ.pop(ship_to_sde.PRIVATE_KEY_ENV_VAR, None)
            yield

    def _manifest(self, *names):
        lines = ["file_name,file_size,signed_hash"]
        lines += ['"%s","1","sig"' % n for n in names]
        (self.to_copy / "Manifest.csv").write_text("\n".join(lines) + "\n")

    def test_file_not_in_manifest_refused(self):
        # A file added to TO_COPY/ after preparation was never vetted or
        # signed — ship must refuse rather than upload it.
        self.to_copy.mkdir(parents=True)
        (self.to_copy / "data.csv.gz").write_bytes(b"x")
        (self.to_copy / "notes.txt").write_text("remember to ...\n")
        self._manifest("data.csv.gz")
        with self.assertRaisesRegex(RuntimeError, "notes.txt"):
            ship_to_sde.run(self._args())

    def test_manifest_entry_missing_from_folder_refused(self):
        self.to_copy.mkdir(parents=True)
        (self.to_copy / "data.csv.gz").write_bytes(b"x")
        self._manifest("data.csv.gz", "gone.csv.gz")
        with self.assertRaisesRegex(RuntimeError, "gone.csv.gz"):
            ship_to_sde.run(self._args())

    def test_missing_private_key_fails_before_connecting(self):
        self.to_copy.mkdir(parents=True)
        (self.to_copy / "data.csv.gz").write_bytes(b"x")
        self._manifest("data.csv.gz")
        with self._without_private_key():
            with self.assertRaisesRegex(ValueError, ship_to_sde.PRIVATE_KEY_ENV_VAR):
                ship_to_sde.run(self._args())


class LoadDotenv(unittest.TestCase):
    def test_reads_pairs_skips_comments_and_env_wins(self):
        dotenv = Path(tempfile.mkdtemp()) / ".env"
        dotenv.write_text(
            "# comment\n\nNRCTD_A=from_file\nNRCTD_B = spaced \n" "NRCTD_C=from_file\n",
            encoding="utf-8",
        )
        with mock.patch.dict(os.environ, {"NRCTD_C": "from_env"}):
            env.load_dotenv(dotenv)
            self.assertEqual(os.environ["NRCTD_A"], "from_file")
            self.assertEqual(os.environ["NRCTD_B"], "spaced")
            self.assertEqual(os.environ["NRCTD_C"], "from_env")

    def test_missing_file_is_fine(self):
        env.load_dotenv(Path(tempfile.mkdtemp()) / "nope.env")


if __name__ == "__main__":
    unittest.main()
