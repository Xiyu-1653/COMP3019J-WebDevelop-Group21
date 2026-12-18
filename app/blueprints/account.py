# 处理个人主页、借阅续借、费用、通知和账户设置的页面请求与表单提交。
"""User & Account Management: personal loan records and renewal."""

from decimal import Decimal

from flask import Blueprint, abort, current_app, flash, jsonify, redirect, render_template, request, session, url_for

from app.services.account_settings import PasswordError, load_account, update_password
from app.blueprints.auth import login_required, role_required
from app.security import csrf_is_valid, reject_csrf, wants_json as _wants_json
from app.db import connect
from app.services.circulation_transactions import DatabaseBusyError

from app.services.circulation_renewal import (
    AccountError, get_reader_loans, load_reader_loans,
    load_renew_loan, renew_loan_for_reader,
)
from app.services.account_summary import load_reader_dashboard
from app.services import account_notices

account_bp = Blueprint("account", __name__)

PROTECTED_POSTS = frozenset({
    "account.renew_loan",
    "account.mark_notice_read",
    "account.mark_all_notices_read",
    "account.change_password",
    "account.pay_fee",
})


# 对已登录用户的指定 POST 操作校验令牌，未登录请求交给登录检查处理。
@account_bp.before_request
def protect_account_actions():
    """Reject signed-in account writes that do not carry this session's token."""
    if request.method != "POST" or request.endpoint not in PROTECTED_POSTS:
        return None
    if session.get("user_id") and not csrf_is_valid():
        return reject_csrf()
    return None


# 禁止缓存账户页面和 JSON，避免切换账号后沿用上一位用户的数据。
@account_bp.after_request
def private_account_response(response):
    response.headers["Cache-Control"] = "no-store"
    return response

FEE_QUERY = """
    SELECT
        f.fee_id,
        f.amount,
        f.reason,
        f.status,
        f.created_at,
        l.loan_id,
        t.title_id,
        t.title
    FROM fee AS f
    JOIN loan AS l USING (loan_id)
    JOIN copy AS c USING (copy_id)
    JOIN title AS t USING (title_id)
    WHERE l.reader_id = %s
    ORDER BY f.created_at DESC, f.fee_id DESC
"""


def get_reader_fees(cursor, reader_id):
    """Return fee rows that belong to one reader only."""
    cursor.execute(FEE_QUERY, (reader_id,))
    return [dict(row) for row in cursor.fetchall() or ()]


def load_reader_fees(reader_id):
    with connect() as connection, connection.cursor() as cursor:
        return get_reader_fees(cursor, reader_id)


# 只按会话中的读者编号加载个人主页，忽略网址里传入的身份。
@account_bp.get("/my")
@role_required("reader")
def dashboard():
    try:
        data = load_reader_dashboard(session["user_id"])
    except Exception:
        current_app.logger.exception("Could not load reader dashboard")
        return render_template("account/dashboard.html", data=None), 503
    return render_template("account/dashboard.html", data=data)


@account_bp.get("/my/loans")
@role_required("reader")
def loans():
    error = None
    current_loans = []
    past_loans = []
    try:
        current_loans, past_loans = load_reader_loans(session["user_id"])
    except Exception:
        current_app.logger.exception("Could not load reader account records")
        error = "Please try again later."
    return render_template(
        "account/loans.html",
        current_loans=current_loans,
        past_loans=past_loans,
        error=error,
    )


@account_bp.get("/my/fees")
@role_required("reader")
def fees():
    error = None
    fee_rows = []
    try:
        fee_rows = load_reader_fees(session["user_id"])
    except Exception:
        current_app.logger.exception("Could not load reader account records")
        error = "Please try again later."
    unpaid = [row for row in fee_rows if row["status"] == "unpaid"]
    total = sum((Decimal(str(row["amount"])) for row in unpaid), Decimal("0"))
    return render_template("account/fees.html", fee_rows=fee_rows, error=error,
                           unpaid_count=len(unpaid), unpaid_amount=total)


@account_bp.get("/my/notices")
@role_required("reader")
def notices():
    try:
        data = account_notices.load_notices(session["user_id"], request.args.get("page", 1, type=int))
    except Exception:
        current_app.logger.exception("Could not load reader notices")
        return render_template("account/notices.html", data=None), 503
    return render_template("account/notices.html", data=data)


@account_bp.get("/my/notices/count")
@role_required("reader")
def notice_count():
    try:
        return jsonify(unread=account_notices.unread_count(session["user_id"]))
    except Exception:
        current_app.logger.exception("Could not load unread count")
        return jsonify(message="Unread count is temporarily unavailable."), 503


@account_bp.get("/my/notices/<int:notification_id>/reservation")
@role_required("reader")
def notice_reservation(notification_id):
    try:
        notice = account_notices.notice_reservation(session["user_id"], notification_id)
    except Exception:
        current_app.logger.exception("Could not load notice reservation")
        return render_template("account/notice_reservation.html", notice=None), 503
    if notice is None:
        abort(404)
    return render_template("account/notice_reservation.html", notice=notice)


