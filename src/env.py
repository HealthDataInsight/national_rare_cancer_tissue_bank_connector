"""Local configuration: the git-ignored .env at the repo root (see .env.example).

Holds the salts (``salts.py``), the key passphrase and the optional lookup DB
location (``lookup.py``). Real environment variables win over .env.
"""

import logging
import os
from pathlib import Path

# This file is <repo>/src/env.py. Everything local (.env, to_sde/, from_sde/,
# db/) is found relative to the repo root, wherever you run from.
REPO_ROOT = Path(__file__).resolve().parent.parent
DOTENV = REPO_ROOT / ".env"
# Where the EE-SDE-supplied manifest script lives (its README is tracked;
# the script itself is git-ignored by name).
BIN_DIR = REPO_ROOT / "bin"
# Outbound run outputs (git-ignored, created at runtime): each run writes its
# pseudonymised CSV and TO_COPY/ bundle into its own timestamped folder under
# to_sde/, ready to send to the SDE.
TO_SDE_DIR = REPO_ROOT / "to_sde"
# Inbound: where the user drops the SDE's sample-request files, and where the
# re-identifier writes each re-identified copy beside its input. Holds plain
# sample ids (git-ignored apart from from_sde/.keep).
FROM_SDE_DIR = REPO_ROOT / "from_sde"


PRIVATE_KEY_ENV_VAR = "SDE_PRIVATE_KEY"
KEY_PHRASE_ENV_VAR = "SDE_KEY_PASSPHRASE"


def private_key_path():
    """The PEM key path from SDE_PRIVATE_KEY (.env or environment).

    A relative path is relative to the repo root, like the other paths in
    .env. Existence is checked where the key is used (signing / SFTP).
    """
    load_dotenv()
    value = os.environ.get(PRIVATE_KEY_ENV_VAR)
    if not value:
        raise ValueError(
            "%s is not set: put it in .env (see .env.example)" % PRIVATE_KEY_ENV_VAR
        )
    return REPO_ROOT / Path(value).expanduser()


def key_passphrase():
    """The key's passphrase from SDE_KEY_PASSPHRASE ("" = unencrypted key)."""
    load_dotenv()
    return os.environ.get(KEY_PHRASE_ENV_VAR, "")


_LOADED = False


def load_dotenv(path=None):
    """Copy KEY=VALUE lines from .env into os.environ; real env vars win.

    A missing file is fine (everything may already be in the environment).
    The default .env is read once per process (values can't change mid-run
    anyway, since existing environment entries always win); an explicit
    ``path`` is always read, for the tests.
    """
    global _LOADED
    if path is None:
        if _LOADED:
            return
        _LOADED = True
    # ponytail: no quoting/escapes/`export` support; use python-dotenv if .env
    # ever needs more than plain KEY=VALUE lines.
    try:
        lines = Path(path or DOTENV).read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return
    for line in lines:
        key, sep, value = line.strip().partition("=")
        if sep and key and not key.startswith("#"):
            os.environ.setdefault(key.strip(), value.strip())


def run_cli(parse_args, run, log, argv=None):
    """Shared ``main()`` for the CLIs: load .env, parse, log, run.

    Returns the exit code; any failure is logged as one clean line rather than
    a traceback.
    """
    load_dotenv()
    args = parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    try:
        return run(args)
    except Exception as exc:  # surface a clean message, not a traceback
        log.error("%s", exc)
        return 1
