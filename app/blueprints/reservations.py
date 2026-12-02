"""Reservation & Inventory Management: queue and collection."""

from flask import (
    Blueprint,
    flash,
    redirect,
    render_template,
    request,
    session,
    url_for,
)

from app.blueprints.auth import librarian_required, login_required
from app.integrations import load_reservations

reservations_bp = Blueprint("reservations", __name__)


@reservations_bp.get("/my/reservations")
@login_required
def my_reservations():
    reservations = load_reservations()
    if reservations is None:
        return render_template(
            "placeholder.html",
            heading="My reservations",
            module="Reservation & Inventory Management",
            detail="Queue position, cancellation and collection deadline go here. "
            "This page fills in when reservation_management is in the working tree.",
        )

    if not session.get("user_id"):
        flash("Please log in to see your reservations.")
        return redirect(url_for("auth.login"))
    if session.get("role") != "reader":
        flash("Reservations belong to reader accounts.")
        return redirect(url_for("reservations.reservation_history"))

    reservation_rows = []
    error = None
    try:
        with reservations["connect"]() as connection, connection.cursor() as cursor:
            reservations["expiration"].process_expired_reservations(cursor)
            reservations["expiration"].send_collection_reminders(cursor)
            reservation_rows = reservations["queue"].get_reader_reservations(
                cursor, session["user_id"]
            )
            connection.commit()
    except Exception as exc:
        error = str(exc)

    expired_rows = [row for row in reservation_rows if row["status"] == "expired"]
    reservation_rows = [row for row in reservation_rows if row["status"] != "expired"]

    has_active = any(
        row["status"] in ("waiting", "ready") for row in reservation_rows
    )
    return render_template(
        "reservations/index.html",
        reservation_rows=reservation_rows,
        expired_rows=expired_rows,
        has_active=has_active,
        error=error,
    )


RESERVATION_HISTORY_LIMIT = 200


@reservations_bp.get("/desk/reservations")
@librarian_required
def reservation_history():
    """Read-only list of reservation records, oldest first."""
    reservations = load_reservations()
    if reservations is None:
        return render_template(
            "placeholder.html",
            heading="Reservation history",
            module="Reservation & Inventory Management",
            detail="Reservation history fills in when reservation_management is in the working tree.",
        )

    status = request.args.get("status", "").strip()
    book = request.args.get("book", "").strip()
    reader = request.args.get("reader", "").strip()
    if status not in reservations["queue"].RESERVATION_STATUSES:
        status = ""

    rows = []
    error = None
    try:
        with reservations["connect"]() as connection, connection.cursor() as cursor:
            rows = reservations["queue"].get_reservation_history(
                cursor,
                status=status or None,
                book=book or None,
                reader=reader or None,
                limit=RESERVATION_HISTORY_LIMIT,
            )
    except Exception as exc:
        error = str(exc)

    return render_template(
        "reservations/history.html",
        rows=rows,
        status=status,
        book=book,
        reader=reader,
        limit=RESERVATION_HISTORY_LIMIT,
        error=error,
    )


@reservations_bp.get("/desk/reservations/history")
@librarian_required
def reservation_history_old():
    """Keep old links working: /desk/reservations/history -> /desk/reservations."""
    return redirect(
        url_for("reservations.reservation_history", **request.args.to_dict())
    )


@reservations_bp.post("/title/<int:title_id>/reserve")
@login_required
def place_hold(title_id):
    flash("Placing a reservation is not implemented yet.")
    return redirect(url_for("catalogue.title_detail", title_id=title_id))


def _cancel_reservations(reservation_ids):
    """Cancel the signed-in reader's reservations in one transaction."""
    reservations = load_reservations()
    if reservations is None:
        flash("Cancelling a reservation is not implemented yet.")
        return
    if session.get("role") != "reader":
        flash("Reservations belong to reader accounts.")
        return
    try:
        with reservations["connect"]() as connection, connection.cursor() as cursor:
            for reservation_id in reservation_ids:
                reservations["collection"].cancel_reservation(
                    cursor, reservation_id, session["user_id"]
                )
            connection.commit()
    except Exception as exc:
        flash(str(exc))
        return
    flash(f"Cancelled {len(reservation_ids)} reservation(s).")


@reservations_bp.post("/reservations/cancel")
@login_required
def cancel_selected():
    raw_ids = request.form.getlist("reservation_ids")
    reservation_ids = []
    for value in raw_ids:
        try:
            reservation_ids.append(int(value))
        except (TypeError, ValueError):
            continue
    if not reservation_ids:
        flash("Select at least one reservation to cancel.")
        return redirect(url_for("reservations.my_reservations"))
    _cancel_reservations(reservation_ids)
    return redirect(url_for("reservations.my_reservations"))


@reservations_bp.post("/reservations/<int:reservation_id>/cancel")
@login_required
def cancel(reservation_id):
    _cancel_reservations([reservation_id])
    return redirect(url_for("reservations.my_reservations"))


@reservations_bp.post("/desk/collect")
@librarian_required
def collect():
    reservations = load_reservations()
    if reservations is None:
        flash("Collecting a reserved copy is not implemented yet.")
        return redirect(url_for("desk.index"))

    reservation_id = request.form.get("reservation_id", type=int)
    librarian_id = request.form.get("librarian_id", type=int)
    loan_days = request.form.get("loan_days", type=int)
    if not reservation_id or not librarian_id or not loan_days:
        flash("Collection needs reservation_id, librarian_id and loan_days.")
        return redirect(url_for("desk.index"))
    try:
        with reservations["connect"]() as connection, connection.cursor() as cursor:
            reservations["collection"].collect_reservation(
                cursor, reservation_id, librarian_id, loan_days
            )
            connection.commit()
    except Exception as exc:
        flash(str(exc))
        return redirect(url_for("desk.index"))
    flash("Reserved copy collected.")
    return redirect(url_for("desk.index"))
