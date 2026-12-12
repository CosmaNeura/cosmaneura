from decouple import config

# Server-side latch for DELETE /v1/me/account. Code default stays OFF;
# staging and production turn it on deliberately through non-secret config
# (API Container App only). Live production still needs founder Plan+Apply
# after the env flip merges.
ACCOUNT_SELF_DELETE_ENABLED = config(
    "ACCOUNT_SELF_DELETE_ENABLED", default=False, cast=bool
)
