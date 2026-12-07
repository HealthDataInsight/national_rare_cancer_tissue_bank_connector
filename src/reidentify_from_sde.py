#!/usr/bin/env python3
"""Command-line step: re-identify an SDE sample request (inbound).

The inbound counterpart to the outbound commands ``prepare_extract_for_sde.py``
and ``ship_to_sde.py``. This file is the runnable *command*; the CSV transform it
drives — the column re-identification and the error-file contract — lives in
``reidentify.py`` and is documented there.

Workflow: drop the SDE's request CSV (a ``pseudo_sample_id`` column holding a
comma-separated list of pseudonyms) into ``from_sde/`` and run

  python src/reidentify_from_sde.py --input request.csv

reading ``from_sde/request.csv`` and writing ``from_sde/request_reidentified.csv``
beside it. A bare or relative ``--input`` is taken under ``from_sde/``; an
absolute path is used as-is and its copy is written next to it.

What this command adds around the transform:
  * Finds the lab-side lookup table (``TISSUE_BANK_LOOKUP_DB`` or, by default,
    ``db/sample_lookup.sqlite``) and opens it read-only.
  * Refuses an input under ``to_sde/``: the re-identified copy holds PLAIN sample
    ids, and everything under that directory is bundled and shipped to the SDE.
  * When any ``pseudo_sample_id`` cannot be re-identified, writes a companion
    ``<input stem>_errors.csv`` and prints a loud banner pointing the operator to
    it. The run still exits 0 (the output is produced); a fully re-identified run
    writes no error file and clears any stale one.

Configuration (as for the outbound steps) comes from the environment or the
repo-root .env:
  TISSUE_BANK_LOOKUP_DB    lookup DB location (default: db/sample_lookup.sqlite)
"""

import argparse
import logging
import os
import sys
from pathlib import Path

import env
import lookup
import reidentify

log = logging.getLogger("reidentify_from_sde")


