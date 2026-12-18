# 读取数据库配置并为各业务模块创建 MySQL 连接。
"""Shared MySQL connection and DATABASE_URL parsing for Know Book.

Scripts can import this module without starting the website. ``app/__init__.py``
does not import blueprints until ``create_app()`` is called.
"""

from __future__ import annotations

import os
from pathlib import Path
from urllib.parse import unquote, urlparse

import pymysql
from pymysql.cursors import DictCursor

ROOT = Path(__file__).resolve().parents[1]
ENV_FILE = ROOT / ".env"


# 从项目根目录读取数据库配置，保留环境中已有的值。
def load_env() -> None:
    if not ENV_FILE.exists():
        return
    for raw in ENV_FILE.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


# 校验 MySQL 地址，并还原用户名和密码中的转义字符。
def parse_database_url(url: str) -> dict:
    parsed = urlparse(url)
    if parsed.scheme not in {"mysql", "mysql+pymysql"}:
        raise SystemExit("DATABASE_URL must be a mysql:// or mysql+pymysql:// URL")
    if not parsed.hostname or not parsed.username:
        raise SystemExit("DATABASE_URL must include username and host")
    database = (parsed.path or "/knowbook").lstrip("/") or "knowbook"
    return {
        "host": parsed.hostname,
        "port": parsed.port or 3306,
        "user": unquote(parsed.username),
        "password": unquote(parsed.password or ""),
        "database": database,
    }


load_env()


# 每次调用新建连接，优先使用 DATABASE_URL，否则读取各项 DB_* 配置。
def connect():
    """Return a new connection using DATABASE_URL, or the DB_* variables."""
    database_url = os.environ.get("DATABASE_URL", "").strip()
    if database_url:
        return pymysql.connect(
            **parse_database_url(database_url),
            charset="utf8mb4",
            cursorclass=DictCursor,
        )
    return pymysql.connect(
        host=os.environ.get("DB_HOST", "127.0.0.1"),
        port=int(os.environ.get("DB_PORT", "3306")),
        user=os.environ.get("DB_USER", "knowbook"),
        password=os.environ["DB_PASSWORD"],
        database=os.environ.get("DB_NAME", "knowbook"),
        charset="utf8mb4",
        cursorclass=DictCursor,
    )
