# Pseudonymisation

How the connector pseudonymises a tissue extract before it is shipped to the
East-of-England SDE, and the lab-side lookup table that resolves the SDE's
pseudonyms back to real samples. The [main README](../README.md) covers how to
run the connector.

## Recipe

```text
pseudo_sri       = sha256_hex("servicereportidentifier_" + sri + SRI_PSEUDO_SALT)
pseudo_sample_id = sha256_hex("sampleid_" + sample_id + TISSUE_BANK_PSEUDO_SALT)
```

- `pseudo_sri` is the **linkage key** — a Python implementation of the
  `ndr_pseudonymise` recipe, which the other extracts also use. Every extract
  must derive it with the identical prefix, concatenation and salt, or linkage
  at the SDE silently breaks. The SRI is hashed **as-is** (no trimming).
- `pseudo_sample_id` is an **internal** per-sample key (our own format): it
  pseudonymises the `sample_id` **alone** (no SRI mixed in), with the lab's own
  salt so holders of the shared SRI salt can't recompute it from known SRIs.
  Once sample ids are written to the lookup table, the `sampleid_` prefix and
  `TISSUE_BANK_PSEUDO_SALT` must stay stable.

## Validation

- **Validation gate:** a row is only shipped if `service_report_identifier`,
  `sri_provider_code` and `sample_id` are **all present**. A row missing any of them
  is **skipped and tallied** (with a per-field breakdown in the summary), never
  aborts the run: an incomplete row is a data-quality problem confined to that
  row — it cannot be linked or resolved anyway, dropping it cannot corrupt the
  rest, and nothing partial is shipped. The tally tells the provider what to
  fix, and because the lookup upserts, corrected rows can safely follow in a
  later submission — one bad row does not block the rest of the extract.
  (Contrast the header check below, where the whole file is untrustworthy, so
  the run aborts.)
- **Header check:** values are read **by column name** (`csv.DictReader`), so
  column order doesn't matter — but the input **must** have a header carrying
  exactly the expected columns. A missing header, a missing column, or an
  unexpected or unnamed extra column **aborts** the run (the names are the only
  proof we're reading the right data, and a column we don't know is never passed
  through). A UTF-8 BOM (Excel "CSV UTF-8") is tolerated.
- **Row-width check:** a data row with missing or extra cells has shifted —
  trusting it could put a raw identifier in the wrong column — so it is
  **skipped and tallied** (`malformed row width` in the summary), never shipped.

## Input and output columns

Input columns (7, with header):

```csv
service_report_identifier,sri_provider_code,sample_collection_year,sample_id,anatomical_site,ffpe_frozen,specimen_type
```

Output columns (7) — raw SRI and `sample_id` dropped, the rest pass through:

```csv
pseudo_sri,pseudo_sample_id,sri_provider_code,sample_collection_year,anatomical_site,ffpe_frozen,specimen_type
```

## Submission metadata file

Every submission is prepared with a **second file**: a per-submission metadata
CSV that describes the extract. It is **paired with the extract by name**, not a
separate flag — for `--input foo.csv` the connector reads `foo_metadata.csv`
beside it (a missing or mis-named file aborts the run with the expected name).
It is **copied verbatim** into the run folder and signed + shipped in the **same
manifest bundle** as the pseudonymised extract — it is **never pseudonymised or
altered**. It carries only submission-level context and contact details (meant
for the SDE) and **no sample-level identifiers**, so it does not touch the
lookup DB.

A single-row CSV with a header carrying exactly these 7 columns:

```csv
snomed_ct_version,created,tissue_bank,mailbox,contact_name,contact_email,provider_code
1.1.1,2026-11-11T09:09:15Z,Example NHS Foundation Trust,tissue-bank@example.org,Example Contact,example.contact@example.org,RGT
```

**Validation (aborts the run before the expensive stages):** the paired
`<extract stem>_metadata.csv` must exist, parse as CSV with exactly those
columns (any order), hold exactly one
non-blank data row (it is per-submission) with the same number of cells as the
header (quote any value containing a comma), and that row's `provider_code` must
be non-blank and alphanumeric (it names the output). Values are otherwise not
policed here — the file is shipped verbatim for the SDE to read.

### The two provider codes

There are two distinct provider codes, with different meanings — this is why
the extract column was renamed to `sri_provider_code`:

- **Metadata `provider_code`** — the **submitting tissue bank** (one per
  submission). It identifies the submission and is the authoritative code used
  to **name the output extract file** (`tissue_extract_<provider>_<stamp>.csv`).
  The metadata is named from the extract's stem with an `_metadata.csv` suffix
  (matching the connector's other derived names), as
  `tissue_extract_<provider>_<stamp>_metadata.csv`.
- **Extract `sri_provider_code`** (per row) — the **reporting provider tied to
  each SRI**, which may hold **multiple/mixed** values across one extract. It is
  passed through verbatim and is **never cross-checked** against the metadata:
  mixed per-row codes are allowed, so the data and metadata are not compared and
  a difference never aborts the run.

## Sample lookup table (lab-side)

When the SDE requests a sample from the catalogue it refers to it by its
`pseudo_sample_id` — the raw `sample_id` never reaches the SDE. So during
pseudonymisation the pipeline records, for every shipped row, the mapping

```text
pseudo_sample_id  ->  sample_id
```

into a lookup table the **originating lab** keeps, so they can resolve a
catalogue pseudonym back to the real sample and pull it.

- It holds the **plain** `sample_id`, so it is **lab-side only** — written
  outside `to_sde/` and **never** part of the shipped `TO_COPY` bundle.
- Each provider runs its own copy of the connector, so a lookup DB holds one
  provider's mappings and is never merged with another's: when the SDE
  requests a sample by pseudonym, it asks the provider that shipped it, who
  resolves it from their own DB.
- The real catalogue database and its connection details aren't available yet,
  so the default (and only implemented) target is a portable **SQLite** file
  (`db/sample_lookup.sqlite`, or wherever `TISSUE_BANK_LOOKUP_DB` points): a
  real relational table, stdlib-only, no server or credentials. It must never
  be inside `to_sde/` (the run refuses).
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
