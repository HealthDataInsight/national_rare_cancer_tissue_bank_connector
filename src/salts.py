"""The two pseudonymisation salts, and where they come from.

- ``SRI_PSEUDO_SALT`` hashes the SRI. It is shared with the other extracts
  so pseudo_sri links at the SDE.
- ``TISSUE_BANK_PSEUDO_SALT`` hashes sample_id. It is the lab's own and never
  shared, so holders of the SRI salt can't recompute pseudo_sample_ids from
  known SRIs (a lab's sample id may be derived from its SRI).

Both are secrets: they live in .env (see ``env.py``) or the environment,
never in code.
"""

import os

import env

SRI_ENV_VAR = "SRI_PSEUDO_SALT"
TISSUE_BANK_ENV_VAR = "TISSUE_BANK_PSEUDO_SALT"


def load():
    """Return ``(sri_salt, tissue_bank_salt)``; ValueError names any missing."""
    env.load_dotenv()
    missing = [
        name for name in (SRI_ENV_VAR, TISSUE_BANK_ENV_VAR) if not os.environ.get(name)
    ]
    if missing:
        raise ValueError(
            "%s not set: put it in .env (see .env.example)" % ", ".join(missing)
        )
    return os.environ[SRI_ENV_VAR], os.environ[TISSUE_BANK_ENV_VAR]
