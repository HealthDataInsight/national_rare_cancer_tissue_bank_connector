"""Thin wrapper around the EE-SDE-supplied manifest signing script.

The script is NOT part of this repository: the SDE supplies its code at
onboarding, and the data provider saves it as ``create_manifest.sh`` (bash)
or ``create_manifest.ps1`` (PowerShell) in ``bin/`` (the script file is
git-ignored by name). It is reused
as-is for the gzip + RSA-PSS sign + ``Manifest.csv`` step so there is ONE
manifest implementation. This module just drives it non-interactively:

- run it with ``cwd`` = a clean dataset dir holding only the file(s) to ship;
- set ``PRIVATE_KEY`` (PEM path) in the env so its key-path prompt doesn't fire;
- keep ``TO_COPY/`` absent so its "continue? (y/N)" prompt doesn't fire;
- feed the SSH key passphrase on stdin (the script's only interactive read).

The bash variant needs ``bash``, ``openssl``, ``gzip`` and ``ssh-keygen`` on
PATH; the PowerShell variant needs ``powershell``. Both need a PEM (not
OpenSSH-format) private key.
"""

import csv
import shutil
import subprocess  # nosec B404  # runs the SDE-supplied signing script only
from pathlib import Path

import env

# SDE-supplied script names: a provider saves the code they receive as ONE of
# these (per the SDE's own instructions). Discovery is by what is present, not
# by host OS (their docs let a Windows provider run the bash variant via
# git-bash/cygwin); the invocation is picked from the script's own type.
CANDIDATES = ("create_manifest.sh", "create_manifest.ps1")

REQUIRED_TOOLS = ("bash", "openssl", "gzip", "ssh-keygen")
REQUIRED_TOOLS_POWERSHELL = ("powershell",)

# The script gzips, optionally splits (>1.5GB) and signs every dataset file —
# minutes for large extracts, never hours. A hung prompt (e.g. a script
# variant reading from the console instead of stdin) must not block forever.
SCRIPT_TIMEOUT_SECONDS = 3600


def find_script(script_dir=None):
    """Return the SDE-supplied script found in ``script_dir``, or None.

    Pure query: checks the candidate names in order (default: ``bin/``) and
    returns the first present. Writes nothing.
    """
    script_dir = Path(script_dir if script_dir is not None else env.BIN_DIR)
    return next(
        (script_dir / c for c in CANDIDATES if (script_dir / c).is_file()), None
    )


def require_script():
    """The SDE-supplied script from ``bin/``; clear guidance when absent."""
    script = find_script()
    if script is None:
        raise FileNotFoundError(
            "No manifest script in %s: please add your manifest script"
            " file (%s). The EE-SDE supplies it at onboarding; it is not"
            " part of this repository." % (env.BIN_DIR, " or ".join(CANDIDATES))
        )
    return script


