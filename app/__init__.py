"""Know Book website shell. Module owners fill in blueprint logic later."""

import os
import secrets
from pathlib import Path

from dotenv import load_dotenv
from flask import Flask, render_template

from app.blueprints.account import account_bp
from app.blueprints.auth import auth_bp
from app.blueprints.catalogue import catalogue_bp
from app.blueprints.desk import desk_bp
from app.blueprints.reservations import reservations_bp
from app.blueprints.reviews import reviews_bp
from app.integrations import load_catalogue, loaded_modules

ROOT = Path(__file__).resolve().parents[1]
DEVELOPMENT_SECRET = secrets.token_hex(32)


def create_app():
    load_dotenv(ROOT / ".env")
    app = Flask(__name__)
    app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY") or DEVELOPMENT_SECRET

    app.register_blueprint(auth_bp)
    app.register_blueprint(catalogue_bp)
    app.register_blueprint(account_bp)
    app.register_blueprint(reviews_bp)
    app.register_blueprint(desk_bp)
    app.register_blueprint(reservations_bp)

    @app.after_request
    def prevent_stale_pages(response):
        """Authenticated pages must not be re-shown with an old red dot."""
        if response.mimetype == "text/html":
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/")
    def home():
        context = {"modules": loaded_modules()}
        catalogue = load_catalogue()
        if catalogue is not None:
            try:
                with catalogue["connect"]() as connection, connection.cursor() as cursor:
                    context["recent_titles"] = catalogue["queries"].get_recently_added(
                        cursor, limit=6
                    )
                    context["popular_titles"] = catalogue["queries"].get_frequently_borrowed(
                        cursor, limit=6
                    )
            except Exception:
                # Homepage must still render even if the database is down.
                pass
        return render_template("home.html", **context)

    return app
