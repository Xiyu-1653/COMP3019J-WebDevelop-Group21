"""Session-bound CSRF checks for authentication and account writes.

The session key remains ``_account_csrf`` so the existing account forms keep
working. Other modules' blueprints are not forced through this check.
"""

import secrets

from flask import abort, jsonify, request, session

CSRF_SESSION_KEY = "_account_csrf"
CSRF_FIELD = "csrf_token"
CSRF_HEADER = "X-CSRF-Token"
CSRF_MESSAGE = "This page has expired. Refresh it before trying again."


def account_csrf_token():
    """Return this session's token, creating it when a form is first rendered."""
    token = session.get(CSRF_SESSION_KEY)
    if not token:
        token = secrets.token_urlsafe(32)
        session[CSRF_SESSION_KEY] = token
    return token


def wants_json():
    return request.accept_mimetypes.best == "application/json"


def csrf_is_valid():
    """True only when the request carries this session's token."""
    expected = session.get(CSRF_SESSION_KEY) or ""
    supplied = request.form.get(CSRF_FIELD) or request.headers.get(CSRF_HEADER) or ""
    if not expected or not supplied:
        return False
    return secrets.compare_digest(str(expected).encode(), str(supplied).encode())


def reject_csrf():
    """Refuse the write. The caller must not change any data after this."""
    if wants_json():
        return jsonify(ok=False, message=CSRF_MESSAGE), 400
    abort(400, description=CSRF_MESSAGE)
