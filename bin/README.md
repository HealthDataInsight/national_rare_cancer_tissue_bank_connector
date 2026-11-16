# Manifest signing script (supplied by the EE-SDE)

Save the signing script you receive from the EE-SDE at onboarding in this
directory, as one of:

```text
bin/create_manifest.sh    # bash
bin/create_manifest.ps1   # PowerShell (save the code you receive as .ps1)
```

The connector finds it here automatically and runs it, by full path, inside
each run's output folder (`out/<UTC timestamp>/`) — the mode the SDE's own
instructions describe for a script saved outside the data folder.

**Do not modify the script.** It is the single manifest implementation: it
gzips each dataset file and produces a `Manifest.csv` whose entries are
signed (RSA-PSS, SHA-256) with your private key; the SDE validates
submissions against it on arrival.

The bash script requires `bash`, `openssl` (≥ 1.1.1), `gzip` and `ssh-keygen`
on PATH; the PowerShell script requires `powershell`. Both script filenames
are git-ignored, so the script cannot be committed by accident.
