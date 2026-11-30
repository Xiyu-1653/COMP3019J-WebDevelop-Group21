"""User & Account Management: personal loan records and renewal."""

import secrets
from decimal import Decimal

from flask import Blueprint, abort, current_app, flash, jsonify, redirect, render_template, request, session, url_for

from app.blueprints.auth import role_required
from common.db import connect

from borrow_return.renewal import (
    AccountError, get_reader_loans, load_reader_loans,
    load_renew_loan, renew_loan_for_reader,
)
from app.account_summary import load_reader_dashboard
from app import account_notices

account_bp = Blueprint("account", __name__)


def _wants_json():
    return request.accept_mimetypes.best == "application/json"


def account_csrf_token():
    if "_account_csrf" not in session:
        session["_account_csrf"] = secrets.token_urlsafe(32)
    return session["_account_csrf"]


@account_bp.app_context_processor
def account_template_helpers():
    return {"account_csrf_token": account_csrf_token}


@account_bp.before_request
def protect_account_actions():
    if request.method == "POST" and request.endpoint in {
        "account.renew_loan", "account.mark_notice_read", "account.mark_all_notices_read"
    } and session.get("user_id") and session.get("role") == "reader":
        token = request.form.get("csrf_token") or request.headers.get("X-CSRF-Token", "")
        if not secrets.compare_digest(str(session.get("_account_csrf", "")).encode(), str(token).encode()) or not token:
            if _wants_json():
                return jsonify(ok=False, message="This page has expired. Refresh it before trying again."), 400
            abort(400, description="This page has expired. Refresh it before trying again.")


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
    except AccountError as exc:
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
    message = f"Loan renewed. The due date was extended by {days} days."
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
    flash("Recording a fee payment is not implemented yet.")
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