@account_bp.post("/loans/<int:loan_id>/renew")
@role_required("reader")
def renew_loan(loan_id):
    try:
        days = load_renew_loan(
            loan_id,
            session["user_id"],
            session.get("reader_category"),
        )
    except LookupError:
        if _wants_json():
            return jsonify(ok=False, message="You cannot renew this loan."), 403
        abort(403)
    except (AccountError, DatabaseBusyError) as exc:
        if _wants_json():
            return jsonify(ok=False, message=str(exc)), 409
        flash(str(exc))
        return redirect(url_for("account.loans"))
    except Exception:
        current_app.logger.exception("Loan renewal failed")
        if _wants_json():
            return jsonify(ok=False, uncertain=True, message="Could not confirm renewal. Refresh your loans before retrying."), 503
        flash("Could not renew your loan. Please try again later.")
        return redirect(url_for("account.loans"))
    message = ("Loan renewed until the end of your graduation date." if days is None
               else f"Loan renewed. The due date was extended by {days} days.")
    if _wants_json():
        # The service has already committed. A failed follow-up read must never
        # turn a successful renewal into a retryable write.
        due_at = None
        try:
            current, _history = load_reader_loans(session["user_id"])
            loan = next((row for row in current if int(row["loan_id"]) == loan_id), None)
            if loan:
                due_at = str(loan["due_at"])
        except Exception:
            current_app.logger.exception("Renewal committed; could not reload due date")
        return jsonify(ok=True, message=message, due_at=due_at)
    flash(message)
    return redirect(url_for("account.loans"))


@account_bp.post("/fees/<int:fee_id>/pay")
@role_required("librarian")
def pay_fee(fee_id):
    from app.services.circulation_fees import FeePaymentError, record_payment

    try:
        changed = record_payment(fee_id, session["user_id"])
    except FeePaymentError as exc:
        flash(str(exc))
    except Exception:
        current_app.logger.exception("Could not record fee payment")
        flash("Could not confirm payment. Refresh the fee list before retrying.")
    else:
        if changed:
            flash("Offline payment recorded. The fee is now paid.")
        else:
            flash("This fee has already been paid.")
    return redirect(url_for("desk.overdue"))


@account_bp.post("/notices/<int:notification_id>/read")
@role_required("reader")
def mark_notice_read(notification_id):
    return _mark_notices_read(notification_id)


@account_bp.post("/my/notices/read-all")
@role_required("reader")
def mark_all_notices_read():
    return _mark_notices_read()


def _mark_notices_read(notification_id=None):
    try:
        account_notices.mark_read(session["user_id"], notification_id)
    except LookupError:
        if _wants_json():
            return jsonify(ok=False, message="Notice not found."), 404
        abort(404)
    except Exception:
        current_app.logger.exception("Could not mark reader notices read")
        if _wants_json():
            return jsonify(ok=False, message="Could not update notices. Please refresh and try again."), 503
        flash("Could not update notices. Please try again later.")
        return redirect(url_for("account.notices"))
    if _wants_json():
        return jsonify(ok=True, message="All notices marked as read." if notification_id is None else "Notice marked as read.")
    flash("All notices marked as read." if notification_id is None else "Notice marked as read.")
    return redirect(url_for("account.notices", page=request.form.get("page", 1, type=int)), code=303)


# 改密失败时，异步请求返回错误信息，普通表单重新加载账户资料。
def _settings_failure(message, status):
    if _wants_json():
        return jsonify(ok=False, message=message), status
    try:
        profile = load_account(session["user_id"])
    except Exception:
        current_app.logger.exception("Could not reload account settings")
        return render_template("account/settings.html", profile=None, form_error=message), 503
    if profile is None:
        abort(404)
    return render_template("account/settings.html", profile=profile, form_error=message), status


# 读者和馆员都可以查看自己的设置，账户不存在时单独处理。
@account_bp.get("/my/settings")
@login_required
def settings():
    """Show the signed-in user's own account details."""
    try:
        profile = load_account(session["user_id"])
    except Exception:
        current_app.logger.exception("Could not load account settings")
        return render_template("account/settings.html", profile=None), 503
    if profile is None:
        abort(404)
    return render_template("account/settings.html", profile=profile)


# 用会话中的用户编号改密，表单不能指定其他账户。
@account_bp.post("/my/settings/password")
@login_required
def change_password():
    """Change the signed-in user's password. A submitted user_id is ignored."""
    try:
        update_password(
            session["user_id"],
            request.form.get("current_password", ""),
            request.form.get("new_password", ""),
            request.form.get("confirm_password", ""),
        )
    except PasswordError as exc:
        if exc.status == 404:
            if _wants_json():
                return jsonify(ok=False, message=str(exc)), 404
            abort(404)
        return _settings_failure(str(exc), exc.status)
    except Exception:
        current_app.logger.exception("Password change failed")
        return _settings_failure("Could not update your password. Please try again later.", 503)
    if _wants_json():
        return jsonify(ok=True, message="Password updated.")
    flash("Password updated.")
    return redirect(url_for("account.settings"), code=303)
