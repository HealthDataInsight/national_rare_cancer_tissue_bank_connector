"""Optional end-to-end bundle test (the whole preparation step).

Generates a throwaway PEM key, pseudonymises the fixture, drives the real
SDE-supplied manifest script, then verifies every ``Manifest.csv`` signature
against the public key with the SDE's PSS params. Skipped automatically if the
script has not been placed in ``bin/`` or its external tools aren't on PATH.
"""

import base64
import csv
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

import manifest_bundle
import pseudonymise
import salts

NDRS_SALT, TISSUE_BANK_SALT = salts.load()
FIXTURES = Path(__file__).resolve().parent.parent / "fixtures"

_SCRIPT = manifest_bundle.find_script()
_MISSING = manifest_bundle.missing_tools(_SCRIPT) if _SCRIPT else []


def _private_key(work):
    """A fresh unencrypted PEM key (PKCS#8 "BEGIN PRIVATE KEY") in ``work``.

    openssl can sign with it and the script accepts it (only OpenSSH-format
    keys are rejected).
    """
    key = work / "key.pem"
    subprocess.run(
        [
            "openssl",
            "genpkey",
            "-algorithm",
            "RSA",
            "-pkeyopt",
            "rsa_keygen_bits:2048",
            "-out",
            str(key),
        ],
        check=True,
        capture_output=True,
    )
    return key


@unittest.skipUnless(
    _SCRIPT is not None,
    "manifest script not present — it is supplied by the"
    " EE-SDE; place it in bin/ to run this test",
)
@unittest.skipIf(_MISSING, "missing tools: %s" % ", ".join(_MISSING))
class BundleE2E(unittest.TestCase):
    def test_bundle_and_verify_signatures(self):
        work = Path(tempfile.mkdtemp())
        key = _private_key(work)
        pub = work / "pub.pem"
        subprocess.run(
            ["openssl", "pkey", "-in", str(key), "-pubout", "-out", str(pub)],
            check=True,
            capture_output=True,
        )

        dataset = work / "dataset"
        dataset.mkdir()
        pseudonymise.transform(
            FIXTURES / "sample_extract.csv",
            dataset / "extract.pseudo.csv",
            NDRS_SALT,
            TISSUE_BANK_SALT,
        )

        to_copy = manifest_bundle.build_bundle(dataset, key, passphrase="")
        self.assertTrue((to_copy / "Manifest.csv").is_file())

        with open(to_copy / "Manifest.csv", newline="", encoding="utf-8") as f:
            rows = list(csv.DictReader(f))
        self.assertTrue(rows, "manifest has no file rows")
        for row in rows:
            fname = row["file_name"]
            sig = work / (fname + ".sig")
            sig.write_bytes(base64.b64decode(row["signed_hash"]))
            proc = subprocess.run(
                [
                    "openssl",
                    "dgst",
                    "-sha256",
                    "-sigopt",
                    "rsa_padding_mode:pss",
                    "-sigopt",
                    "rsa_pss_saltlen:-1",
                    "-verify",
                    str(pub),
                    "-signature",
                    str(sig),
                    str(to_copy / fname),
                ],
                capture_output=True,
                text=True,
            )
            self.assertIn(
                "Verified OK",
                proc.stdout,
                "signature check failed for %s: %s%s"
                % (fname, proc.stdout, proc.stderr),
            )

    def test_excluded_dataset_file_fails_bundle(self):
        # create_manifest.sh's find excludes files named like its own outputs;
        # build_bundle must refuse a bundle that doesn't represent every
        # dataset file instead of shipping an empty manifest.
        work = Path(tempfile.mkdtemp())
        key = _private_key(work)
        dataset = work / "dataset"
        dataset.mkdir()
        # The only data file shares the manifest's name -> never bundled.
        (dataset / "Manifest.csv").write_text("a,b\n1,2\n", encoding="utf-8")
        with self.assertRaises(RuntimeError):
            manifest_bundle.build_bundle(dataset, key, passphrase="")

    def test_relative_key_path_resolves(self):
        # Regression: create_manifest.sh runs with cwd=dataset_dir, so a relative
        # key path must be made absolute first or the script can't find the key.
        work = Path(tempfile.mkdtemp())
        key = _private_key(work)
        dataset = work / "dataset"
        dataset.mkdir()
        pseudonymise.transform(
            FIXTURES / "sample_extract.csv",
            dataset / "extract.pseudo.csv",
            NDRS_SALT,
            TISSUE_BANK_SALT,
        )
        # A key path relative to the test's cwd (NOT to dataset_dir).
        rel_key = os.path.relpath(key, os.getcwd())
        self.assertFalse(os.path.isabs(rel_key))
        to_copy = manifest_bundle.build_bundle(dataset, rel_key, passphrase="")
        self.assertTrue((to_copy / "Manifest.csv").is_file())


