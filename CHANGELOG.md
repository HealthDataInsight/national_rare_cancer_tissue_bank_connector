# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- Inbound sample re-identifier (`reidentify_from_sde.py` + `reidentify.py`): reads
  an SDE sample-request CSV from `from_sde/` whose `pseudo_sample_id` column is a
  comma-separated list of pseudonyms, re-identifies each back to the originating
  lab's plain `sample_id` via the lab-side lookup table, and writes a
  `<name>_reidentified.csv` copy beside the input with that column renamed to
  `sample_id` (other columns pass through; it holds plain sample ids and is refused
  inside `to_sde/`). The re-identified file carries only re-identified sample ids;
  a `pseudo_sample_id` with no lookup entry is left out and recorded instead in a
  companion `<name>_errors.csv` (same columns as the input, keeping
  `pseudo_sample_id`, only the problem rows with the full un-re-identified ids),
  logged, with a loud banner pointing the user to it. A row whose field count
  doesn't match the header aborts the run
- Named the lab-side working folders `to_sde/` (outbound bundles, was `out/`) and
  `from_sde/` (inbound requests), both git-ignored
- Portable tissue connector as a two-step flow: prepare
  (`prepare_extract_for_sde.py`: validate, pseudonymise, sign, bundle for
  inspection) and ship (`ship_to_sde.py`: SFTP the inspected bundle), with an
  accumulate-only lab-side sample lookup (read back by the inbound
  re-identifier above) and the test suite. Minimal CLIs: per-provider configuration lives in
  `.env`; the EE-SDE-supplied signing script (obtained at onboarding, never
  committed) is saved into `bin/` and auto-detected
- Python packaging (`pyproject.toml`, `uv.lock`, `mise.toml`) and a CI
  workflow running the connector test suite on Python 3.9 and 3.13
- README describing the project
- HDI Way of Working: changelog, code of conduct, decision records, linting, inclusive language checks and pull request template
- MIT Licence, with a decision record (ADR 0001) capturing the rationale
