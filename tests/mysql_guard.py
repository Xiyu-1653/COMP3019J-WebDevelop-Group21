"""Refuse real-database tests unless they target a dedicated test database."""

import os
import unittest
from pathlib import Path

import pymysql


def selected(flag, url_env):
    return os.environ.get(flag) == "1" and bool(os.environ.get(url_env, "").strip())


def activate_test_database(flag, url_env):
    """Point DATABASE_URL at the dedicated test database and return a restore callback.

    The database name must contain ``test`` and must differ from the application
    database. Schema is created only when the test database has no tables.
    Existing databases are never dropped or reset.
    """
    from app.db import load_env, parse_database_url
    from scripts.init_db import split_sql

    if not selected(flag, url_env):
        raise unittest.SkipTest(
            f"Set {flag}=1 and {url_env} to a dedicated test database."
        )
    load_env()
    test_url = os.environ[url_env].strip()
    app_url = os.environ.get("DATABASE_URL", "").strip()
    test_name = parse_database_url(test_url)["database"]
    app_name = parse_database_url(app_url)["database"] if app_url else ""
    if test_name == app_name or "test" not in test_name.lower():
        raise unittest.SkipTest(
            "Refusing to run database tests against the application database."
        )
    root = Path(__file__).resolve().parents[1]
    try:
        _ensure_schema(parse_database_url(test_url), split_sql, root)
    except pymysql.err.OperationalError as exc:
        raise unittest.SkipTest(
            f"Dedicated test database is not available (MySQL {exc.args[0]})."
        ) from exc
    previous = os.environ.get("DATABASE_URL")
    os.environ["DATABASE_URL"] = test_url

    def restore():
        if previous is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = previous

    return restore


def _ensure_schema(cfg, split_sql, root):
    name = cfg["database"].replace("`", "")
    admin = {key: value for key, value in cfg.items() if key != "database"}
    try:
        connection = pymysql.connect(**admin, database=name, charset="utf8mb4")
    except pymysql.err.OperationalError as exc:
        if exc.args[0] != 1049:
            raise
        connection = pymysql.connect(**admin, charset="utf8mb4")
        with connection.cursor() as cursor:
            cursor.execute(
                f"CREATE DATABASE `{name}` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
            )
        connection.commit()
        connection.close()
        connection = pymysql.connect(**admin, database=name, charset="utf8mb4")
    with connection.cursor() as cursor:
        cursor.execute("SHOW TABLES LIKE 'title'")
        if cursor.fetchone() is None:
            schema = (root / "database" / "01_schema.sql").read_text(encoding="utf-8")
            for statement in split_sql(schema):
                cursor.execute(statement)
        cursor.execute("SELECT COUNT(*) AS n FROM system_config")
        if cursor.fetchone()[0] == 0:
            cursor.execute(
                "INSERT INTO system_config (config_key, config_value) VALUES "
                "('overdue_fee_amount', '5.00'), ('collection_window_days', '3')"
            )
        connection.commit()
    connection.close()
