"""Reservation & Inventory Management: queue and collection."""

from flask import (
    Blueprint,
    current_app,
    flash,
    redirect,
    render_template,
    request,
    session,
    url_for,
)

from app.blueprints.auth import librarian_required, login_required, role_required
from app.db import connect
from app.security import csrf_is_valid, reject_csrf
from app.services import (
    reservation_allocation as allocation,
    reservation_collection as collection,
    reservation_expiration as expiration,
    reservation_queue as queue,
)

reservations_bp = Blueprint("reservations", __name__)


# 把路由要用到的数据库连接函数和四个预约服务模块打包成字典返回。
def load_reservations():
    """Return the reservation services used by these routes."""
    return {
        "connect": connect,
        "queue": queue,
        "allocation": allocation,
        "collection": collection,
        "expiration": expiration,
    }


# 跳回管理员预约历史页，并带上当前的筛选条件和页码。
def _history_redirect():
    """Return to the reservation list with the current filters and page."""
    return redirect(
        url_for(
            "reservations.reservation_history",
            status=request.args.get("status", ""),
            book=request.args.get("book", ""),
            reader=request.args.get("reader", ""),
            page=request.args.get("page", 1, type=int) or 1,
        )
    )


# 读者“我的预约”页面：显示当前读者的预约，分成未处理和已处理两块。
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

    processed_rows = [
        row for row in reservation_rows
        if row["status"] in ("fulfilled", "cancelled", "expired")
    ]
    reservation_rows = [
        row for row in reservation_rows
        if row["status"] in ("waiting", "ready")
    ]

    has_active = bool(reservation_rows)
    return render_template(
        "reservations/index.html",
        reservation_rows=reservation_rows,
        processed_rows=processed_rows,
        has_active=has_active,
        error=error,
    )


# 管理员预约历史页每页显示的条数。
RESERVATION_PAGE_SIZE = 10


# 管理员预约历史页：按状态/书名/读者筛选，每页 10 条分页显示。
@reservations_bp.get("/desk/reservations")
@librarian_required
def reservation_history():
    """Read-only list of reservation records, newest first."""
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
    page = request.args.get("page", 1, type=int)
    if not page or page < 1:
        page = 1

    rows = []
    total = 0
    total_pages = 1
    error = None
    try:
        with reservations["connect"]() as connection, connection.cursor() as cursor:
            total = reservations["queue"].count_reservations(
                cursor,
                status=status or None,
                book=book or None,
                reader=reader or None,
            )
            total_pages = max(
                1, (total + RESERVATION_PAGE_SIZE - 1) // RESERVATION_PAGE_SIZE
            )
            page = min(page, total_pages)
            rows = reservations["queue"].get_reservation_history(
                cursor,
                status=status or None,
                book=book or None,
                reader=reader or None,
                limit=RESERVATION_PAGE_SIZE,
                offset=(page - 1) * RESERVATION_PAGE_SIZE,
            )
    except Exception as exc:
        error = str(exc)

    return render_template(
        "reservations/history.html",
        rows=rows,
        status=status,
        book=book,
        reader=reader,
        page=page,
        total=total,
        total_pages=total_pages,
        error=error,
    )


# 旧的历史页网址，重定向到新的 /desk/reservations 并保留筛选参数。
@reservations_bp.get("/desk/reservations/history")
@librarian_required
def reservation_history_old():
    """Keep old links working: /desk/reservations/history -> /desk/reservations."""
    return redirect(
        url_for("reservations.reservation_history", **request.args.to_dict())
    )


# 读者预约一本书：排到这本书队伍末尾，若正好有可借副本就立刻分给他。
@reservations_bp.post("/title/<int:title_id>/reserve")
@role_required("reader")
def place_hold(title_id):
    """Put the signed-in reader at the back of a title's FIFO queue."""
    if not csrf_is_valid():
        return reject_csrf()
    reservations = load_reservations()
    if reservations is None:
        flash("Placing a reservation is not implemented yet.")
        return redirect(url_for("catalogue.title_detail", title_id=title_id))

    ready = False
    try:
        with reservations["connect"]() as connection, connection.cursor() as cursor:
            cursor.execute("SELECT 1 FROM title WHERE title_id = %s", (title_id,))
            if cursor.fetchone() is None:
                flash("That title does not exist.")
                return redirect(url_for("catalogue.index"))

            cursor.execute(
                "SELECT 1 FROM reservation "
                "WHERE reader_id = %s AND title_id = %s "
                "AND status IN ('waiting', 'ready') LIMIT 1",
                (session["user_id"], title_id),
            )
            if cursor.fetchone() is not None:
                flash("You already have an open reservation for this title.")
                return redirect(url_for("reservations.my_reservations"))

            reservation_id = reservations["queue"].create_reservation(
                cursor, session["user_id"], title_id
            )

            # A copy is free right now, so hand it out in FIFO order.
            cursor.execute(
                "SELECT copy_id FROM copy "
                "WHERE title_id = %s AND status = 'available' "
                "ORDER BY copy_id LIMIT 1",
                (title_id,),
            )
            copy = cursor.fetchone()
            if copy is not None:
                reservations["allocation"].allocate_available_copy(
                    cursor, copy["copy_id"]
                )

            cursor.execute(
                "SELECT status FROM reservation WHERE reservation_id = %s",
                (reservation_id,),
            )
            row = cursor.fetchone()
            ready = row is not None and row["status"] == "ready"
            connection.commit()
    except Exception as exc:
        if getattr(exc, "args", (None,))[0] == 1062:
            flash("You already have an open reservation for this title.")
        else:
            flash(str(exc))
        return redirect(url_for("catalogue.title_detail", title_id=title_id))

    if ready:
        flash("This copy is ready for collection. Check your messages.")
    else:
        flash("Reservation placed. We will notify you when a copy is ready.")
    return redirect(url_for("reservations.my_reservations"))


