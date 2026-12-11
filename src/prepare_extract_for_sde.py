#!/usr/bin/env python3
"""Prepare a tissue extract for the EE-SDE (step 1 of 2).

Stages:
  1. Read + validate the tissue-bank extract CSV (the 7-column format in
     docs/pseudonymisation.md) and its per-submission metadata CSV. The metadata
     is paired by name, NOT a separate flag: for ``--input foo.csv`` it must sit
     beside it as ``foo_metadata.csv`` (the 7-column format in
     docs/pseudonymisation.md).
  2. Pseudonymise SRI and sample_id; pass the other columns through; write the
     output CSV into this run's own timestamped folder, ``to_sde/<UTC stamp>/``,
     and record each shipped row's plain sample_id <-> pseudo_sample_id in a
     lab-side lookup table (SQLite; never shipped). Copy the metadata CSV
     verbatim into the same folder (never pseudonymised, never altered — it
     carries only submission-level context and contact details for the SDE).
  3. Run the EE-SDE-supplied manifest script (saved into ``bin/`` at
     onboarding; not part of this repository, invoked by full path and
     executed in the run folder per the SDE's instructions) to gzip +
     RSA-PSS sign the output and emit ``TO_COPY/`` with ``<name>.csv.gz`` +
     ``Manifest.csv``. The signed manifest is checked against the two files
     this run produced (the extract and the metadata); a mismatch aborts and
     removes ``TO_COPY/``.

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
  # reads extract.csv and its paired extract_metadata.csv
  python src/prepare_extract_for_sde.py --input extract.csv
"""

import argparse
import csv
import logging
import shutil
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

# The per-submission metadata CSV's columns (a single data row). Describes the
# submission (not any sample): its provider_code is the SUBMITTING tissue bank
# (one per submission), and names the output extract — distinct from the
# extract's per-row sri_provider_code (the reporting provider tied to each SRI,
# which may vary within one extract and is never cross-checked against this).
METADATA_HEADER = [
    "snomed_ct_version",
    "created",
    "tissue_bank",
    "mailbox",
    "contact_name",
    "contact_email",
    "provider_code",
]
# The metadata file is paired with the extract by name, not a flag: the extract
# <stem>.csv is accompanied by <stem>_metadata.csv (both the input the lab
# supplies and the renamed copy shipped in the bundle use this suffix).
METADATA_SUFFIX = "_metadata.csv"


