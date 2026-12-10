"""Fail closed if PostgreSQL is requested before application repository parity.

The current release supports SQLite only. Shadow migration tools use explicit
validation connections and do not import this runtime selection as a driver.
"""
import os


def require_supported_storage():
    selected = os.environ.get("KURTEX_STORAGE_ENGINE", "sqlite").strip().lower()
    if selected != "sqlite":
        raise RuntimeError(
            "Requested storage engine is not enabled for this application release. "
            "No SQLite fallback is permitted."
        )
    # Railway can inject a URL without the explicit engine selector. Refuse to
    # start rather than unexpectedly serving the old database in that situation.
    if os.environ.get("DATABASE_URL") or os.environ.get("KURTEX_DATABASE_URL"):
        raise RuntimeError(
            "A database URL is configured but PostgreSQL runtime parity is not "
            "enabled. Refusing to start against SQLite."
        )
    return selected
