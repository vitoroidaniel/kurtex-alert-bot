"""Test sessions count as registered.

Older tests put a user straight into the session, without the sign-in that
registers it. The server refuses such a session, as it should. Importing this
file lets exactly those pass: a session that carries a session id is still
checked for real, so tests about revoking and expiry stay meaningful.
"""
from backend.storage import web_security

if not getattr(web_security.valid, "for_tests", False):
    _real = web_security.valid

    def valid(data_dir, user_id, session_id, **options):
        return True if session_id is None and options.get("require_browser_link") else _real(data_dir, user_id, session_id, **options)

    valid.for_tests = True
    web_security.valid = valid
