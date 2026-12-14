#!/usr/bin/env python3
"""Догоняет схему существующей базы до свежего schema.sql.

Нужна для установок, созданных до того, как schema.sql догнал код: добавляет
недостающие колонки и таблицы. Идемпотентна; на актуальной базе ничего не меняет.
"""
import os
import sqlite3
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
import config  # noqa: E402
config.load_env()
import assets  # noqa: E402

DB = config.db_path()

COLUMNS = {
    "devices": [
        ("note", "TEXT"),
        ("uptime", "INTEGER"),
        ("sensor", "TEXT"),
        ("access_login", "TEXT"),
        ("access_proto", "TEXT"),
        ("access_secret", "TEXT"),
        ("access_ok", "INTEGER"),
        ("access_checked_at", "TEXT"),
        ("access_note", "TEXT"),
        ("access_password", "TEXT"),
        ("name_key", "TEXT"),
        ("shaper", "INTEGER NOT NULL DEFAULT 0"),
        ("onu_uplink", "TEXT"),
    ],
    "ports": [
        ("in_errors", "INTEGER"),
        ("out_errors", "INTEGER"),
        ("last_change", "INTEGER"),
    ],
    "onus": [
        ("serial_key", "TEXT"),
        ("onu_mac_key", "TEXT"),
    ],
    "subscribers": [
        ("phone_digits", "TEXT"),
        ("name_key", "TEXT"),
        ("address_key", "TEXT"),
    ],
}

TABLES = {
    "lease82": """
        CREATE TABLE IF NOT EXISTS lease82 (
            mac        TEXT PRIMARY KEY,
            ip         TEXT,
            device_id  INTEGER,
            onu_index  INTEGER,
            serial     TEXT,
            onuid      INTEGER,
            vlan       INTEGER,
            cid        TEXT,
            hostname   TEXT,
            seen_at    TEXT
        )""",
    "opt82_heads": """
        CREATE TABLE IF NOT EXISTS opt82_heads (
            rid       TEXT PRIMARY KEY,
            device_id INTEGER,
            seen_at   TEXT
        )""",
    "shaper_state": """
        CREATE TABLE IF NOT EXISTS shaper_state (
            device_id  INTEGER NOT NULL,
            onu_index  INTEGER NOT NULL,
            profile_id INTEGER NOT NULL,
            applied_at TEXT,
            PRIMARY KEY (device_id, onu_index)
        )""",
}


def main() -> int:
    conn = sqlite3.connect(DB, timeout=120)
    conn.execute("PRAGMA busy_timeout=60000")
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    added: list[str] = []
    for table, cols in COLUMNS.items():
        if table not in tables:
            continue
        have = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        for name, ddl in cols:
            if name not in have:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")
                added.append(f"{table}.{name}")
    for name, ddl in TABLES.items():
        if name not in tables:
            conn.execute(ddl)
            added.append(f"таблица {name}")
    if "assets" not in tables:
        assets.ensure_assets(conn)
        added.append("таблица assets")
    else:
        have = {r[1] for r in conn.execute("PRAGMA table_info(assets)")}
        for name in ("name_key", "mac_key"):
            if name not in have:
                conn.execute(f"ALTER TABLE assets ADD COLUMN {name} TEXT")
                added.append(f"assets.{name}")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_assets_mac_key ON assets(mac_key)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_onus_serial_key ON onus(serial_key)")
    conn.execute("CREATE INDEX IF NOT EXISTS lease82_dev ON lease82(device_id, onu_index)")
    conn.commit()
    conn.close()
    print("schema_gaps:", ", ".join(added) if added else "нечего добавлять")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
