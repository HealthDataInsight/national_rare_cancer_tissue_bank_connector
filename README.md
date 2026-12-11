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

1. **Prepare** (`prepare_extract_for_sde.py`): takes a tissue extract CSV and its
   paired per-submission metadata CSV (`<stem>_metadata.csv` beside it),
   pseudonymises the extract's identifiers, bundles both files (the metadata
   verbatim), signs the bundle, and leaves it in `to_sde/<UTC timestamp>/TO_COPY/`
   for inspection.
2. **Ship** (`ship_to_sde.py`): once the bundle looks right, uploads it to the
   East-of-England SDE by SFTP.

Identifiable data never leaves the provider's site. A mirror re-identifier
(`reidentify_from_sde.py`) resolves the SDE's pseudonymised sample requests back
to real sample ids, reading the lookup table every outbound run builds; its
output holds plain sample ids and stays with the provider too.

This repository contains **only** the connector — everything needed to run
it, and nothing else. There is one way to run each step; the per-provider
configuration lives in a single `.env` file, filled in once at onboarding.

Design goal: run wherever Python 3 is available with minimal setup. Signing is
**not** reimplemented — it invokes the EE-SDE-supplied manifest script
(obtained at onboarding and saved into `bin/`), so there is one manifest
implementation.

## Terminology

- **Provider** (or **data provider**): the NHS provider organisation, such as a
  hospital trust, that holds the tissue samples and runs this connector on
  its own systems. Each extract row carries an `sri_provider_code` naming the
  provider that **reported that SRI** (today the same organisation; it may differ
  in a future multi-trust extract). The **submitting tissue bank** for a whole
  submission is named separately by the metadata `provider_code` (see
  [docs/pseudonymisation.md](docs/pseudonymisation.md)).
- **SRI**: the **Service Report Identifier**, also known as the **Lab
  Reference Number**: the reference of the pathology report a sample belongs
  to (`service_report_identifier` in the extract).
- **SDE**: the East-of-England **Secure Data Environment** (EE-SDE), which
  receives the pseudonymised extract.
- **Pseudonym**: a salted SHA-256 hash that stands in for a real identifier
  (`pseudo_sri`, `pseudo_sample_id`), so the SDE never sees the original.
- **Lookup table**: the provider-only record of which pseudonym belongs to
  which real `sample_id`. It never leaves the provider's site.

## Where this sits in the architecture

```text
Tissue-bank extract  ─►  Universal connector     ─►  EE-SDE
(generic 7-column CSV)   (lookup, pseudo if          Manifest
                          new, store)                 script
                              ▼  DB (for re-identification)
```

This repository is the **Universal connector**: the outbound steps
(`prepare_extract_for_sde.py` + `ship_to_sde.py`) maintain the lookup **DB**
(`lookup.py`), and the inbound `reidentify_from_sde.py` reads it back to resolve
the SDE's sample requests to real sample ids. The outbound flow starts
from a tissue-bank extract already in the generic 7-column format (header in
[docs/pseudonymisation.md](docs/pseudonymisation.md)); producing that extract
from a source system is outside this repository.

## What leaves the provider's site (and what never does)

- **Shipped to the SDE:** a gzipped CSV in which `service_report_identifier`
  (the **Service Report Identifier**, or **SRI**) and `sample_id` are replaced
  by salted SHA-256 pseudonyms (the raw values are dropped), plus a signed
  `Manifest.csv`.
- **Stays with the provider:** `sample_lookup.sqlite` — the pseudonym ↔ real
  `sample_id` mapping that lets the provider resolve the SDE's sample
  requests. It contains plain sample ids, is written outside the shipped
  bundle, and must never be sent to anyone.

## Requirements

- **Python 3.9+** — the connector is almost entirely standard library.
- **`paramiko`** (the one third-party package) — only for the shipping step;
  preparation and the tests run on pure stdlib.
- Tools for the SDE-supplied signing script: **bash, openssl (≥ 1.1.1), gzip,
  ssh-keygen** on PATH for the bash variant (`openssl` is tested with 4.1 and
  standard on Linux servers), or **powershell** for the PowerShell variant.
