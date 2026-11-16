# National Rare Cancer Tissue Bank Connector

<!-- Way of Working: Main Badge Holder Start -->
![HDI Way of Working Badge](https://img.shields.io/badge/HDI_Way_of_Working-v1.0.0-%238169e3?labelColor=black)
<!-- Way of Working: Additional Badge Holder Start -->
<!-- Way of Working: Badge Holder End -->

Standalone, portable connector for organisations contributing to the National
Rare Cancer Tissue Bank Discovery project, maintained by
[Health Data Insight CIC](https://github.com/HealthDataInsight).

The connector is run by the **data provider** — the organisation that holds
the samples — entirely within their own environment, in **two steps**:

1. **Prepare** (`tissue_to_sde.py`): takes a tissue extract CSV, pseudonymises
   the identifiers, signs the bundle, and leaves it in `out/<UTC timestamp>/TO_COPY/`
   for inspection.
2. **Ship** (`ship_to_sde.py`): once the bundle looks right, uploads it to the
   East-of-England SDE by SFTP.

A mirror re-identifier resolves the SDE's pseudonymised sample requests back
to the provider's real sample ids. Identifiable data never leaves the
provider's site.

This repository contains **only** the connector — everything needed to run
it, and nothing else. There is one way to run each step; the per-provider
configuration lives in a single `.env` file, filled in once at onboarding.

Design goal: run wherever Python 3 is available with minimal setup. Signing is
**not** reimplemented — it invokes the EE-SDE-supplied manifest script
(obtained at onboarding and dropped into `out/`, next to where the bundles
appear), so there is one manifest implementation.

## Where this sits in the architecture

```text
Tissue-bank extract  ─►  Universal connector     ─►  EE-SDE
(generic 7-column CSV)   (lookup, pseudo if          Manifest
                          new, store)                 script
                              ▲  ▼  DB
Identifiable sample  ◄─  Universal   ◄─  Downloaded pseudo-sample
applications file        re-identifier    applications file
```

This repository is the **Universal connector** (outbound: `tissue_to_sde.py`)
and the **Universal re-identifier** (inbound: `reidentify.py`), sharing one
**DB** (`lookup.py`). It starts from a tissue-bank extract already in the
generic 7-column format (header below); producing that extract from a source
system is outside this repository.

## What leaves the provider's site (and what never does)

- **Shipped to the SDE:** a gzipped CSV in which `service_report_identifier`
  and `sample_id` are replaced by salted SHA-256 pseudonyms (the raw values are
  dropped), plus a signed `Manifest.csv`.
- **Stays with the provider:** `sample_lookup.sqlite` — the pseudonym ↔ real
  `sample_id` mapping that lets the provider resolve the SDE's sample
  requests. It contains plain sample ids, is written outside the shipped
  bundle, and must never be sent to anyone.

## Requirements

- **Python 3.9+** — the connector is almost entirely standard library.
- **`paramiko`** (the one third-party package) — only for the shipping step;
  preparation, re-identification and the tests run on pure stdlib.
- Tools for the SDE-supplied signing script: **bash, openssl (≥ 1.1.1), gzip,
  ssh-keygen** on PATH for the bash variant (`openssl` is tested with 4.1 and
  standard on Linux servers), or **powershell** for the PowerShell variant.
- The **signing script** — the EE-SDE supplies its code at onboarding; it is
  **not included in this repository**. Save it as `bin/create_manifest.sh`
  (bash) or `bin/create_manifest.ps1` (PowerShell) — auto-detected there,
  git-ignored by name (see [`bin/README.md`](bin/README.md)). Do not modify
  it.
- A **PEM-format RSA private key** (not OpenSSH format), set as
  `SDE_PRIVATE_KEY` in `.env`, and SDE SFTP credentials — both provisioned
  to the data provider out-of-band.
- Two pseudonymisation **salts**, set in `.env` (see
  [Environment / secrets](#environment--secrets)). The connector refuses to
  run without both.

> **Local development on macOS only:** `/usr/bin/openssl` is LibreSSL, which is
> untested — install OpenSSL with Homebrew and make sure it comes first on PATH
> (`openssl version` should say `OpenSSL`, not `LibreSSL`). This is a dev-machine
> caveat, not a deployment requirement.

## Install

```bash
pip install paramiko          # plain pip
# or, with the versions pinned in this repo (mise.toml, pyproject.toml, uv.lock):
mise install                  # Python 3.13 + uv; mise also creates and activates .venv
uv sync                       # paramiko, only needed to ship
```

Then set up once:

```bash
cp .env.example .env          # fill in the salts and key (see below)
# save the SDE's signing script as bin/create_manifest.sh (or .ps1)
```

## Usage

All commands run from the repo root. Nothing is ever delivered by step 1 —
shipping only happens when you run step 2.

```bash
# Step 1 — prepare: validate, pseudonymise, sign, bundle:
python3 src/tissue_to_sde.py --input extract.csv

# Inspect what would be sent — each run gets its own timestamped folder
# (the exact path is printed by step 1):
ls out/<UTC timestamp>/TO_COPY/
cat out/<UTC timestamp>/TO_COPY/Manifest.csv

# Step 2 — ship it to the SDE:
python3 src/ship_to_sde.py \
  --sftp-host <host provided by the SDE> \
  --sftp-user <user provided by the SDE>

# When the SDE sends a pseudonymised sample applications file,
# resolve it back to real sample ids:
python3 src/reidentify.py --input applications.csv --output identifiable.csv
```

Wherever you run the command from, each run writes into its own fresh
timestamped folder, `out/<UTC timestamp>/`, with the bundle in `TO_COPY/`
inside it — earlier runs are left untouched as history, and the ship step
always uploads the **newest** prepared run. After signing, the connector
checks the manifest lists exactly the one file the run produced, aborting
(and removing that `TO_COPY/`) on any mismatch. The shipped
file is named `tissue_extract_<provider>_<UTC timestamp>.csv.gz` automatically
(provider read from the extract's `provider_code` column), so each submission
says whose it is and never overwrites an earlier one. The lookup DB lives in
`db/sample_lookup.sqlite` unless `TISSUE_BANK_LOOKUP_DB` says otherwise (see
below).

The ship step verifies the server's **host key** against your known_hosts:
add the line the SDE gave you at onboarding to `~/.ssh/known_hosts`. An
unrecognised key aborts the upload — there is deliberately no way to skip
this check. Files are uploaded straight into your designated landing zone —
the directory the SFTP account opens in (`--sftp-port` defaults to 22).

### Environment / secrets

Copy `.env.example` to `.env` (git-ignored) at the repo root and fill it in.
Real environment variables override `.env`.

| Variable                  | Purpose                                                                                                                  |
|---------------------------|--------------------------------------------------------------------------------------------------------------------------|
| `NDRS_PSEUDO_SALT`        | SRI salt, shared with NDRS for linkage. Provisioned out-of-band. Required.                                               |
| `TISSUE_BANK_PSEUDO_SALT` | sample_id salt: the lab's own secret, never shared. Generate once (`openssl rand -hex 32`) and keep it stable. Required. |
| `SDE_PRIVATE_KEY`         | PEM private key (not OpenSSH format) for signing + SFTP. Required.                                                       |
| `SDE_KEY_PASSPHRASE`      | Passphrase for the PEM key (signing + SFTP). Leave unset/empty for an unencrypted key.                                   |
| `TISSUE_BANK_LOOKUP_DB`   | Optional. Lookup DB location, e.g. an absolute path on secure, backed-up storage. Default: `db/sample_lookup.sqlite`.    |

Salts are secrets: they live only in `.env`, never in code or git. The
connector logs a warning if the two salts are equal.

## Pipeline stages

**Step 1 — prepare (`tissue_to_sde.py`):**

1. Read + validate the extract CSV. Two levels of check (details in
   [Pseudonymisation](#pseudonymisation) below):
   - **File-level — failure aborts the run** before anything is produced: the
     file must be non-empty and its header must carry exactly the seven
     expected columns (any order; missing, unexpected or unnamed columns are
     rejected).
   - **Row-level — failure skips that row** (tallied in the run summary, the
     run continues): `service_report_identifier`, `provider_code` and
     `sample_id` must all be **non-blank**, and the row's cell count must match
     the header. A skipped row is never shipped and never enters the lookup.
   Nothing partial ever leaves: bundling only starts after the whole transform
   has completed.
2. Pseudonymise `service_report_identifier` and `sample_id`; pass the other five
   columns through; write the output CSV into `out/`, and
   record each shipped row's plain `sample_id` ↔ `pseudo_sample_id` in a
   **lab-side lookup table** (see below).
3. The SDE-supplied manifest script → `TO_COPY/<name>.csv.gz` +
   `TO_COPY/Manifest.csv` (gzip + RSA-PSS SHA-256 signature, base64), then a
   run summary (rows read / sent / skipped; files bundled).

**Step 2 — ship (`ship_to_sde.py`), after you have inspected `TO_COPY/`:**

SFTP everything in `TO_COPY/` to the SDE — **`Manifest.csv` LAST** (the SDE
validates on its arrival), key-pair auth, atomic (temp name then rename),
host key verified (see [Usage](#usage)).

## Pseudonymisation

```text
pseudo_sri       = sha256_hex("servicereportidentifier_" + sri + NDRS_PSEUDO_SALT)
pseudo_sample_id = sha256_hex("sampleid_" + sample_id + TISSUE_BANK_PSEUDO_SALT)
```

- `pseudo_sri` is the **linkage key** — a Python implementation of the
  `ndr_pseudonymise` recipe, which the NDRS extract also uses. Every extract
  must derive it with the identical prefix, concatenation and salt, or linkage
  at the SDE silently breaks. The SRI is hashed **as-is** (no trimming).
- `pseudo_sample_id` is an **internal** per-sample key (our own format): it
  pseudonymises the `sample_id` **alone** (no SRI mixed in), with the lab's own
  salt so holders of the shared NDRS salt can't recompute it from known SRIs.
  Once sample ids are written to the lookup table, the `sampleid_` prefix and
  `TISSUE_BANK_PSEUDO_SALT` must stay stable.
- **Validation gate:** a row is only shipped if `service_report_identifier`,
  `provider_code` and `sample_id` are **all present**. A row missing any of them
  is **skipped and tallied** (with a per-field breakdown in the summary), never
  aborts the run.
- **Header check:** values are read **by column name** (`csv.DictReader`), so
  column order doesn't matter — but the input **must** have a header carrying
  exactly the expected columns. A missing header, a missing column, or an
  unexpected or unnamed extra column **aborts** the run (the names are the only
  proof we're reading the right data, and a column we don't know is never passed
  through). A UTF-8 BOM (Excel "CSV UTF-8") is tolerated on both the extract and
  the applications file.
- **Row-width check:** a data row with missing or extra cells has shifted —
  trusting it could put a raw identifier in the wrong column — so it is
  **skipped and tallied** (`malformed row width` in the summary), never shipped.

Input columns (7, with header):

```csv
service_report_identifier,provider_code,sample_collection_year,sample_id,anatomical_site,ffpe_frozen,specimen_type
```

Output columns (7) — raw SRI and `sample_id` dropped, the rest pass through:

```csv
pseudo_sri,pseudo_sample_id,provider_code,sample_collection_year,anatomical_site,ffpe_frozen,specimen_type
```

### Sample lookup table (lab-side)

When the SDE requests a sample from the catalogue it refers to it by its
`pseudo_sample_id` — the raw `sample_id` never reaches the SDE. So during
pseudonymisation the pipeline records, for every shipped row, the mapping

```text
pseudo_sample_id  ->  sample_id
```

into a lookup table the **originating lab** keeps, so they can resolve a
catalogue pseudonym back to the real sample and pull it.

- It holds the **plain** `sample_id`, so it is **lab-side only** — written
  outside `out/` and **never** part of the shipped `TO_COPY`
  bundle.
- The real catalogue database and its connection details aren't available yet,
  so the default (and only implemented) target is a portable **SQLite** file
  (`db/sample_lookup.sqlite`, or wherever `TISSUE_BANK_LOOKUP_DB` points): a
  real relational table, stdlib-only, no server or credentials. It must never
  be inside `out/` (the run refuses).
- The sink (`lookup.py`) is a small `add` / context-manager interface, so a
  networked DB (Postgres, etc.) drops in later via `open_lookup_sink` without
  touching the pipeline. Re-running **upserts** on `pseudo_sample_id`.
- **The table only grows:** each run adds its batch — `date_added` records a
  mapping's first sight, `last_seen_at` the latest batch that carried it.
  Nothing is ever deactivated or deleted: the SDE may hold pseudonyms from any
  earlier submission, and they must stay resolvable for as long as the lab
  keeps the DB.
- **Integrity tripwire:** if the same `pseudo_sample_id` is ever offered with a
  *different* `sample_id`, the lookup refuses to silently overwrite (which would
  mis-re-identify that sample) and the run aborts. Under the deterministic hash
  this can only fire on a logic bug or SHA-256 collision — it's cheap defence
  in depth (and future-proofs the DB if `pseudo_sample_id` ever becomes a
  surrogate token).

## Re-identification (inbound)

The mirror of the outbound pipeline. When researchers request samples from the
SDE catalogue, the lab receives a **pseudo-sample applications file** that names
each wanted sample only by its `pseudo_sample_id`. `reidentify.py` looks each one
up in the same lookup DB and writes an **identifiable sample applications file**
that adds the real `sample_id` so the lab can pull it. (The lookup is local
to the lab that owns the samples, so no provider column is needed.)

```bash
python3 src/reidentify.py --input applications.csv --output identifiable.csv
```

- The output holds plain sample ids, so writing it inside `out/` is refused
  (files there are shipped to the SDE).
- All input columns pass through unchanged; `sample_id` and a `match` flag
  (`matched` / `unmatched`) are appended. If the input **already** has a
  column with one of those names the run aborts — overwriting it would mix
  the file's values with ours indistinguishably.
- Unmatched pseudonyms are **kept and flagged** (never silently dropped) and
  tallied in the summary — e.g. a pseudonym whose sample never entered the
  lookup (such as a row skipped on the outbound side).
- The pseudonym column is found by name (ignoring case and surrounding spaces), and
  pseudonym **values** are lowercased before lookup, so hex uppercased in
  transit still resolves.

### Downstream linkage note (not this script's job)

The SDE links tissue ↔ NDRS on `pseudo_sri` **+ the first 3 chars of provider
code**. NDRS carries `RGT01`/`RGT`; the tissue extract reports a flat `RGT`.
This script emits provider **as-is** — it does not mangle it.

## Tests

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v   # from the repo root
# or, with mise (runs from the repo root wherever you are):
mise run tests
```

No network needed. The tests use the production salts and nothing else:
`.env` locally, the `NDRS_PSEUDO_SALT` / `TISSUE_BANK_PSEUDO_SALT` repository
secrets in CI. They fail, not skip, if either is missing, so a green run proves
the pseudonymisation recipe works with the configured salts.

Covers the pseudonym recipe (restated in the tests with `hashlib` and checked
under the configured salts, pinning the shared `ndr_pseudonymise` SRI recipe),
the CSV transform (header required + validated, blank-SRI skipped + tallied,
quoted comma round-trips, raw identifiers absent), both CLIs' preconditions,
and an optional end-to-end test that drives the real SDE-supplied script and
verifies every signature against the public key with the SDE's PSS params
(auto-skipped if the script has not been dropped into `out/` or its external
tools are missing).

## Repository layout

```text
db/                  default home of the lookup DB (sample_lookup.sqlite, git-ignored)
fixtures/            small sample extract for the tests
bin/                 the EE-SDE-supplied signing script goes here (see its README)
out/                 one timestamped folder per run, holding that run's CSV +
                     TO_COPY/ bundle (git-ignored; created at runtime)
src/                 the connector (plain modules, run as scripts):
  tissue_to_sde.py   step 1 — prepare: validate, pseudonymise, sign, bundle
  ship_to_sde.py     step 2 — ship: SFTP the inspected bundle to the SDE
  reidentify.py      inbound CLI — re-identifier (pseudo -> sample)
  pseudonymise.py    pure functions + streaming CSV transform
  env.py             loads .env (salts, key, passphrase, lookup DB location)
  salts.py           the two pseudonymisation salts, read from .env
  manifest_bundle.py non-interactive wrapper around the SDE manifest script
  lookup.py          shared sample_id<->pseudo_sample_id DB (SQLite; read+write)
  sftp_deliver.py    paramiko SFTP delivery (Manifest.csv last, atomic)
tests/               pseudonym recipe, transform, CLIs, lookup, optional bundle E2E
pyproject.toml       dependency declaration (paramiko only); uv.lock pins versions
```

## Portability caveat

The SDE's bash script needs bash + openssl + gzip + ssh-keygen; the PowerShell
variant needs powershell. Signing is delegated to the SDE's script so there is
a single manifest implementation; if single-language portability is ever
wanted, gzip + sign could be reproduced in Python (`cryptography`) instead.

## Licence

This project is licensed under the terms of the [MIT Licence](LICENSE). See [ADR 0001](docs/decisions/0001-adopt-the-mit-licence.md) for the rationale.
