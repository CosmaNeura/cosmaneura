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
# SHA-256 digests (see app/services/email_allowlist.py). Used only when
# ZOOM_PROD_OPEN_FOR_EVERYONE is off: production then keeps the built-in entry
# in app/services/zoom_webhooks.py plus these extras. See
# docs/ZOOM_BOT_ALLOWLIST_TEST_WINDOW.md.
ZOOM_PROD_EXTRA_EMAIL_DIGESTS = parse_digest_list(
    config("ZOOM_PROD_EXTRA_EMAIL_DIGESTS", default="", cast=str)
)

# Production everyone-on latch for the Zoom meeting bot (and the capture
# authorization paths that share zoom_bot_email_allowed). Default ON so the
# cutover needs no Terraform Plan/Apply. Set to false to restore today's
# allowlist (PROD_ZOOM_EMAIL_DIGESTS | ZOOM_PROD_EXTRA_EMAIL_DIGESTS) exactly —
# never an empty grant. Staging ignores this flag.
ZOOM_PROD_OPEN_FOR_EVERYONE = config(
    "ZOOM_PROD_OPEN_FOR_EVERYONE",
    default=True,
    cast=bool,
)

ZOOM_OAUTH_TOKEN_URL = "https://zoom.us/oauth/token"
