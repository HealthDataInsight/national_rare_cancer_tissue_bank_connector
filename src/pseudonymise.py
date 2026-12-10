"""Pseudonymise a tissue-bank extract into the form shipped to the EE-SDE.

Pure stdlib. The SRI pseudonym is a Python implementation of the
``ndr_pseudonymise`` recipe, which the other extracts also use — the SDE links
tissue samples to their other records by equality of these pseudonyms, without
ever seeing a raw identifier:

    pseudo_sri       = sha256_hex("servicereportidentifier_" + sri + sri_salt)
    pseudo_sample_id = sha256_hex("sampleid_" + sample_id + tissue_bank_salt)

- ``pseudo_sri`` is the linkage key: linkage only works because every extract
  derives it with the identical prefix, concatenation and salt.
- ``pseudo_sample_id`` is an internal per-sample key (our own format): it
  pseudonymises the ``sample_id`` ALONE (the SRI is not mixed in). The plain
  ``sample_id`` -> ``pseudo_sample_id`` mapping is captured in a lab-side lookup
  table (see ``lookup.py``) so a lab can resolve a catalogue sample back.
- The SRI is hashed as-is: NO trimming or normalisation — any cleaning would
  change the hash and break linkage.
- A row is only shipped if its three required identifier fields -
  ``service_report_identifier``, ``sri_provider_code`` and ``sample_id`` - are all
  present. Any row missing one can't be linked/keyed cleanly -> skip it and
  tally, never abort.

The two pseudonyms use SEPARATE salts; see ``salts.py``.
"""

import csv
import hashlib
from dataclasses import dataclass

INPUT_HEADER = [
    "service_report_identifier",
    "sri_provider_code",
    "sample_collection_year",
    "sample_id",
    "anatomical_site",
    "ffpe_frozen",
    "specimen_type",
]
OUTPUT_HEADER = [
    "pseudo_sri",
    "pseudo_sample_id",
    "sri_provider_code",
    "sample_collection_year",
    "anatomical_site",
    "ffpe_frozen",
    "specimen_type",
]

# Hash prefix for the per-sample key. Internal to the tissue extract (unlike
# the SRI prefix, which every extract shares for linkage), but once sample ids
# are written to the lookup table it must stay stable, or existing
# pseudo_sample_id values stop resolving.
SAMPLE_ID_PREFIX = "sampleid_"


def pseudonymise_sri(sri, salt):
    """Linkage key: the SRI pseudonym every extract derives identically."""
    return hashlib.sha256(
        ("servicereportidentifier_" + sri + salt).encode("utf-8")
    ).hexdigest()


def pseudonymise_sample_id(sample_id, salt):
    """Internal per-sample key: pseudonymises the sample_id alone (no SRI)."""
    return hashlib.sha256(
        (SAMPLE_ID_PREFIX + sample_id + salt).encode("utf-8")
    ).hexdigest()


# The identifier fields every shipped row must carry. A row missing any of
# these can't be linked (SRI), keyed per sample (sample_id) or attributed to a
# provider, so it is skipped rather than shipped.
REQUIRED_FIELDS = ("service_report_identifier", "sri_provider_code", "sample_id")


@dataclass
class TransformStats:
    read: int = 0  # non-blank data rows seen
    sent: int = 0  # rows written to the output
    skipped: int = 0  # rows dropped for a missing required field (unique rows)
    # Per-field tallies of WHY rows were skipped. A row missing more than one
    # required field increments each relevant counter, so these can sum to more
    # than `skipped`.
    skipped_missing_sri: int = 0
    skipped_missing_sri_provider: int = 0
    skipped_missing_sample_id: int = 0
    # Rows whose physical cell count differs from the header's column count.
    # We read fields by column NAME, but a CSV data row carries no names — the
    # parser pairs each row's cells with the header's names in order. A missing
    # or extra cell therefore pairs every later value with the wrong name,
    # which could put a raw identifier in a pass-through field. Never shipped.
    skipped_malformed: int = 0


