"""The two pseudonymisation salts, and where they come from.

- ``NDRS_PSEUDO_SALT`` hashes the SRI. It is shared with NDRS so pseudo_sri
  links to the NDRS extract.
- ``TISSUE_BANK_PSEUDO_SALT`` hashes sample_id. It is the lab's own and never
  shared, so holders of the NDRS salt can't recompute pseudo_sample_ids from
  known SRIs (CUH sample ids are SRI + " A").

Both are secrets: they live in .env (see ``env.py``) or the environment,
never in code.
"""
import os

import env

NDRS_ENV_VAR = "NDRS_PSEUDO_SALT"
TISSUE_BANK_ENV_VAR = "TISSUE_BANK_PSEUDO_SALT"


def load():
    """Return ``(ndrs_salt, tissue_bank_salt)``; ValueError names any missing."""
    env.load_dotenv()
    missing = [name for name in (NDRS_ENV_VAR, TISSUE_BANK_ENV_VAR)
               if not os.environ.get(name)]
    if missing:
        raise ValueError("%s not set: put it in .env (see .env.example)"
                         % ", ".join(missing))
    return os.environ[NDRS_ENV_VAR], os.environ[TISSUE_BANK_ENV_VAR]