# 逐条取消预约，每条单独提交，单条失败不影响其他预约。
def _cancel_reservations(reservation_ids):
    """Cancel each reservation separately so one failure does not block the rest."""
    reservations = load_reservations()
    if reservations is None:
        flash("Cancelling a reservation is not implemented yet.")
        return
    if session.get("role") != "reader":
        flash("Reservations belong to reader accounts.")
        return

    cancelled = 0
    errors = []
    for reservation_id in reservation_ids:
        try:
            with reservations["connect"]() as connection, connection.cursor() as cursor:
                reservations["collection"].cancel_reservation(
                    cursor, reservation_id, session["user_id"]
                )
                connection.commit()
        except Exception as exc:
            errors.append(str(exc))
        else:
            cancelled += 1

    if cancelled:
        flash(f"Cancelled {cancelled} reservation(s).")
    for message in errors:
        flash(message)


# 取消读者勾选的多条预约。
@reservations_bp.post("/reservations/cancel")
@login_required
def cancel_selected():
    if not csrf_is_valid():
        return reject_csrf()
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


# 取消指定的单条预约。
@reservations_bp.post("/reservations/<int:reservation_id>/cancel")
@login_required
def cancel(reservation_id):
    if not csrf_is_valid():
        return reject_csrf()
    _cancel_reservations([reservation_id])
    return redirect(url_for("reservations.my_reservations"))


# 管理员确认领取：调用借还模块把预留副本正式借给读者。
@reservations_bp.post("/desk/collect")
@librarian_required
def collect():
    from app.services.circulation_collection import collect as collect_copy
    from app.services.circulation_service import DeskError

    if not csrf_is_valid():
        return reject_csrf()
    reservation_id = request.form.get("reservation_id", type=int)
    if reservation_id is None or reservation_id <= 0:
        flash("Please select a valid reservation.")
        return _history_redirect()
    try:
        collect_copy(reservation_id, session["user_id"])
    except DeskError as exc:
        flash(str(exc))
    except Exception:
        current_app.logger.exception("Reservation checkout failed")
        flash("Could not confirm collection. Refresh the reservation list before retrying.")
    else:
        flash("Reserved copy collected.")
    return _history_redirect()


# 管理员替读者取消预约。
@reservations_bp.post("/desk/reservations/<int:reservation_id>/cancel")
@librarian_required
def cancel_for_reader(reservation_id):
    """Cancel a reservation on the reader's behalf."""
    if not csrf_is_valid():
        return reject_csrf()
    reservations = load_reservations()
    try:
        with reservations["connect"]() as connection, connection.cursor() as cursor:
            reservations["collection"].cancel_reservation_as_librarian(
                cursor, reservation_id
            )
            connection.commit()
    except collection.ReservationError as exc:
        flash(str(exc))
    except Exception:
        current_app.logger.exception("Librarian reservation cancellation failed")
        flash("Could not cancel the reservation. Refresh the list before retrying.")
    else:
        flash("Reservation cancelled.")
    return _history_redirect()


# 管理员延长待领取预约的领取期限（1~30 天）。
@reservations_bp.post("/desk/reservations/<int:reservation_id>/extend")
@librarian_required
def extend_reservation(reservation_id):
    """Add days to a ready reservation's collection deadline."""
    if not csrf_is_valid():
        return reject_csrf()
    days = request.form.get("days", 3, type=int)
    if days is None or days < 1 or days > 30:
        flash("Choose between 1 and 30 extra days.")
        return _history_redirect()
    reservations = load_reservations()
    try:
        with reservations["connect"]() as connection, connection.cursor() as cursor:
            new_deadline = reservations["collection"].extend_collection_deadline(
                cursor, reservation_id, days
            )
            connection.commit()
    except collection.ReservationError as exc:
        flash(str(exc))
    except Exception:
        current_app.logger.exception("Reservation extension failed")
        flash("Could not extend the reservation. Refresh the list before retrying.")
    else:
        flash(f"Collection deadline extended to {new_deadline}.")
    return _history_redirect()
