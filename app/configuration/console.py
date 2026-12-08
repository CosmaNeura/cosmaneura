"""Settings used by the production REPL helpers in ``console.py``."""

from decouple import config

# Required doctor-email equality exclusion for the appointments-without-notes
# SQL helper. Empty default keeps the real address out of the tree; the helper
# refuses to build that query until production sets this env var.
CONSOLE_EXCLUDED_DOCTOR_EMAIL = config("CONSOLE_EXCLUDED_DOCTOR_EMAIL", default="")
