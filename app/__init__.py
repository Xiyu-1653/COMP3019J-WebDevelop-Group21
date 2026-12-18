# 创建 Flask 应用，配置会话签名密钥、注册各模块路由并加载首页数据。
"""Know Book website."""

import os
import secrets
from pathlib import Path

from dotenv import load_dotenv
from flask import Flask, render_template

ROOT = Path(__file__).resolve().parents[1]
DEVELOPMENT_SECRET = secrets.token_hex(32)


def create_app():
    from app.blueprints.account import account_bp
    from app.blueprints.auth import auth_bp
    from app.blueprints.catalogue import catalogue_bp
    from app.blueprints.desk import desk_bp
    from app.blueprints.reservations import reservations_bp
    from app.blueprints.reviews import reviews_bp
    from app.db import connect
    from app.services import catalogue_queries

    load_dotenv(ROOT / ".env")
    app = Flask(__name__)
    # 优先用环境变量中的密钥签名会话，开发时可使用进程内生成的随机密钥。
    app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY") or DEVELOPMENT_SECRET

    app.register_blueprint(auth_bp)
    app.register_blueprint(catalogue_bp)
    app.register_blueprint(account_bp)
    app.register_blueprint(reviews_bp)
    app.register_blueprint(desk_bp)
    app.register_blueprint(reservations_bp)

    # 禁止缓存 HTML 页面，减少退出后返回旧页面时显示个人信息的风险。
    @app.after_request
    def prevent_stale_pages(response):
        if response.mimetype == "text/html":
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/")
    def home():
        context = {}
        try:
            with connect() as connection, connection.cursor() as cursor:
                context["recent_titles"] = catalogue_queries.get_recently_added(cursor, limit=6)
                context["popular_titles"] = catalogue_queries.get_frequently_borrowed(cursor, limit=6)
        except Exception:
            pass
        return render_template("home.html", **context)

    return app
