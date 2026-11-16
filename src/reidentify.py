#!/usr/bin/env python3
"""Universal re-identifier: pseudo-sample applications -> identifiable samples.

The inbound half of the pipeline. When researchers request samples from the SDE
catalogue, the lab receives a "sample applications" file that identifies each
wanted sample only by its ``pseudo_sample_id`` (the raw sample id never left the
lab). This tool looks each pseudonym up in the lab-side lookup DB and writes an
"identifiable sample applications" file that adds the real ``sample_id`` so
the lab can pull the physical sample.

It is the mirror of the outbound ``tissue_to_sde.py`` and reads the SAME lookup
DB that pipeline wrote. Host-agnostic: stdlib only; SQLite lookup by default.

The input CSV must have a header with a pseudonym column (default
``pseudo_sample_id``); every other column is passed through unchanged, with the
resolved columns appended. Unmatched pseudonyms are kept (so nothing is silently
dropped), flagged in a ``match`` column, and tallied.

The output holds PLAIN sample ids, so writing it inside ``out/`` is refused
(files there are shipped to the SDE).

Example:
  python src/reidentify.py --input applications.csv --output identifiable.csv
"""
import argparse
import csv
import logging
import sys
from dataclasses import dataclass
from pathlib import Path

import env
import lookup

DEFAULT_PSEUDO_COLUMN = "pseudo_sample_id"
# Columns the tool appends to each input row.
RESOLVED_COLUMNS = ["sample_id", "match"]

log = logging.getLogger("reidentify")


@dataclass
class ReidStats:
    read: int = 0       # application rows read
    matched: int = 0    # pseudonyms resolved to a sample
    unmatched: int = 0  # pseudonyms not found in the lookup


def reidentify(in_path, out_path, reader, pseudo_column=DEFAULT_PSEUDO_COLUMN):
    """Resolve every row of the applications CSV via ``reader``.

    ``reader`` is an open lookup reader (see :func:`lookup.open_lookup_reader`).
    Returns a :class:`ReidStats`.
    """
    stats = ReidStats()
    # utf-8-sig: a BOM on a downloaded file would otherwise hide inside the
    # first fieldname and break the pseudonym-column check.
    with open(in_path, newline="", encoding="utf-8-sig") as fin, \
            open(out_path, "w", newline="", encoding="utf-8") as fout:
        reader_csv = csv.DictReader(fin)
        if reader_csv.fieldnames is None:
            raise ValueError("applications file is empty (no header)")
        # Locate the pseudonym column by NAME, tolerating case/whitespace
        # differences in the header spelling (same contract as the transform).
        wanted = pseudo_column.strip().lower()
        hits = [c for c in reader_csv.fieldnames
                if (c or "").strip().lower() == wanted]
        if not hits:
            raise ValueError(
                "pseudonym column %r not found; header has: %s"
                % (pseudo_column, ", ".join(reader_csv.fieldnames)))
        if len(hits) > 1:
            raise ValueError(
                "pseudonym column %r appears %d times in the header — ambiguous"
                % (pseudo_column, len(hits)))
        pseudo_key = hits[0]  # the column as actually spelled in the file
        # The resolved columns are appended; if the input already carries a
        # column with one of those names, overwriting it would mix the file's
        # values with ours indistinguishably — refuse rather than guess.
        taken = {(c or "").strip().lower() for c in reader_csv.fieldnames}
        clash = [c for c in RESOLVED_COLUMNS if c in taken]
        if clash:
            raise ValueError(
                "applications file already has column(s) %s, which "
                "re-identification would write — rename them in the input first"
                % ", ".join(repr(c) for c in clash))
        out_fields = list(reader_csv.fieldnames) + RESOLVED_COLUMNS
        writer = csv.DictWriter(fout, fieldnames=out_fields)
        writer.writeheader()
        for row in reader_csv:
            stats.read += 1
            # A malformed row with MORE cells than the header lands its extras
            # under DictReader's None restkey, which DictWriter would refuse.
            # Keep the row (never abort the run), drop the overflow, and say so.
            extras = row.pop(None, None)
            if extras is not None:
                log.warning("row %d has %d extra field(s) beyond the header "
                            "- ignored: %r", stats.read, len(extras), extras)
            # Stored pseudonyms are lowercase sha256 hex; lowercase the lookup
            # value so a pseudonym uppercased in transit still resolves.
            pseudo = (row.get(pseudo_key) or "").strip().lower()
            sample_id = reader.resolve(pseudo) if pseudo else None
            if sample_id is not None:
                row["sample_id"] = sample_id
                row["match"] = "matched"
                stats.matched += 1
            else:
                row["sample_id"] = ""
                row["match"] = "unmatched"
                stats.unmatched += 1
            writer.writerow(row)
    return stats


def parse_args(argv=None):
    p = argparse.ArgumentParser(
        description="Re-identify an SDE pseudo-sample applications file.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    p.add_argument("--input", required=True,
                   help="Downloaded pseudo-sample applications CSV.")
    p.add_argument("--output", required=True,
                   help="Identifiable sample applications CSV to write.")
    p.add_argument("-v", "--verbose", action="store_true", help="Debug logging.")
    return p.parse_args(argv)


def run(args):
    in_path = Path(args.input).expanduser()
    db_path = lookup.db_path()
    if not in_path.is_file():
        raise FileNotFoundError("Applications file not found: %s" % in_path)
    if not db_path.is_file():
        raise FileNotFoundError("Lookup DB not found: %s — run tissue_to_sde.py"
                                " first (it builds the lookup)" % db_path)

    out_path = Path(args.output).expanduser()
    # The identifiable copy holds PLAIN sample ids; files in out/ are swept
    # into the signed bundle and shipped, so refuse to write it there.
    if env.OUT_DIR.resolve() in out_path.resolve().parents:
        raise ValueError(
            "refusing to write %s inside %s (files there are shipped to the"
            " SDE) — keep identifiable files outside out/"
            % (out_path.name, env.OUT_DIR))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    log.info("Re-identifying %s via %s -> %s", in_path, db_path, out_path)
    with lookup.open_lookup_reader(db_path) as reader:
        stats = reidentify(in_path, out_path, reader)

    log.info("\n".join([
        "", "===== re-identification summary =====",
        "applications read: %d" % stats.read,
        "matched          : %d" % stats.matched,
        "unmatched        : %d" % stats.unmatched,
        "output           : %s" % out_path,
        "=====================================",
    ]))
    return 0


def main(argv=None):
    args = parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s")
    try:
        return run(args)
    except Exception as exc:
        log.error("%s", exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
