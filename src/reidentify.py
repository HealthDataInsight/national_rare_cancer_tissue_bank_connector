"""Re-identification CSV transform — the core library behind the inbound step.

``transform()`` streams a sample-request CSV whose ``pseudo_sample_id`` column is a
comma-separated list of pseudonyms and re-identifies each to a plain ``sample_id``
through a lab-side lookup reader (``lookup.py``). The ``reidentify_from_sde.py``
command drives it; this module has no CLI, path or environment policy.

In the output the ``pseudo_sample_id`` column is renamed to ``sample_id`` and
holds the plain ids; every other column passes through unchanged. The output holds
PLAIN sample ids and is lab-side only — never shipped to the SDE.

Only re-identified ids reach the output: a ``pseudo_sample_id`` with no lookup
entry is dropped from its ``sample_id`` cell (an all-miss row yields an empty
cell). Given an ``errors_path``, misses go to a companion error CSV (the input
columns, ``pseudo_sample_id`` kept, only the problem rows) and are logged; the run
never aborts on a miss. A row whose cell count differs from the header is fatal.

Pure stdlib; rows are streamed, so a large request file need not fit in memory.
"""

import contextlib
import csv
import logging
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path

# Input column of comma-separated pseudonyms (matched case/space-insensitively).
INPUT_COLUMN = "pseudo_sample_id"

# Output column: the input column renamed to this (the error file keeps the
# pseudo_sample_id name).
OUTPUT_COLUMN = "sample_id"

# Separator for the sample-id list written into a cell.
_JOIN = ", "

log = logging.getLogger("reidentify")


@dataclass
class ReidentifyStats:
    rows: int = 0  # data rows read (and written — every row is kept)
    pseudo_sample_ids: int = 0  # total pseudo_sample_ids seen across all rows
    reidentified: int = 0  # pseudo_sample_ids mapped to a plain sample_id
    not_reidentified: int = 0  # pseudo_sample_ids with no lookup entry (-> error file)
    rows_with_errors: int = 0  # rows carrying at least one un-re-identified id
    rows_without_ids: int = 0  # rows whose pseudo_sample_id cell was blank


def _split_ids(value):
    """The pseudonyms in a cell: trimmed, blanks dropped, order and dupes kept."""
    out = []
    for part in (value or "").split(","):
        part = part.strip()
        if part:
            out.append(part)
    return out


def reidentify_cell(value, reader, stats):
    """Re-identify one ``pseudo_sample_id`` cell; update ``stats`` in place.

    Returns ``(new_cell, not_reidentified)``: the cell rewritten with only the
    re-identified sample ids (comma-separated), and the list of pseudonyms with no
    lookup entry. Un-re-identified ids are dropped from the cell, so an all-miss
    cell comes back empty.
    """
    pseudonyms = _split_ids(value)
    if not pseudonyms:
        stats.rows_without_ids += 1
        return "", []
    sample_ids = []
    not_reidentified = []
    for pseudo in pseudonyms:
        stats.pseudo_sample_ids += 1
        sample_id = reader.resolve(pseudo)
        if sample_id is None:
            stats.not_reidentified += 1
            not_reidentified.append(pseudo)
        else:
            stats.reidentified += 1
            sample_ids.append(sample_id)
    if not_reidentified:
        stats.rows_with_errors += 1
    return _JOIN.join(sample_ids), not_reidentified


def transform(in_path, out_path, reader, errors_path=None):
    """Re-identify the request CSV at ``in_path`` to ``out_path``.

    ``reader`` is an open lookup reader (``lookup.open_lookup_reader``) that
    re-identifies a ``pseudo_sample_id`` to its plain ``sample_id``. Every input
    column is preserved in its original order, except the ``pseudo_sample_id``
    column, which is renamed to ``sample_id`` and holds the re-identified plain
    ids. Returns a :class:`ReidentifyStats`.

    If ``errors_path`` is given and any id fails to re-identify, a companion error
    CSV is written there: the input columns (``pseudo_sample_id`` kept), only the
    rows that had a miss, with ``pseudo_sample_id`` narrowed to that row's
    un-re-identified pseudonyms. A clean run writes no error file and removes any
    stale one at ``errors_path``.

    Columns are read by name, so order does not matter, but the header must carry a
    ``pseudo_sample_id`` column, no unnamed column, and no existing ``sample_id``
    column (the rename would collide). A row whose cell count differs from the
    header aborts with a ``ValueError``.

    All-or-nothing: both files are written to temp files beside their targets and
    moved into place only after the whole input is read; an aborted run leaves
    ``out_path`` and ``errors_path`` unchanged.
    """
    out_path = Path(out_path)
    errors_path = Path(errors_path) if errors_path is not None else None
    tmp_out = _temp_beside(out_path)
    tmp_err = _temp_beside(errors_path) if errors_path is not None else None
    try:
        stats, wrote_errors = _stream(in_path, tmp_out, reader, tmp_err)
    except BaseException:
        for tmp in (tmp_out, tmp_err):
            if tmp is not None:
                tmp.unlink(missing_ok=True)
        raise
    os.replace(tmp_out, out_path)
    if errors_path is not None and tmp_err is not None:
        if wrote_errors:
            os.replace(tmp_err, errors_path)
        else:
            tmp_err.unlink(missing_ok=True)
            errors_path.unlink(missing_ok=True)  # stale file from an earlier run
    return stats


