# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- Portable tissue connector as a two-step flow: prepare
  (`prepare_extract_for_sde.py`: validate, pseudonymise, sign, bundle for
  inspection) and ship (`ship_to_sde.py`: SFTP the inspected bundle), with an
  accumulate-only lab-side sample lookup (ready for a future inbound
  re-identifier) and the test suite. Minimal CLIs: per-provider configuration lives in
  `.env`; the EE-SDE-supplied signing script (obtained at onboarding, never
  committed) is saved into `bin/` and auto-detected
- Python packaging (`pyproject.toml`, `uv.lock`, `mise.toml`) and a CI
  workflow running the connector test suite on Python 3.9 and 3.13
- README describing the project
- HDI Way of Working: changelog, code of conduct, decision records, linting, inclusive language checks and pull request template
- MIT Licence, with a decision record (ADR 0001) capturing the rationale
