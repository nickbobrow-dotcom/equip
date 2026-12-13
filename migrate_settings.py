#!/usr/bin/env python3
"""Таблица `settings` и срок хранения MAC (`mac_keep_days`, по умолчанию 90 дней).

Правят на странице «Обслуживание», читают уборки в `collect.py` и `olt.py`.
Идемпотентно.
"""
import os
import sqlite3
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
import config  # noqa: E402
config.load_env()
DB = config.db_path()
DEFAULTS = {
    "mac_keep_days": "90",      # сколько дней хранить историю мест MAC
}


def main() -> int:
    conn = sqlite3.connect(DB, timeout=120)
    conn.execute("PRAGMA busy_timeout=60000")
    conn.execute("""CREATE TABLE IF NOT EXISTS settings (
                        key   TEXT PRIMARY KEY,
                        value TEXT)""")
    added = []
    for key, val in DEFAULTS.items():
        cur = conn.execute("INSERT OR IGNORE INTO settings(key, value) VALUES(?,?)", (key, val))
        if cur.rowcount:
            added.append(key)
    conn.commit()
    rows = conn.execute("SELECT key, value FROM settings ORDER BY key").fetchall()
    print("settings:", ", ".join(f"{k}={v}" for k, v in rows) or "(пусто)")
    print("добавлено сейчас:", ", ".join(added) or "ничего")
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
