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
