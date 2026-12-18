"""Database package. Import surface is intentionally tiny.

    from db import get_conn, DB_PATH

Everything else lives in submodules.
"""
from .connection import get_conn
from .paths import DB_PATH, DATA_DIR, NAV_DIR, MAIL_DIR, LOGS_DIR

__all__ = ["get_conn", "DB_PATH", "DATA_DIR", "NAV_DIR", "MAIL_DIR", "LOGS_DIR"]