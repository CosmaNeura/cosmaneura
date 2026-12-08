from decouple import config

from app.services.email_allowlist import parse_digest_list

ZOOM_CLIENT_ID = config("ZOOM_CLIENT_ID", default="", cast=str)
ZOOM_CLIENT_SECRET = config("ZOOM_CLIENT_SECRET", default="", cast=str)
ZOOM_SECRET_TOKEN = config("ZOOM_SECRET_TOKEN", default="", cast=str)
ZOOM_REDIRECT_URI = config("ZOOM_REDIRECT_URI", default="", cast=str)
ZOOM_SUCCESS_REDIRECT = config("ZOOM_SUCCESS_REDIRECT", default="", cast=str)
ZOOM_WATCHDOG_ENABLED = config("ZOOM_WATCHDOG_ENABLED", default=False, cast=bool)
ZOOM_DURABLE_CAPTURE_BINDINGS_ENABLED = config(
    "ZOOM_DURABLE_CAPTURE_BINDINGS_ENABLED", default=False, cast=bool
)

# Extra production accounts allowed the Zoom meeting bot, as comma-separated
# SHA-256 digests (see app/services/email_allowlist.py). Unset or empty adds
# nobody: production keeps only the built-in entry in
# app/services/zoom_webhooks.py. See docs/ZOOM_BOT_ALLOWLIST_TEST_WINDOW.md.
ZOOM_PROD_EXTRA_EMAIL_DIGESTS = parse_digest_list(
    config("ZOOM_PROD_EXTRA_EMAIL_DIGESTS", default="", cast=str)
)

ZOOM_OAUTH_TOKEN_URL = "https://zoom.us/oauth/token"
