"""Book review pages. Readers write only their own reviews."""

from flask import (
    Blueprint,
    abort,
    current_app,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)

from app.services import account_reviews
from app.services.account_reviews import COMMENT_LIMIT, ReviewError
from app.blueprints.auth import login_required, role_required
from app.security import csrf_is_valid, reject_csrf, wants_json

reviews_bp = Blueprint("reviews", __name__)

UNAVAILABLE = "Reviews are temporarily unavailable. Please try again later."


@reviews_bp.before_request
def protect_review_writes():
    if request.method == "POST" and session.get("user_id") and not csrf_is_valid():
        return reject_csrf()
    return None


@reviews_bp.after_request
def private_review_response(response):
    response.headers["Cache-Control"] = "no-store"
    return response


def _redirect_target(title_id):
    """Only two known pages are accepted. The form cannot choose an open URL."""
    if request.form.get("return_to") == "mine":
        return url_for("reviews.my_reviews")
    if title_id:
        return url_for("reviews.title_reviews", title_id=title_id)
    return url_for("reviews.my_reviews")


def _view(data, form_error=None, draft_rating="", draft_comment=""):
    page = dict(data)
    page["can_write"] = session.get("role") == "reader" and not any(
        review["mine"] for review in page["reviews"]
    )
    return render_template(
        "reviews/title_reviews.html",
        data=page,
        form_error=form_error,
        draft_rating=draft_rating,
        draft_comment=draft_comment,
    )


def _redisplay_draft(title_id, message):
    try:
        data = account_reviews.load_title_reviews(title_id, session["user_id"])
    except Exception:
        current_app.logger.exception("Could not reload reviews after a rejected review")
        return render_template("reviews/title_reviews.html", data=None), 503
    if data is None:
        abort(404)
    comment = request.form.get("comment") or ""
    if len(comment) > COMMENT_LIMIT:
        comment = comment[:COMMENT_LIMIT]
    return _view(data, message, request.form.get("rating", ""), comment), 400


def _fail(error, title_id, keep_draft):
    status = error.status
    message = str(error)
    if wants_json():
        return jsonify(ok=False, message=message), status
    if status == 404:
        abort(404)
    if keep_draft and status == 400 and title_id:
        return _redisplay_draft(title_id, message)
    flash(message)
    return redirect(_redirect_target(title_id), code=303)


def _succeed(result, message, title_id):
    if wants_json():
        body = {"ok": True, "message": message}
        body.update(result)
        return jsonify(body)
    flash(message)
    review = result.get("review") or {}
    resolved = title_id or result.get("title_id") or review.get("title_id")
    return redirect(_redirect_target(resolved), code=303)


def _unavailable():
    if wants_json():
        return jsonify(ok=False, message=UNAVAILABLE), 503
    if request.form.get("return_to") == "mine":
        return render_template("reviews/my_reviews.html", reviews=None), 503
    return render_template("reviews/title_reviews.html", data=None), 503


def _run(action, message, title_id=None, keep_draft=False):
    try:
        result = action()
    except ReviewError as exc:
        return _fail(exc, title_id, keep_draft)
    except LookupError:
        return _fail(ReviewError("Review not found.", 404), title_id, False)
    except Exception:
        current_app.logger.exception("Review request failed")
        return _unavailable()
    return _succeed(result, message, title_id)


@reviews_bp.get("/titles/<int:title_id>/reviews")
@login_required
def title_reviews(title_id):
    try:
        data = account_reviews.load_title_reviews(title_id, session["user_id"])
    except Exception:
        current_app.logger.exception("Could not load title reviews")
        return render_template("reviews/title_reviews.html", data=None), 503
    if data is None:
        abort(404)
    return _view(data)


@reviews_bp.post("/titles/<int:title_id>/reviews")
@role_required("reader")
def create_review(title_id):
    """Save one review. A user_id submitted with the form is ignored."""

    def action():
        return account_reviews.create_review(
            session["user_id"],
            title_id,
            request.form.get("rating"),
            request.form.get("comment"),
        )

    return _run(action, "Review saved.", title_id, keep_draft=True)


@reviews_bp.get("/my/reviews")
@role_required("reader")
def my_reviews():
    try:
        reviews = account_reviews.load_my_reviews(session["user_id"])
    except Exception:
        current_app.logger.exception("Could not load reader reviews")
        return render_template("reviews/my_reviews.html", reviews=None), 503
    return render_template("reviews/my_reviews.html", reviews=reviews)


@reviews_bp.post("/reviews/<int:review_id>/edit")
@role_required("reader")
def edit_review(review_id):
    """Update one of the signed-in reader's own reviews."""

    def action():
        return account_reviews.update_review(
            session["user_id"],
            review_id,
            request.form.get("rating"),
            request.form.get("comment"),
        )

    return _run(action, "Review updated.")


@reviews_bp.post("/reviews/<int:review_id>/delete")
@role_required("reader")
def delete_review(review_id):
    """Delete one of the signed-in reader's own reviews."""

    def action():
        return account_reviews.delete_review(session["user_id"], review_id)

    return _run(action, "Review deleted.")