def read_manifest_names(manifest_path):
    """The ``file_name`` column of a ``Manifest.csv``; clear error if malformed."""
    with open(manifest_path, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        if reader.fieldnames is None or "file_name" not in reader.fieldnames:
            raise ValueError(
                "%s is not a valid SDE manifest: no file_name column"
                " (header: %s)" % (manifest_path, ", ".join(reader.fieldnames or []))
            )
        return [r["file_name"] for r in reader]


def _command_for(script_path):
    """Build the invocation from the script's own type, not the host OS."""
    if Path(script_path).suffix.lower() == ".ps1":
        return [
            "powershell",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(script_path),
        ]
    # bash explicitly: the shell script documents it fails under zsh/sh.
    return ["bash", str(script_path)]


def _required_tools_for(script_path):
    """Tools the script needs on PATH, keyed on its type."""
    if Path(script_path).suffix.lower() == ".ps1":
        return REQUIRED_TOOLS_POWERSHELL
    return REQUIRED_TOOLS


def missing_tools(script_path):
    """External tools the given script needs that are absent from PATH."""
    return [t for t in _required_tools_for(script_path) if shutil.which(t) is None]


def build_bundle(
    dataset_dir, private_key, passphrase, script_path=None, expected_files=None
):
    """Run the SDE manifest script in ``dataset_dir``; return the ``TO_COPY`` path.

    ``dataset_dir`` is the folder holding the file(s) to bundle — the SDE
    script's own term for it is ``DATASET_DIRECTORY`` ("the folder where the
    data resides"). In the pipeline this is the run's ``to_sde/<UTC stamp>/``
    folder created by ``prepare_extract_for_sde.py``; the tests pass temporary folders.
    It must contain the file(s) to ship and no non-empty ``TO_COPY/``.
    ``private_key`` is a PEM key path; ``passphrase`` is sent on stdin
    (pass "" for an unencrypted key — the script still reads one line).
    ``script_path=None`` auto-discovers the SDE-supplied script in ``bin/``
    (see ``find_script``).

    ``expected_files`` (names) makes the check strict: the signed manifest
    must list those files and NOTHING else — any stray file swept up from
    ``dataset_dir`` aborts, and ``TO_COPY/`` is removed so the bad bundle
    cannot be shipped. With ``expected_files=None``, every regular file in
    ``dataset_dir`` must be represented (the script itself excludes only its
    own name, ``Manifest.csv`` and ``TO_COPY/``).

    Raises on a missing script or tool, missing key, or non-zero exit.
    """
    dataset_dir = Path(dataset_dir)
    if script_path is None:
        script_path = require_script()
    # Both the script and the key are handed to a process whose cwd is
    # dataset_dir, so resolve them to absolute paths first.
    script_path = Path(script_path).expanduser().resolve()
    # The script runs with cwd=dataset_dir, so a relative key path would resolve
    # against the wrong directory. Make it absolute before handing it over.
    key = Path(private_key).expanduser().resolve()

    if not script_path.is_file():
        raise FileNotFoundError(
            "Manifest script not found: %s — please add your manifest script"
            " file in bin/ (the EE-SDE supplies it; it is not part of this"
            " repository)." % script_path
        )

    missing = missing_tools(script_path)
    if missing:
        raise RuntimeError(
            "the manifest script needs these tools on PATH: " + ", ".join(missing)
        )
    if not key.is_file():
        raise FileNotFoundError("Private key not found: %s" % key)

    to_copy = dataset_dir / "TO_COPY"
    if to_copy.exists():
        if any(to_copy.iterdir()):
            raise RuntimeError(
                "%s already exists and is non-empty; refusing to run so the "
                "script's overwrite prompt can't block. Remove it first." % to_copy
            )
        # Even an EMPTY leftover trips the script's "continue? (y/N)" prompt,
        # which would then consume the passphrase line from stdin.
        to_copy.rmdir()

    # From here on a failure can leave a PARTIAL TO_COPY behind — which the
    # ship step would select as the newest prepared run — so any error after
    # the script starts removes TO_COPY before propagating.
    try:
        # Script contract: key path via the PRIVATE_KEY env var, passphrase
        # as one line on stdin, bundle written to TO_COPY/ (tested against
        # the bash script; the PowerShell variant is assumed to match). The
        # timeout stops a script that prompts on the console from hanging
        # the run forever with its output captured.
        proc = subprocess.run(  # nosec B603  # fixed argv to bin/ script, no shell
            _command_for(script_path),
            cwd=str(dataset_dir),
            env={**_base_env(), "PRIVATE_KEY": str(key)},
            input=(passphrase or "") + "\n",
            text=True,
            capture_output=True,
            timeout=SCRIPT_TIMEOUT_SECONDS,
        )
        if proc.returncode != 0:
            raise RuntimeError(
                "%s failed (exit %d)\nstdout:\n%s\nstderr:\n%s"
                % (script_path.name, proc.returncode, proc.stdout, proc.stderr)
            )

        manifest = to_copy / "Manifest.csv"
        if not manifest.is_file():
            raise RuntimeError(
                "%s finished but %s is missing\nstdout:\n%s"
                % (script_path.name, manifest, proc.stdout)
            )
        # Verify the signed manifest against what should have been bundled.
        listed = read_manifest_names(manifest)
        if expected_files is not None:
            expected = list(expected_files)
            # Strict: exactly the expected files, nothing else. The script
            # sweeps up every file in its folder (bar its own name and
            # Manifest.csv), so a stray file would otherwise be signed and
            # shipped.
            unbundled = [
                n for n in expected if not any(_accounted_for(e, n) for e in listed)
            ]
            strays = [
                entry
                for entry in listed
                if not any(_accounted_for(entry, n) for n in expected)
            ]
            if unbundled or strays or not listed:
                raise RuntimeError(
                    "bundle rejected (TO_COPY removed): Manifest.csv must"
                    " list exactly %s; missing: %s; unexpected: %s — %s must"
                    " contain only the file(s) to send"
                    % (
                        ", ".join(expected),
                        ", ".join(unbundled) or "(none)",
                        ", ".join(strays) or "(none)",
                        dataset_dir,
                    )
                )
        else:
            # The script exits 0 even if its name-based find excluded a
            # dataset file (e.g. one named like the manifest or the script
            # itself) — verify every dataset file is actually represented in
            # the manifest before calling the bundle good.
            dataset_files = [q.name for q in dataset_dir.iterdir() if q.is_file()]
            unbundled = [
                n
                for n in dataset_files
                if not any(_accounted_for(e, n) for e in listed)
            ]
            if not listed or unbundled:
                raise RuntimeError(
                    "bundle incomplete: Manifest.csv lists %d file(s);"
                    " dataset file(s) not represented: %s"
                    % (len(listed), ", ".join(unbundled) or "(none)")
                )
    except BaseException:
        # Never leave a partial/unverified bundle for ship_to_sde to find.
        shutil.rmtree(to_copy, ignore_errors=True)
        raise
    return to_copy


def _accounted_for(entry, name):
    """True when manifest ``entry`` corresponds to dataset file ``name``.

    The script copies an already-compressed file as-is (entry == name),
    gzips others (``name`` + ".gz"), or splits a large gzip into chunks
    (entries extending ``name`` + ".gz."). Anything else — including a
    different file whose name merely starts with ``name`` — is not a match.
    """
    return entry == name or entry == name + ".gz" or entry.startswith(name + ".gz.")


def _base_env():
    import os

    # Pass through the existing env (PATH etc.); callers add PRIVATE_KEY.
    return dict(os.environ)
