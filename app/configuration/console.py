"""Settings used by the production REPL helpers in ``console.py``."""

from decouple import config

# Optional doctor-email equality exclusion for the appointments-without-notes
# SQL helper. Empty default keeps the real address out of the tree; production
# sets this via env when that exclusion must remain active.
CONSOLE_EXCLUDED_DOCTOR_EMAIL = config("CONSOLE_EXCLUDED_DOCTOR_EMAIL", default="")
