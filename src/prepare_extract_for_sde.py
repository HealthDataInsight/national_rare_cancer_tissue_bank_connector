#!/usr/bin/env python3
"""Prepare a tissue extract for the EE-SDE (step 1 of 2).

Stages:
  1. Read + validate the tissue-bank extract CSV (the 7-column format in
     docs/pseudonymisation.md).
  2. Pseudonymise SRI and sample_id; pass the other columns through; write the
     output CSV into this run's own timestamped folder, ``to_sde/<UTC stamp>/``,
     and record each shipped row's plain sample_id <-> pseudo_sample_id in a
     lab-side lookup table (SQLite; never shipped).
  3. Run the EE-SDE-supplied manifest script (saved into ``bin/`` at
     onboarding; not part of this repository, invoked by full path and
     executed in the run folder per the SDE's instructions) to gzip +
     RSA-PSS sign the output and emit ``TO_COPY/`` with ``<name>.csv.gz`` +
     ``Manifest.csv``. The signed manifest is checked against the one file
     this run produced; a mismatch aborts and removes ``TO_COPY/``.

It does NOT deliver anything. Inspect the run's ``TO_COPY/`` (the path is
printed) and when satisfied, run step 2:

  python src/ship_to_sde.py --sftp-host <host> --sftp-user <user>

Host-agnostic: stdlib + the manifest script's own tools (bash/openssl/gzip/
ssh-keygen for the bash variant; powershell for the PowerShell variant).
Secrets come from the environment, or from a .env file at the repo root (see
.env.example; real env vars win):
  SRI_PSEUDO_SALT         SRI salt, shared for linkage at the SDE (required)
  TISSUE_BANK_PSEUDO_SALT  sample_id salt, the lab's own (required)
  SDE_PRIVATE_KEY          PEM private key for signing + SFTP (required)
  SDE_KEY_PASSPHRASE       the SSH/PEM key passphrase ("" if the key has none)
  TISSUE_BANK_LOOKUP_DB    lookup DB location (default: db/sample_lookup.sqlite)

Example:
  python src/prepare_extract_for_sde.py --input extract.csv
"""

import argparse
import logging
import sys
from datetime import datetime, timezone
from pathlib import Path

import env
import lookup
import manifest_bundle
import pseudonymise
import salts

PRIVATE_KEY_ENV_VAR = env.PRIVATE_KEY_ENV_VAR
KEY_PHRASE_ENV_VAR = env.KEY_PHRASE_ENV_VAR
# Each run's outbound files (the pseudonymised CSV + TO_COPY/) go into a
# fresh timestamped folder under here (to_sde/). Git-ignored, created at runtime.
TO_SDE_DIR = env.TO_SDE_DIR
log = logging.getLogger("prepare_extract_for_sde")