def _temp_beside(path):
    """A fresh, closed, private (0600) temp file beside ``path`` (dot-prefixed).

    In ``path``'s own directory so the final ``os.replace`` is an atomic rename.
    """
    fd, name = tempfile.mkstemp(
        prefix=".%s." % path.name, suffix=".tmp", dir=path.parent
    )
    os.close(fd)
    return Path(name)


def _stream(in_path, out_path, reader, errors_path):
    """Do the streaming re-identification for :func:`transform`.

    Writes ``out_path`` and, only on the first un-re-identified id,
    ``errors_path`` (when given). Returns ``(stats, wrote_errors)``.
    """
    stats = ReidentifyStats()
    # utf-8-sig strips a leading UTF-8 BOM (Excel) so the header still matches.
    with contextlib.ExitStack() as stack:
        fin = stack.enter_context(open(in_path, newline="", encoding="utf-8-sig"))
        fout = stack.enter_context(open(out_path, "w", newline="", encoding="utf-8"))
        # restval=None flags a short row (missing cell); restkey collects a long
        # row's overflow — both mean a cell/column mismatch.
        extra = "__extra_cells__"
        dict_reader = csv.DictReader(fin, restval=None, restkey=extra)
        fieldnames = dict_reader.fieldnames
        if fieldnames is None:
            raise ValueError(
                "input file is empty — expected a header with a %r column"
                % INPUT_COLUMN
            )
        if any((c or "").strip() == "" for c in fieldnames):
            raise ValueError(
                "input header has an unnamed column — cannot map its data safely "
                "(header: %s)" % ", ".join(repr(c) for c in fieldnames)
            )
        matches = [c for c in fieldnames if (c or "").strip().lower() == INPUT_COLUMN]
        if not matches:
            raise ValueError(
                "no %r column in the input header (header has: %s)"
                % (INPUT_COLUMN, ", ".join(fieldnames))
            )
        if len(matches) > 1:
            raise ValueError(
                "more than one %r column in the input header" % INPUT_COLUMN
            )
        input_col = matches[0]

        # Rename pseudo_sample_id -> sample_id in the output header; reject if the
        # input already has a sample_id column (the names would collide).
        out_fieldnames = [OUTPUT_COLUMN if c == input_col else c for c in fieldnames]
        if len(set(out_fieldnames)) != len(out_fieldnames):
            raise ValueError(
                "input already has a %r column, so renaming %r to it in the output "
                "would collide — rename the existing column first"
                % (OUTPUT_COLUMN, input_col)
            )

        writer = csv.DictWriter(fout, fieldnames=out_fieldnames, extrasaction="raise")
        writer.writeheader()

        # Error CSV: opened lazily on the first miss (a clean run makes none),
        # keeping the input columns. On the ExitStack to close with the rest.
        error_writer = None

        def error_writer_for():
            nonlocal error_writer
            if error_writer is None and errors_path is not None:
                ferr = stack.enter_context(
                    open(errors_path, "w", newline="", encoding="utf-8")
                )
                error_writer = csv.DictWriter(
                    ferr, fieldnames=fieldnames, extrasaction="raise"
                )
                error_writer.writeheader()
            return error_writer

        for line_no, row in enumerate(dict_reader, start=1):
            if row.get(extra) is not None or any(
                row.get(c) is None for c in fieldnames
            ):
                raise ValueError(
                    "row %d has a different number of fields than the header "
                    "(%d columns) — if %r holds a comma-separated list, that cell "
                    "must be quoted in the CSV"
                    % (line_no, len(fieldnames), INPUT_COLUMN)
                )
            stats.rows += 1
            new_cell, not_reidentified = reidentify_cell(row[input_col], reader, stats)
            for pseudo in not_reidentified:
                log.warning(
                    "row %d: no lookup entry for pseudo_sample_id %s - omitted "
                    "from the re-identified file; recorded in the error file",
                    line_no,
                    pseudo,
                )
            # Error row: original columns, pseudo_sample_id narrowed to this row's
            # un-re-identified ids.
            if not_reidentified:
                ew = error_writer_for()
                if ew is not None:
                    error_row = dict(row)
                    error_row[input_col] = _JOIN.join(not_reidentified)
                    ew.writerow(error_row)
            # Main row: pseudo_sample_id -> sample_id, holding the re-identified ids.
            out_row = dict(row)
            del out_row[input_col]
            out_row[OUTPUT_COLUMN] = new_cell
            writer.writerow(out_row)
    return stats, error_writer is not None
