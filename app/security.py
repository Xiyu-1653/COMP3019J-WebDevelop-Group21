# 生成和校验会话的 CSRF 令牌，并按请求类型返回表单或 JSON 错误。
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


# 首次显示表单时生成令牌，同一会话的多个标签页可以复用。
def account_csrf_token():
    """Return this session's token, creating it when a form is first rendered."""
    token = session.get(CSRF_SESSION_KEY)
    if not token:
        token = secrets.token_urlsafe(32)
        session[CSRF_SESSION_KEY] = token
    return token


# 根据请求的 Accept 头判断是否优先返回 JSON。
def wants_json():
    return request.accept_mimetypes.best == "application/json"


# 优先读取表单令牌，缺失时再取请求头，将取到的值与当前会话的令牌比对。
def csrf_is_valid():
    """True only when the request carries this session's token."""
    expected = session.get(CSRF_SESSION_KEY) or ""
    supplied = request.form.get(CSRF_FIELD) or request.headers.get(CSRF_HEADER) or ""
    if not expected or not supplied:
        return False
    return secrets.compare_digest(str(expected).encode(), str(supplied).encode())


# 校验失败时终止写入，按请求类型返回 JSON 或错误页。
def reject_csrf():
    """Refuse the write. The caller must not change any data after this."""
    if wants_json():
        return jsonify(ok=False, message=CSRF_MESSAGE), 400
    abort(400, description=CSRF_MESSAGE)