def parse_args(argv=None):
    p = argparse.ArgumentParser(
        description="Pseudonymise a tissue-bank extract and bundle it for the"
        " EE-SDE (step 1 of 2; ship_to_sde.py delivers).",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("--input", required=True, help="Input tissue extract CSV.")
    p.add_argument("-v", "--verbose", action="store_true", help="Debug logging.")
    return p.parse_args(argv)


def default_output_name(provider, now=None):
    """Per-submission shipped file name: provider + UTC timestamp.

    e.g. tissue_extract_RGT_20261106T120000Z.csv — says whose extract it is,
    sorts chronologically, is filesystem-safe (no colons), and is unique per
    run so submissions never overwrite each other on the SDE side.
    """
    if not provider or not provider.isalnum():
        raise ValueError(
            "provider code for the file name must be alphanumeric, got: %r" % provider
        )
    now = now or datetime.now(timezone.utc)
    return "tissue_extract_%s_%s.csv" % (provider, now.strftime("%Y%m%dT%H%M%SZ"))


def peek_provider(in_path):
    """First non-blank sri_provider_code in the extract, for the file name.

    The extract is per-trust today, so the column is a single value in practice
    (the ADR hardcodes the ODS code upstream) — the pipeline reads it from the
    data rather than hardcoding any trust here.
    """
    import csv

    with open(in_path, newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        if reader.fieldnames is None:
            raise ValueError("input file is empty — cannot determine sri_provider_code")
        cols = [
            c
            for c in reader.fieldnames
            if (c or "").strip().lower() == "sri_provider_code"
        ]
        if not cols:
            raise ValueError(
                "no sri_provider_code column in the input header — cannot name the "
                "output (header has: %s)" % ", ".join(reader.fieldnames)
            )
        for row in reader:
            value = (row.get(cols[0]) or "").strip()
            if value:
                return value
    raise ValueError("no non-blank sri_provider_code found in the input")


def run(args):
    in_path = Path(args.input).expanduser()
    if not in_path.is_file():
        raise FileNotFoundError("Input CSV not found: %s" % in_path)
    # Fail on bad preconditions BEFORE the expensive stages, not after them.
    now = datetime.now(timezone.utc)
    output_name = default_output_name(peek_provider(in_path), now)

    private_key = env.private_key_path()

    lookup_db = lookup.db_path()
    # Every data file in a run folder is signed and shipped, so a lookup DB
    # (plain sample ids) relocated under to_sde/ must never be used.
    if TO_SDE_DIR.resolve() in (lookup_db.resolve(), *lookup_db.resolve().parents):
        raise ValueError(
            "%s must not be inside %s: it holds plain sample ids "
            "and files in that directory are shipped to the SDE"
            % (lookup.DB_ENV_VAR, TO_SDE_DIR)
        )

    sri_salt, tissue_bank_salt = salts.load()
    if sri_salt == tissue_bank_salt:
        log.warning(
            "%s equals %s: holders of the linkage salt can recompute "
            "pseudo_sample_ids",
            salts.TISSUE_BANK_ENV_VAR,
            salts.SRI_ENV_VAR,
        )

    # The signing stage's prerequisites are cheap — check them now, before
    # the transform runs and before any lookup rows are committed, so a
    # missing script/tool/key can't waste the expensive work.
    script = manifest_bundle.require_script()
    missing = manifest_bundle.missing_tools(script)
    if missing:
        raise RuntimeError(
            "the manifest script needs these tools on PATH: " + ", ".join(missing)
        )
    if not private_key.is_file():
        raise FileNotFoundError("Private key not found: %s" % private_key)

    # Stage 2: write the pseudonymised CSV into this run's own fresh
    # timestamped folder — nothing else can be in it, so the bundle is clean
    # by construction. Earlier runs' folders are left untouched as history.
    run_dir = TO_SDE_DIR / now.strftime("%Y%m%dT%H%M%SZ")
    run_dir.mkdir(parents=True, exist_ok=True)
    lookup_db.parent.mkdir(parents=True, exist_ok=True)

    out_csv = run_dir / output_name

    log.info("Pseudonymising %s -> %s", in_path, out_csv)
    with lookup.open_lookup_sink(lookup_db) as sink:
        stats = pseudonymise.transform(
            in_path, out_csv, sri_salt, tissue_bank_salt, lookup_sink=sink
        )
    log.info(
        "read %d rows, wrote %d, skipped %d (missing required field), "
        "%d (malformed row width)",
        stats.read,
        stats.sent,
        stats.skipped,
        stats.skipped_malformed,
    )
    log.info(
        "lookup table: %d new rows (%d refreshed) -> %s",
        sink.written,
        sink.refreshed,
        lookup_db,
    )

    # Stage 3: the SDE-supplied manifest/signing step.
    passphrase = env.key_passphrase()
    log.info("Building signed manifest bundle via %s", script)
    to_copy = manifest_bundle.build_bundle(
        run_dir,
        private_key,
        passphrase=passphrase,
        script_path=script,
        expected_files=[output_name],
    )
    bundled = sorted(p.name for p in to_copy.iterdir() if p.is_file())
    log.info("Bundle ready in %s: %s", to_copy, ", ".join(bundled))

    _summary(
        stats,
        bundled,
        to_copy,
        lookup_db=lookup_db,
        lookup_rows=sink.written,
        lookup_refreshed=sink.refreshed,
    )
    return 0


def _summary(stats, bundled, to_copy, lookup_db, lookup_rows, lookup_refreshed):
    log.info(
        "\n".join(
            [
                "",
                "===== tissue extract preparation summary =====",
                "rows read        : %d" % stats.read,
                "rows pseudonymised: %d" % stats.sent,
                "rows skipped (missing required field): %d" % stats.skipped,
                "  - missing SRI          : %d" % stats.skipped_missing_sri,
                "  - missing SRI provider : %d" % stats.skipped_missing_sri_provider,
                "  - missing sample_id    : %d" % stats.skipped_missing_sample_id,
                "rows skipped (malformed row width): %d" % stats.skipped_malformed,
                "lookup table rows: %d new (%d refreshed) -> %s"
                % (lookup_rows, lookup_refreshed, lookup_db),
                "files bundled    : %s" % (", ".join(bundled) or "(none)"),
                "",
                "Next: inspect %s" % to_copy,
                "then deliver with: python src/ship_to_sde.py"
                " --sftp-host <host> --sftp-user <user>",
                "==============================================",
            ]
        )
    )


def main(argv=None):
    return env.run_cli(parse_args, run, log, argv)


if __name__ == "__main__":
    sys.exit(main())