def parse_args(argv=None):
    p = argparse.ArgumentParser(
        description="Re-identify an SDE sample-request CSV back to plain sample "
        "ids via the lab-side lookup table (inbound mirror of "
        "prepare_extract_for_sde.py).",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument(
        "--input",
        required=True,
        help="SDE sample-request CSV (has a pseudo_sample_id column of"
        " comma-separated pseudonyms). A bare name or relative path is taken"
        " under from_sde/; an absolute path is used as-is.",
    )
    p.add_argument("-v", "--verbose", action="store_true", help="Debug logging.")
    return p.parse_args(argv)


def resolve_input(value):
    """Resolve the request path: a bare/relative name under from_sde/, else as-is."""
    p = Path(value).expanduser()
    return p if p.is_absolute() else env.FROM_SDE_DIR / p


def output_name(in_path):
    """Re-identified file name: the input stem + ``_reidentified.csv``."""
    return "%s_reidentified.csv" % in_path.stem


def errors_name(in_path):
    """Error file name: the input stem + ``_errors.csv``."""
    return "%s_errors.csv" % in_path.stem


def run(args):
    in_path = resolve_input(args.input)
    if not in_path.is_file():
        raise FileNotFoundError("Input CSV not found: %s" % in_path)

    # The re-identified copy (plain sample ids) is written beside the input;
    # refuse an input under to_sde/, whose contents are shipped to the SDE.
    out_dir = in_path.parent
    out_resolved = out_dir.resolve()
    if env.TO_SDE_DIR.resolve() in (out_resolved, *out_resolved.parents):
        raise ValueError(
            "input must not be inside %s: its re-identified copy holds plain "
            "sample ids and everything under that directory is shipped to the "
            "SDE — put the request file in %s instead"
            % (env.TO_SDE_DIR, env.FROM_SDE_DIR)
        )

    lookup_db = lookup.db_path()
    if not lookup_db.is_file():
        raise FileNotFoundError(
            "lookup DB not found: %s — run prepare_extract_for_sde.py to build it,"
            " or point %s at the right file" % (lookup_db, lookup.DB_ENV_VAR)
        )

    out_csv = out_dir / output_name(in_path)
    errors_csv = out_dir / errors_name(in_path)
    # transform is all-or-nothing: on success it writes/replaces both files
    # (clearing a stale error file on a clean run); on failure it leaves the
    # previous pair untouched.

    log.info("Re-identifying %s -> %s (lookup: %s)", in_path, out_csv, lookup_db)
    with lookup.open_lookup_reader(lookup_db) as reader:
        stats = reidentify.transform(in_path, out_csv, reader, errors_path=errors_csv)

    log.info(
        "read %d rows, re-identified %d of %d pseudo_sample_ids (%d not re-identified)",
        stats.rows,
        stats.reidentified,
        stats.pseudo_sample_ids,
        stats.not_reidentified,
    )
    _summary(stats, out_csv, lookup_db, errors_csv if stats.not_reidentified else None)
    if stats.not_reidentified:
        _alert(stats, errors_csv)
    return 0


def _summary(stats, out_csv, lookup_db, errors_csv):
    lines = [
        "",
        "===== sample re-identification summary =====",
        "rows read / written       : %d" % stats.rows,
        "pseudo_sample_ids         : %d" % stats.pseudo_sample_ids,
        "  - re-identified         : %d" % stats.reidentified,
        "  - not re-identified     : %d" % stats.not_reidentified,
        "rows with errors          : %d" % stats.rows_with_errors,
        "rows with no pseudo_sample_ids: %d" % stats.rows_without_ids,
        "lookup table              : %s" % lookup_db,
        "output written            : %s" % out_csv,
    ]
    if errors_csv is not None:
        lines.append("error file written        : %s" % errors_csv)
    lines.append("============================================")
    log.info("\n".join(lines))


def _enable_windows_ansi():
    """Enable Virtual Terminal Processing on the Windows console; True if enabled.

    Without it, older cmd.exe prints the raw escape codes. Stdlib ``ctypes``;
    called only on Windows.
    """
    try:
        import ctypes

        kernel32 = getattr(ctypes, "windll").kernel32  # windll exists on Windows only
        enable_vt = 0x0004  # ENABLE_VIRTUAL_TERMINAL_PROCESSING
        enabled = False
        for handle_id in (-11, -12):  # STD_OUTPUT_HANDLE, STD_ERROR_HANDLE
            handle = kernel32.GetStdHandle(handle_id)
            mode = ctypes.c_uint32()
            got = kernel32.GetConsoleMode(handle, ctypes.byref(mode))
            if got and kernel32.SetConsoleMode(handle, mode.value | enable_vt):
                enabled = True
        return enabled
    except Exception:
        return False


def _supports_ansi(stream):
    """Whether to emit ANSI colour to ``stream``: only to a real terminal.

    Honours NO_COLOR, skips non-terminals (files/pipes), and on Windows enables
    the console's ANSI support first.
    """
    if os.environ.get("NO_COLOR"):
        return False
    if not (hasattr(stream, "isatty") and stream.isatty()):
        return False
    if sys.platform == "win32":
        return _enable_windows_ansi()
    return True


def _alert(stats, errors_csv, stream=None):
    """Print the error-file banner to ``stream`` (default stderr).

    Coloured on a terminal, and pure ASCII so it is safe on a legacy Windows
    console.
    """
    stream = stream or sys.stderr
    colour = _supports_ansi(stream)
    red = "\033[1;97;41m" if colour else ""  # bold white on red
    green = "\033[1;92m" if colour else ""  # bold green
    yellow = "\033[1;93m" if colour else ""  # bold yellow
    off = "\033[0m" if colour else ""
    bar = "*" * 68

    def pad(s):
        return "**  " + s + " " * max(0, len(bar) - len(s) - 6) + "**"

    counts = "%d of %d pseudo_sample_id(s), across %d request row(s)," % (
        stats.not_reidentified,
        stats.pseudo_sample_ids,
        stats.rows_with_errors,
    )
    banner = "\n".join(
        [
            "",
            red + bar + off,
            red + pad("ATTENTION: PROBLEM WITH THIS REQUEST") + off,
            red + pad("") + off,
            red + pad(counts) + off,
            red + pad("could NOT be re-identified to a sample id.") + off,
            red + pad("") + off,
            red + pad("An ERROR FILE containing the affected pseudo sample Ids") + off,
            red + pad("has been generated. Kindly review it before actioning") + off,
            red + pad("this request.") + off,
            red + pad("") + off,
            red + bar + off,
            yellow + "   >>> " + green + str(errors_csv) + yellow + " <<<" + off,
            "",
        ]
    )
    print(banner, file=stream, flush=True)


def main(argv=None):
    return env.run_cli(parse_args, run, log, argv)


if __name__ == "__main__":
    sys.exit(main())