# A minimal stand-in for the SDE script: gzips every file in its folder
# except itself and the manifest — the same sweep-everything behaviour the
# strict check must defend against. Needs only bash + gzip.
_STUB = """#!/bin/bash
read -r _passphrase
mkdir -p TO_COPY
echo "file_name,file_size,signed_hash" > TO_COPY/Manifest.csv
for f in *; do
  [ -f "$f" ] || continue
  [ "$f" = "create_manifest.sh" ] && continue
  gzip -c "$f" > "TO_COPY/$f.gz"
  echo "\\"$f.gz\\",\\"1\\",\\"stub\\"" >> TO_COPY/Manifest.csv
done
"""


@unittest.skipIf(
    manifest_bundle.missing_tools(Path("create_manifest.sh")),
    "bash toolchain not on PATH",
)
class StrictBundleVerification(unittest.TestCase):
    """expected_files: the manifest must list exactly those, or nothing ships."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        (self.dir / "create_manifest.sh").write_text(_STUB)
        # The key lives OUTSIDE the bundled folder, like the real layout.
        self.key = Path(tempfile.mkdtemp()) / "key.pem"
        self.key.write_text("not really a key; only existence is checked\n")
        (self.dir / "data.csv").write_text("a,b\n1,2\n")

    def _build(self, expected):
        return manifest_bundle.build_bundle(
            self.dir,
            self.key,
            passphrase="",
            script_path=self.dir / "create_manifest.sh",
            expected_files=expected,
        )

    def test_clean_folder_passes(self):
        to_copy = self._build(["data.csv"])
        with open(to_copy / "Manifest.csv", newline="") as f:
            names = [r["file_name"] for r in csv.DictReader(f)]
        self.assertEqual(names, ["data.csv.gz"])

    def test_stray_file_aborts_and_removes_bundle(self):
        # A file nobody expected would be signed and shipped — the run must
        # refuse AND leave nothing for ship_to_sde.py to pick up.
        (self.dir / "stray.txt").write_text("left behind\n")
        with self.assertRaisesRegex(RuntimeError, "stray.txt"):
            self._build(["data.csv"])
        self.assertFalse((self.dir / "TO_COPY").exists())

    def test_script_failure_leaves_no_partial_bundle(self):
        # A script that creates a partial TO_COPY then dies must not leave it
        # behind — ship_to_sde would select it as the newest prepared run.
        (self.dir / "create_manifest.sh").write_text(
            "#!/bin/bash\nread -r _p\nmkdir -p TO_COPY\n"
            "echo 'file_name,file_size,signed_hash' > TO_COPY/Manifest.csv\n"
            "exit 7\n"
        )
        with self.assertRaisesRegex(RuntimeError, "exit 7"):
            self._build(["data.csv"])
        self.assertFalse((self.dir / "TO_COPY").exists())

    def test_empty_leftover_to_copy_is_cleared_not_fatal(self):
        # An empty TO_COPY from an earlier failure would trip the script's
        # continue-prompt (eating the passphrase line) — it must be removed,
        # and the run must then succeed.
        (self.dir / "TO_COPY").mkdir()
        to_copy = self._build(["data.csv"])
        self.assertTrue((to_copy / "Manifest.csv").is_file())

    def test_missing_expected_file_aborts(self):
        with self.assertRaisesRegex(RuntimeError, "missing: other.csv"):
            self._build(["other.csv", "data.csv"])
        self.assertFalse((self.dir / "TO_COPY").exists())

    def test_name_extension_stray_not_mistaken_for_expected(self):
        # data.csv.orig bundles as data.csv.orig.gz, which merely STARTS WITH
        # the expected name — it must still count as a stray, not a match.
        (self.dir / "data.csv.orig").write_text("edited copy\n")
        with self.assertRaisesRegex(RuntimeError, "data.csv.orig"):
            self._build(["data.csv"])
        self.assertFalse((self.dir / "TO_COPY").exists())


if __name__ == "__main__":
    unittest.main()