- The **signing script** — **not included in this repository**. The signing
  scripts used to sign submissions for upload to the SDE are provided by the
  **East-of-England SDE** (<https://easternsde.nhs.uk/>) at onboarding, and must
  not be modified (the script is the single manifest implementation the SDE
  validates submissions against).
  Save it as `bin/create_manifest.sh` (bash) or `bin/create_manifest.ps1`
  (PowerShell): the connector finds it there automatically and runs it, by
  full path, inside each run's output folder — the mode the SDE's own
  instructions describe for a script saved outside the data folder. Both
  filenames are git-ignored, so the script cannot be committed by accident.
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
# Step 1 — prepare: validate, pseudonymise, sign, bundle (lands in to_sde/).
# The per-submission metadata CSV is paired by name: for --input extract.csv it
# reads extract_metadata.csv beside it (see docs/pseudonymisation.md):
python3 src/prepare_extract_for_sde.py --input extract.csv

# Inspect what would be sent — each run gets its own timestamped folder
# (the exact path is printed by step 1):
ls to_sde/<UTC timestamp>/TO_COPY/
cat to_sde/<UTC timestamp>/TO_COPY/Manifest.csv

# Step 2 — ship it to the SDE:
python3 src/ship_to_sde.py \
  --sftp-host <host provided by the SDE> \
  --sftp-user <user provided by the SDE>

```

**Inbound — re-identify an SDE sample request:** when the SDE forwards a
researcher's request (a CSV whose `pseudo_sample_id` column lists the
pseudonyms), drop it into `from_sde/` and run:

```bash
# Reads from_sde/request.csv, writes from_sde/request_reidentified.csv
python3 src/reidentify_from_sde.py --input request.csv
```

This re-identifies each pseudonym back to the plain `sample_id` through the
lookup table and writes a copy beside the input with the `pseudo_sample_id`
column **renamed to `sample_id`** and holding the matching comma-separated plain
ids; every other column passes through unchanged. The re-identified file holds
**only re-identified** sample ids; a `pseudo_sample_id` with no lookup entry is
left out of it and recorded in the error file instead (see below). The output
holds plain sample ids, so — like the lookup DB — it stays lab-side and never
goes to the SDE.

If any id can't be re-identified, the run also writes a companion
`<name>_errors.csv` beside the output — the same columns as the input (keeping
`pseudo_sample_id`), but only the problem rows, narrowed to that row's
un-re-identified pseudonyms — and prints a loud banner telling you to open it. A
fully re-identified run writes no error file (and clears any stale one from an
earlier run). The run still exits 0; the banner and error file are what flag the
problem.

Wherever you run the command from, each run writes into its own fresh
timestamped folder, `to_sde/<UTC timestamp>/`, with the bundle in `TO_COPY/`
inside it — earlier runs are left untouched as history, and the ship step
always uploads the **newest** prepared run. After signing, the connector
checks the manifest lists exactly the one file the run produced, aborting
(and removing that `TO_COPY/`) on any mismatch. The shipped
file is named `tissue_extract_<provider>_<UTC timestamp>.csv.gz` automatically
(provider read from the extract's `sri_provider_code` column), so each submission
says whose it is and never overwrites an earlier one. The lookup DB lives in
`db/sample_lookup.sqlite` unless `TISSUE_BANK_LOOKUP_DB` says otherwise (see
below).

The ship step verifies the **server's identity key** (the SSH `host key`) —
proof it is really the SDE's server — against your `known_hosts`: add the
line the SDE gave you at onboarding to `~/.ssh/known_hosts`. An unrecognised
key aborts the upload — there is deliberately no way to skip this check. Files are uploaded straight into your designated landing zone —
the directory the SFTP account opens in (`--sftp-port` defaults to 22).

### Environment / secrets

Copy `.env.example` to `.env` (git-ignored) at the repo root and fill it in.
Real environment variables override `.env`.

| Variable                  | Purpose                                                                                                                  |
|---------------------------|--------------------------------------------------------------------------------------------------------------------------|
| `SRI_PSEUDO_SALT`         | SRI salt, shared for linkage at the SDE. Provisioned out-of-band. Required.                                              |
| `TISSUE_BANK_PSEUDO_SALT` | sample_id salt: the lab's own secret, never shared. Generate once (`openssl rand -hex 32`) and keep it stable. Required. |
| `SDE_PRIVATE_KEY`         | PEM private key (not OpenSSH format) for signing + SFTP. Required.                                                       |
| `SDE_KEY_PASSPHRASE`      | Passphrase for the PEM key (signing + SFTP). Leave unset/empty for an unencrypted key.                                   |
| `TISSUE_BANK_LOOKUP_DB`   | Optional. Lookup DB location, e.g. an absolute path on secure, backed-up storage. Default: `db/sample_lookup.sqlite`.    |

Salts are secrets: they live only in `.env`, never in code or git. The
connector logs a warning if the two salts are equal.

## Pipeline stages

**Step 1 — prepare (`prepare_extract_for_sde.py`):**

1. Read + validate the extract CSV (`--input`) and its paired per-submission
   metadata CSV (`<stem>_metadata.csv` beside it). Checks (details in
   [docs/pseudonymisation.md](docs/pseudonymisation.md)):
   - **File-level — failure aborts the run** before anything is produced: the
     extract must be non-empty with a header carrying exactly the seven expected
     columns (any order; missing, unexpected or unnamed columns are rejected);
     the paired `<stem>_metadata.csv` must exist, parse with exactly its seven
     columns, hold exactly one non-blank data row whose cell count matches the
     header, and carry a non-blank, alphanumeric `provider_code` (which names the
     output).
   - **Row-level — failure skips that row** (tallied in the run summary, the
     run continues): `service_report_identifier`, `sri_provider_code` and
     `sample_id` must all be **non-blank**, and the row's cell count must match
     the header. A skipped row is never shipped and never enters the lookup.
   Nothing partial ever leaves: bundling only starts after the whole transform
   has completed.
2. Pseudonymise `service_report_identifier` and `sample_id`; pass the other five
   columns through; write the output CSV into `to_sde/`, and
   record each shipped row's plain `sample_id` ↔ `pseudo_sample_id` in a
   **lab-side lookup table** (see below). The metadata CSV is copied **verbatim**
   into the same run folder (never pseudonymised or altered — it holds no
   sample-level identifiers), named from the metadata's `provider_code`.
3. The SDE-supplied manifest script → `TO_COPY/` holding **both** files as
   `<name>.csv.gz` + `TO_COPY/Manifest.csv` (gzip + RSA-PSS SHA-256 signature,
   base64). The strict manifest check requires exactly those two files; a stray
   or missing file aborts and removes `TO_COPY/`. Then a run summary (metadata
   file; rows read / sent / skipped; files bundled).

**Step 2 — ship (`ship_to_sde.py`), after you have inspected `TO_COPY/`:**

SFTP everything in `TO_COPY/` to the SDE — **`Manifest.csv` LAST** (the SDE
validates on its arrival), key-pair auth, atomic (temp name then rename),
server SSH key verified (see [Usage](#usage)).

## Pseudonymisation

`service_report_identifier` and `sample_id` leave the site only as salted
SHA-256 pseudonyms (`pseudo_sri` is the linkage key shared with the other
extracts at the SDE; `pseudo_sample_id` is derived with the lab's own salt). The full
recipe, the validation rules, the input/output column contract and the
lab-side sample lookup table are documented in
[docs/pseudonymisation.md](docs/pseudonymisation.md).

## Tests

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v   # from the repo root
# or, with mise (runs from the repo root wherever you are):
mise run tests
```

No network needed. The tests use the production salts and nothing else:
`.env` locally, the `SRI_PSEUDO_SALT` / `TISSUE_BANK_PSEUDO_SALT` repository
secrets in CI. They fail, not skip, if either is missing, so a green run proves
the pseudonymisation recipe works with the configured salts.

Covers the pseudonym recipe (restated in the tests with `hashlib` and checked
under the configured salts, pinning the shared `ndr_pseudonymise` SRI recipe),
the CSV transform (header required + validated, blank-SRI skipped + tallied,
quoted comma round-trips, raw identifiers absent), both CLIs' preconditions,
and an optional end-to-end test that drives the real SDE-supplied script and
verifies every signature against the public key with the SDE's PSS params
(auto-skipped if the script has not been saved into `bin/` or its external
tools are missing).

## Repository layout

```text
db/                  default home of the lookup DB (sample_lookup.sqlite, git-ignored)
docs/                pseudonymisation details and decision records
fixtures/            small sample extract + submission metadata for the tests
bin/                 the EE-SDE-supplied signing script goes here (see Requirements)
to_sde/              outbound: one timestamped folder per run, holding that run's
                     CSV + TO_COPY/ bundle to send (git-ignored; created at runtime)
from_sde/            inbound: drop the SDE's sample-request files here; the
                     re-identifier writes <name>_reidentified.csv beside each
                     (plus <name>_errors.csv if any id can't be re-identified);
                     holds plain sample ids; git-ignored apart from .keep
src/                 the connector (plain modules, run as scripts):
  prepare_extract_for_sde.py
                     step 1 — prepare: validate, pseudonymise, sign, bundle
  ship_to_sde.py     step 2 — ship: SFTP the inspected bundle to the SDE
  reidentify_from_sde.py
                     inbound — re-identify an SDE sample-request CSV to plain
                     sample ids
  pseudonymise.py    pure functions + streaming CSV transform
  reidentify.py      streaming re-identify transform (pseudonym list -> sample ids)
  env.py             loads .env (salts, key, passphrase, lookup DB location)
  salts.py           the two pseudonymisation salts, read from .env
  manifest_bundle.py non-interactive wrapper around the SDE manifest script
  lookup.py          shared sample_id<->pseudo_sample_id DB (SQLite; read+write)
  sftp_deliver.py    paramiko SFTP delivery (Manifest.csv last, atomic)
tests/               pseudonym recipe, transform, re-identify, CLIs, lookup, bundle E2E
pyproject.toml       dependency declaration (paramiko only); uv.lock pins versions
```

## Portability caveat

The SDE's bash script needs bash + openssl + gzip + ssh-keygen; the PowerShell
variant needs powershell. Signing is delegated to the SDE's script so there is
a single manifest implementation; if single-language portability is ever
wanted, gzip + sign could be reproduced in Python (`cryptography`) instead.

## Licence

This project is licensed under the terms of the [MIT Licence](LICENSE). See [ADR 0001](docs/decisions/0001-adopt-the-mit-licence.md) for the rationale.
