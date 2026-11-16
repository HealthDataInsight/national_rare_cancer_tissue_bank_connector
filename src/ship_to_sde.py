#!/usr/bin/env python3
"""Deliver a prepared bundle to the EE-SDE by SFTP (step 2 of 2).

Run ``prepare_extract_for_sde.py`` first: it leaves the signed bundle in its run
folder, ``out/<UTC stamp>/TO_COPY/``. Inspect it, and when satisfied run
this to upload it — the NEWEST prepared run is shipped. Nothing is prepared
or modified here; this step only delivers.

Upload rules the SDE imposes: key-pair auth, atomic upload (temp name then
rename), and ``Manifest.csv`` LAST — the SDE validates on its arrival. The
server's identity key (the SSH "host key") must already be in your
known_hosts — add the line the SDE gave you at onboarding to
``~/.ssh/known_hosts``; an unrecognised key aborts the upload.

Secrets come from the environment or the .env file (see .env.example):
  SDE_PRIVATE_KEY     PEM private key, same one used for signing (required)
  SDE_KEY_PASSPHRASE  the key's passphrase ("" if the key has none)

Example:
  python src/ship_to_sde.py --sftp-host provider.sftp.eoe-sde.uk \
    --sftp-user org-project
"""
import argparse
import logging
import sys

import env
import manifest_bundle
import sftp_deliver

PRIVATE_KEY_ENV_VAR = env.PRIVATE_KEY_ENV_VAR
PASSPHRASE_ENV_VAR = env.PASSPHRASE_ENV_VAR


def newest_bundle_dir():
    """The newest run's ``TO_COPY/`` under out/, or None.

    Run folders are UTC timestamps, so lexicographic order is time order.
    When several prepared runs exist, the choice is announced with what is
    being passed over, so shipping an unexpected newer run (e.g. a
    colleague's on a shared machine) cannot happen silently.
    """
    if not env.OUT_DIR.is_dir():
        return None
    runs = sorted(d for d in env.OUT_DIR.iterdir()
                  if d.is_dir() and (d / "TO_COPY").is_dir())
    if not runs:
        return None
    if len(runs) > 1:
        log.warning(
            "%d prepared runs under %s; shipping the NEWEST (%s), not %s —"
            " if you meant an earlier run, delete the newer folder(s) and"
            " re-run", len(runs), env.OUT_DIR, runs[-1].name,
            ", ".join(d.name for d in runs[:-1]))
    return runs[-1] / "TO_COPY"


# Where files land on the SDE's SFTP server: the provider's account opens
# directly in its designated landing zone, so upload right there ("." = the
# session's starting directory).
REMOTE_DIR = "."
log = logging.getLogger("ship_to_sde")


def parse_args(argv=None):
    p = argparse.ArgumentParser(
        description="Upload the prepared out/TO_COPY bundle to the"
                    " EE-SDE (step 2 of 2; run prepare_extract_for_sde.py first).",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("--sftp-host", required=True, help="SDE SFTP host.")
    p.add_argument("--sftp-user", required=True, help="SDE SFTP user.")
    p.add_argument("--sftp-port", type=int, default=22, help="SDE SFTP port.")
    p.add_argument("-v", "--verbose", action="store_true", help="Debug logging.")
    return p.parse_args(argv)


def run(args):
    # Fail on bad preconditions BEFORE opening any connection.
    to_copy = newest_bundle_dir()
    if to_copy is None:
        raise FileNotFoundError(
            "nothing to ship: no prepared run under %s — run"
            " 'python src/prepare_extract_for_sde.py --input <extract.csv>' first"
            % env.OUT_DIR)
    if not any(to_copy.iterdir()):
        raise FileNotFoundError(
            "nothing to ship: the newest prepared run (%s) has an empty"
            " TO_COPY — its preparation did not finish; delete that folder"
            " (an earlier run, if any, then becomes the newest) or re-run"
            " prepare_extract_for_sde.py" % to_copy.parent.name)
    manifest = to_copy / "Manifest.csv"
    if not manifest.is_file():
        raise FileNotFoundError(
            "no Manifest.csv in %s — the bundle is incomplete; re-run"
            " prepare_extract_for_sde.py" % to_copy)
    # Only ship what the signed manifest covers: the SDE ignores (then
    # deletes) unlisted files, and a file added to TO_COPY/ after preparation
    # was never vetted. Exact two-way match or nothing goes.
    listed = sorted(manifest_bundle.read_manifest_names(manifest))
    files = sorted(p.name for p in to_copy.iterdir()
                   if p.is_file() and p.name != "Manifest.csv")
    if files != listed:
        unlisted = sorted(set(files) - set(listed))
        absent = sorted(set(listed) - set(files))
        raise RuntimeError(
            "bundle does not match its signed Manifest.csv (not in manifest:"
            " %s; listed but missing: %s) — re-run prepare_extract_for_sde.py instead"
            " of changing %s by hand"
            % (", ".join(unlisted) or "(none)",
               ", ".join(absent) or "(none)", to_copy))

    private_key = env.private_key_path()
    if not private_key.is_file():
        raise FileNotFoundError("Private key not found: %s" % private_key)
    passphrase = env.key_passphrase()

    log.info("Shipping %s: %s", to_copy,
             ", ".join(files + ["Manifest.csv"]))
    log.info("Delivering to %s@%s (landing directory)", args.sftp_user,
             args.sftp_host)
    delivered = sftp_deliver.deliver(
        to_copy, host=args.sftp_host, username=args.sftp_user,
        private_key=private_key, remote_dir=REMOTE_DIR,
        passphrase=passphrase or None, port=args.sftp_port,
        log=lambda m: log.info("  %s", m))

    log.info("\n".join([
        "", "===== SDE delivery summary =====",
        "files delivered : %s" % (", ".join(delivered) or "(none)"),
        "destination     : %s@%s (landing directory)" % (args.sftp_user,
                                                         args.sftp_host),
        "================================",
    ]))
    return 0


def main(argv=None):
    env.load_dotenv()
    args = parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s")
    try:
        return run(args)
    except Exception as exc:  # surface a clean message, not a traceback
        log.error("%s", exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