def transform(in_path, out_path, sri_salt, tissue_bank_salt, lookup_sink=None):
    """Stream the extract CSV at ``in_path`` to the pseudonymised ``out_path``.

    Drops the raw ``service_report_identifier`` and ``sample_id`` columns;
    passes the other five through unchanged. Rows are streamed (the ``csv``
    module handles quoting), so a whole-population extract never has to fit in
    memory. Returns a :class:`TransformStats`.

    Values are read BY COLUMN NAME (``csv.DictReader``), so column order does
    not matter — but the input MUST have a header carrying exactly the expected
    columns: the names are the only proof we are reading the right data, and a
    column we don't know is never passed through. A missing header, or missing/
    unexpected/unnamed columns, abort with a ValueError. A data row whose cell
    count differs from the header (cells would shift across columns) is skipped
    and tallied, never shipped.

    If ``lookup_sink`` is given, each shipped row's plain ``sample_id`` and
    ``pseudo_sample_id`` are handed to it (via ``sink.add(...)``) so a lab-side
    lookup table can be built. Skipped rows are
    never recorded. The sink is NOT shipped to the SDE — it holds plain sample
    ids and must stay lab-side.
    """
    stats = TransformStats()
    # utf-8-sig: transparently strips a leading UTF-8 BOM (Excel's "CSV UTF-8"),
    # which str.strip() would NOT remove and which would defeat header detection.
    with (
        open(in_path, newline="", encoding="utf-8-sig") as fin,
        open(out_path, "w", newline="", encoding="utf-8") as fout,
    ):
        # Read by COLUMN NAME, not position: order-independent, and an unknown
        # column can never be passed through because only the seven named
        # fields are ever read. restval=None marks a SHORT row (a named field
        # with no cell) and restkey collects a LONG row's overflow — both mean
        # the row's cells no longer line up with the columns.
        extra = "__extra_cells__"
        reader = csv.DictReader(fin, restval=None, restkey=extra)
        writer = csv.writer(fout)
        if reader.fieldnames is None:
            raise ValueError(
                "input file is empty — expected the header: %s" % ",".join(INPUT_HEADER)
            )
        # The header must carry exactly the expected columns (any order): the
        # names are the only proof we are reading the right data. An unnamed
        # (empty) header cell is rejected too — data under it could only be
        # dropped silently, and silence is how identifiers go astray.
        norm = [(c or "").strip().lower() for c in reader.fieldnames]
        if sorted(norm) != sorted(INPUT_HEADER):
            missing = sorted(set(INPUT_HEADER) - set(norm))
            unexpected = sorted(
                n if n else "(unnamed)" for n in set(norm) - set(INPUT_HEADER)
            )
            raise ValueError(
                "missing or unexpected input header:\n"
                "  expected columns: %s\n  missing: %s\n  unexpected: %s"
                % (
                    ",".join(INPUT_HEADER),
                    ", ".join(missing) or "(none)",
                    ", ".join(unexpected) or "(none)",
                )
            )
        # Map each expected name to the fieldname as actually spelled in the
        # file, so values survive case/whitespace differences in the header.
        key = {(c or "").strip().lower(): c for c in reader.fieldnames}
        writer.writerow(OUTPUT_HEADER)
        for row in reader:
            # Width check: a data row carries no names, so a missing or extra
            # cell pairs later values with the wrong column names — trusting it
            # could ship a raw identifier in a pass-through field.
            if row.get(extra) is not None or any(
                row.get(key[n]) is None for n in INPUT_HEADER
            ):
                stats.read += 1
                stats.skipped_malformed += 1
                continue
            vals = {n: row[key[n]] for n in INPUT_HEADER}
            # Skip blank separator lines.
            if all((v or "").strip() == "" for v in vals.values()):
                continue
            stats.read += 1
            sri = vals["service_report_identifier"]
            sri_provider = vals["sri_provider_code"]
            year = vals["sample_collection_year"]
            sample_id = vals["sample_id"]
            site = vals["anatomical_site"]
            ffpe = vals["ffpe_frozen"]
            specimen = vals["specimen_type"]
            # Validation gate: require all three identifier fields. Record once
            # in `skipped`, and note each missing field for the run summary.
            missing = False
            if (sri or "").strip() == "":
                stats.skipped_missing_sri += 1
                missing = True
            if (sri_provider or "").strip() == "":
                stats.skipped_missing_sri_provider += 1
                missing = True
            if (sample_id or "").strip() == "":
                stats.skipped_missing_sample_id += 1
                missing = True
            if missing:
                stats.skipped += 1
                continue
            pseudo_sample_id = pseudonymise_sample_id(sample_id, tissue_bank_salt)
            # Register with the lookup BEFORE shipping the row: a conflicting
            # mapping (pseudo_sample_id already held by a different sample)
            # raises here and aborts the whole run — a shipped pseudonym the
            # lookup can't honestly resolve would mis-re-identify a physical
            # sample.
            if lookup_sink is not None:
                lookup_sink.add(sample_id, pseudo_sample_id)
            writer.writerow(
                [
                    pseudonymise_sri(sri, sri_salt),
                    pseudo_sample_id,
                    sri_provider,
                    year,
                    site,
                    ffpe,
                    specimen,
                ]
            )
            stats.sent += 1
    return stats