def parse_args(argv=None):
    p = argparse.ArgumentParser(
        description="Pseudonymise a tissue-bank extract and bundle it for the"
        " EE-SDE (step 1 of 2; ship_to_sde.py delivers).",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument(
        "--input",
        required=True,
        help="Input tissue extract CSV. Its metadata is read from the paired"
        " <stem>_metadata.csv beside it (e.g. foo.csv -> foo_metadata.csv).",
    )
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


def default_metadata_name(extract_name):
    """Metadata file name paired with the extract: ``<extract stem>_metadata.csv``.

    Derived from the extract's output name by an underscore suffix on the stem
    (matching the connector's other derived names, ``_reidentified``/``_errors``,
    and keeping the extension unambiguously ``.csv``), e.g.
    ``tissue_extract_RGT_20261106T120000Z_metadata.csv``.
    """
    if not extract_name.endswith(".csv"):
        raise ValueError(
            "extract name must end in .csv to derive the metadata name, got: %r"
            % extract_name
        )
    return extract_name[: -len(".csv")] + METADATA_SUFFIX


def read_metadata(meta_path):
    """Validate the per-submission metadata CSV; return its ``provider_code``.

    The metadata describes the submission (SNOMED CT version, when it was made,
    the submitting tissue bank, mailbox, contact details, provider code). Its
    ``provider_code`` is the SUBMITTER's code — authoritative for naming the
    output extract — unlike the extract's per-row ``sri_provider_code``, which
    may hold multiple/mixed values and is never cross-checked against this.

    Validation (all abort with a ``ValueError`` before any expensive stage):
      - a header carrying exactly the expected columns (any order; missing,
        unexpected or unnamed columns are rejected — read by name, like the
        extract, so a column we don't know is never trusted);
      - exactly one non-blank data row (it is per-submission), whose cell
        count matches the header's (an extra or missing cell — e.g. an unquoted
        comma inside a value — would misalign every later column, and the file
        is shipped verbatim, so it is rejected rather than trusted);
      - a non-blank, alphanumeric ``provider_code`` in that row (it names the
        output file).

    The file's VALUES are otherwise not policed here (e.g. ``created`` shape,
    ``contact_email`` form): the file is shipped verbatim for the SDE to read.
    """
    with open(meta_path, newline="", encoding="utf-8-sig") as f:
        reader = csv.reader(f)
        header = next(reader, None)
        if header is None:
            raise ValueError(
                "metadata file is empty — expected the header: %s"
                % ",".join(METADATA_HEADER)
            )
        norm = [c.strip().lower() for c in header]
        if sorted(norm) != sorted(METADATA_HEADER):
            missing = sorted(set(METADATA_HEADER) - set(norm))
            unexpected = sorted(
                n if n else "(unnamed)" for n in set(norm) - set(METADATA_HEADER)
            )
            raise ValueError(
                "missing or unexpected metadata header:\n"
                "  expected columns: %s\n  missing: %s\n  unexpected: %s"
                % (
                    ",".join(METADATA_HEADER),
                    ", ".join(missing) or "(none)",
                    ", ".join(unexpected) or "(none)",
                )
            )
        # Keep only non-blank rows (every cell, including any overflow, is
        # considered): the metadata is per-submission, so exactly one is
        # expected. A trailing blank line is tolerated (ignored).
        rows = [r for r in reader if any(c.strip() for c in r)]
        if len(rows) != 1:
            raise ValueError(
                "metadata file must have exactly one non-blank data row "
                "(it is per-submission), found %d" % len(rows)
            )
        (row,) = rows
        if len(row) != len(header):
            raise ValueError(
                "metadata data row has %d cells, header has %d — check for an "
                "unquoted comma inside a value, or a missing/extra field"
                % (len(row), len(header))
            )
        provider = row[norm.index("provider_code")].strip()
        if not provider:
            raise ValueError(
                "metadata provider_code is blank — it is required to name the output"
            )
    return provider


def run(args):
    in_path = Path(args.input).expanduser()
    if not in_path.is_file():
        raise FileNotFoundError("Input CSV not found: %s" % in_path)
    # The metadata is paired with the extract by name — <stem>_metadata.csv
    # beside it — not a separate flag. Be explicit about the expected name so a
    # mis-named or missing file is easy to fix.
    meta_path = in_path.with_name(in_path.stem + METADATA_SUFFIX)
    if not meta_path.is_file():
        raise FileNotFoundError(
            "metadata file not found: expected %s beside the extract %s"
            " (name it <extract stem>_metadata.csv)"
            % (meta_path.name, in_path.name)
        )
    # Fail on bad preconditions BEFORE the expensive stages, not after them.
    # The output file is named from the metadata's (submitter's) provider_code,
    # not the extract rows — validating the metadata here also aborts early on a
    # bad/empty/blank-provider metadata file.
    now = datetime.now(timezone.utc)
    provider = read_metadata(meta_path)
    output_name = default_output_name(provider, now)
    metadata_name = default_metadata_name(output_name)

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

    # Copy the metadata verbatim into the run folder so it is signed and
    # shipped in the SAME bundle as the extract. shutil.copyfile copies the
    # bytes unchanged — never pseudonymised, never re-serialised, so the shipped
    # file is byte-for-byte identical to what the lab supplied.
    out_metadata = run_dir / metadata_name
    shutil.copyfile(meta_path, out_metadata)
    log.info("Copied metadata verbatim %s -> %s", meta_path, out_metadata)

    # Stage 3: the SDE-supplied manifest/signing step.
    passphrase = env.key_passphrase()
    log.info("Building signed manifest bundle via %s", script)
    to_copy = manifest_bundle.build_bundle(
        run_dir,
        private_key,
        passphrase=passphrase,
        script_path=script,
        expected_files=[output_name, metadata_name],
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
        metadata_name=metadata_name,
    )
    return 0


def _summary(
    stats, bundled, to_copy, lookup_db, lookup_rows, lookup_refreshed, metadata_name
):
    log.info(
        "\n".join(
            [
                "",
                "===== tissue extract preparation summary =====",
                "metadata file    : %s (copied verbatim)" % metadata_name,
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
