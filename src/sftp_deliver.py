"""SFTP delivery of a TO_COPY/ bundle to the EE-SDE.

Rules the SDE imposes:
- key-pair auth only (the same PEM key used for signing), no password login;
- upload atomically: write to a temp name, then rename to the final name, so the
  SDE never sees a partial file;
- upload ``Manifest.csv`` LAST — the SDE validates in that order and ignores
  files not yet listed in the manifest.

Server-identity policy: an unknown server identity key (the SSH "host key")
is REJECTED (the server must be in the system known_hosts — the SDE provides
its key at onboarding; add it to ``~/.ssh/known_hosts``) — this is
patient-derived data, so an impostor endpoint must never be trusted silently.

``paramiko`` is imported lazily so preparation (``prepare_extract_for_sde.py``) and the
tests run without it installed.
"""

import posixpath
from pathlib import Path


def _ordered_files(to_copy_dir):
    """Every regular file in ``to_copy_dir`` with ``Manifest.csv`` moved last."""
    to_copy_dir = Path(to_copy_dir)
    files = [p for p in sorted(to_copy_dir.iterdir()) if p.is_file()]
    others = [p for p in files if p.name != "Manifest.csv"]
    manifest = [p for p in files if p.name == "Manifest.csv"]
    if not manifest:
        raise FileNotFoundError("No Manifest.csv in %s" % to_copy_dir)
    return others + manifest


def deliver(
    to_copy_dir,
    host,
    username,
    private_key,
    remote_dir,
    passphrase=None,
    port=22,
    temp_suffix=".part",
    log=None,
):
    """Upload the bundle in ``to_copy_dir`` to ``remote_dir`` on the SDE.

    Returns the list of remote file names delivered (in upload order). Uses
    key-pair auth with ``private_key`` (PEM, same key as signing). Each file is
    uploaded to ``<name><temp_suffix>`` then renamed to ``<name>``.

    The server's identity key must match the system known_hosts; an unrecognised
    key aborts the upload.
    """
    try:
        import paramiko
    except ImportError as exc:  # pragma: no cover - depends on install
        raise RuntimeError(
            "paramiko is required to ship — install it with 'uv sync'"
            " (or 'pip install paramiko')."
        ) from exc

    files = _ordered_files(to_copy_dir)
    key_path = str(Path(private_key).expanduser().resolve())
    _log = log or (lambda m: None)

    client = paramiko.SSHClient()
    client.load_system_host_keys()
    # Fail hard on an unrecognised server identity key: never trust an impostor.
    client.set_missing_host_key_policy(paramiko.RejectPolicy())
    client.connect(
        hostname=host,
        port=port,
        username=username,
        key_filename=key_path,
        passphrase=passphrase,
        look_for_keys=False,
        allow_agent=False,
    )
    delivered = []
    try:
        sftp = client.open_sftp()
        try:
            for local in files:
                # posixpath.join handles "upload", "upload/", "/", "" alike.
                final = posixpath.join(remote_dir or ".", local.name)
                tmp = final + temp_suffix
                _log("uploading %s -> %s" % (local.name, final))
                sftp.put(str(local), tmp)
                try:
                    # Atomic overwrite first (OpenSSH posix-rename): the final
                    # name is never absent, even during a re-delivery.
                    sftp.posix_rename(tmp, final)
                except (IOError, OSError, paramiko.SSHException):
                    # Server lacks the extension: standard SFTP rename cannot
                    # overwrite, so clear a stale final first. Only this
                    # fallback has the brief no-final window.
                    try:
                        sftp.remove(final)
                    except IOError:
                        pass
                    sftp.rename(tmp, final)
                delivered.append(local.name)
        finally:
            sftp.close()
    finally:
        client.close()
    return delivered
