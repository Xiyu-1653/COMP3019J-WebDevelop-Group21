# 处理登录和退出，管理会话有效期，并为其他模块提供登录和角色检查。
"""User & Account Management: login, logout and access checks."""

from datetime import timedelta
from functools import wraps
from urllib.parse import unquote, urlsplit

from flask import (
    Blueprint,
    current_app,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from werkzeug.security import check_password_hash

from app.services.account_notices import unread_count
from app.security import CSRF_MESSAGE, account_csrf_token, csrf_is_valid, reject_csrf
from app.db import connect

auth_bp = Blueprint("auth", __name__)


# 逐层解码登录后的跳转地址，拒绝藏在编码里的外部链接。
def _safe_next(value):
    if not value:
        return None
    decoded = value
    # Reject encoded browser separators as well as literal external URLs.
    for _ in range(5):
        if (not decoded.startswith("/") or decoded.startswith("//")
                or "\\" in decoded or any(ord(char) < 32 or ord(char) == 127 for char in decoded)):
            return None
        parsed = urlsplit(decoded)
        if parsed.scheme or parsed.netloc:
            return None
        expanded = unquote(decoded)
        if expanded == decoded:
            return value
        decoded = expanded
    return None


# 没有指定返回地址时，馆员进入工作台，读者进入个人主页。
def _landing_page():
    return url_for("desk.index" if session.get("role") == "librarian" else "account.dashboard")


# 登录过期时，普通页面保留原查询条件，异步请求返回登录链接。
def login_required(view):
    """Send anonymous visitors to /login. Week 5 session style, not Flask-Login."""

    @wraps(view)
    def wrapped(*args, **kwargs):
        if not session.get("user_id"):
            if request.accept_mimetypes.best == "application/json":
                return jsonify(ok=False, message="Your session has expired. Please sign in again.",
                               login_url=url_for("auth.login", next=url_for("account.dashboard"))), 401
            if request.method in ("GET", "HEAD"):
                next_url = request.full_path if request.query_string else request.path
                flash("Please log in.")
            else:
                # Never replay a write as GET after the user signs in again.
                next_url = url_for("account.dashboard")
                flash("Please log in again, then retry your action.")
            return redirect(url_for("auth.login", next=next_url))
        return view(*args, **kwargs)

    return wrapped


# 先检查登录状态，再按会话中的角色限制访问。
def role_required(*roles):
    """Require an authenticated user whose role is one of ``roles``."""

    def decorator(view):
        @wraps(view)
        @login_required
        def wrapped(*args, **kwargs):
            if session.get("role") not in roles:
                if request.accept_mimetypes.best == "application/json":
                    return jsonify(ok=False, message="You do not have permission to perform this action."), 403
                flash("You do not have permission to view that page.")
                if session.get("role") == "librarian":
                    return redirect(url_for("desk.index"))
                return redirect(url_for("catalogue.index"))
            return view(*args, **kwargs)

        return wrapped

    return decorator


# 库存管理等馆员专用页面共用这个权限检查。
def librarian_required(view):
    return role_required("librarian")(view)


# 每次请求刷新会话，连续 60 分钟没有操作就需要重新登录。
@auth_bp.record_once
def _configure_sessions(state):
    state.app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(minutes=60)
    state.app.config["SESSION_REFRESH_EACH_REQUEST"] = True


# 让模板里的登录、退出和账户表单共用当前会话的令牌。
@auth_bp.app_context_processor
def inject_csrf_token():
    return {"account_csrf_token": account_csrf_token}


# 给导航栏提供当前用户信息，仅读者需要查询未读通知数。
@auth_bp.app_context_processor
def inject_current_user():
    if not session.get("user_id"):
        return {"current_user": None, "unread_notifications": 0}
    unread = 0
    if session.get("role") == "reader":
        try:
            unread = unread_count(session["user_id"])
        except Exception:
            # The header must still render when the notice count cannot be read.
            unread = 0
    return {
        "current_user": {
            "user_id": session.get("user_id"),
            "username": session.get("username"),
            "role": session.get("role"),
            "reader_category": session.get("reader_category"),
        },
        "unread_notifications": unread,
    }


# 用参数传入用户名，避免把输入内容当成 SQL 执行。
def _find_user(username):
    with connect() as connection, connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT user_id, username, password_hash, role, reader_category
            FROM user
            WHERE username = %s
            """,
            (username,),
        )
        return cursor.fetchone()


# 已登录用户直接返回目标页面，避免重复登录。
@auth_bp.get("/login")
def login():
    next_url = _safe_next(request.args.get("next")) or ""
    if session.get("user_id"):
        return redirect(next_url or _landing_page())
    return render_template("auth/login.html", username="", next_url=next_url)


# 先检查令牌和输入长度，通过密码验证后再建立登录会话。
@auth_bp.post("/login")
def login_submit():
    username = request.form.get("username", "").strip()
    password = request.form.get("password", "")
    next_url = _safe_next(request.form.get("next") or request.args.get("next")) or ""
    if not csrf_is_valid():
        flash(CSRF_MESSAGE)
        return render_template("auth/login.html", username=username[:50], next_url=next_url), 400
    if not username or not password or len(username) > 50 or len(password) > 1024:
        flash("Enter a username (up to 50 characters) and password (up to 1024 characters).")
        return render_template("auth/login.html", username=username[:50], next_url=next_url), 400
    try:
        user = _find_user(username)
    except Exception:
        current_app.logger.exception("Login user lookup failed")
        flash("Sign-in is temporarily unavailable. Please try again later.")
        return render_template("auth/login.html", username=username, next_url=next_url), 503

    password_matches = False
    if user:
        password_matches = check_password_hash(user["password_hash"], password)
    if not password_matches:
        flash("Username or password is incorrect.")
        return render_template("auth/login.html", username=username, next_url=next_url), 401

    session.clear()
    session.permanent = True
    session["user_id"] = user["user_id"]
    session["username"] = user["username"]
    session["role"] = user["role"]
    session["reader_category"] = user["reader_category"]
    current_app.logger.info("login success user_id=%s", user["user_id"])

    if next_url:
        return redirect(next_url, code=303)
    return redirect(_landing_page(), code=303)


# 验证退出请求后只清除当前浏览器的会话。
@auth_bp.post("/logout")
def logout():
    if not csrf_is_valid():
        return reject_csrf()
    session.clear()
    flash("You have been logged out.")
    return redirect(url_for("home"), code=303)
