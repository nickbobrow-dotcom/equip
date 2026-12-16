#!/usr/bin/env python3
"""Индексы по UPPER(mac) для карточки устройства и мониторинга.

Создаёт только отсутствующие expression-индексы; идемпотентно.
"""
import os
import sqlite3
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
import config  # noqa: E402
config.load_env()
DB = config.db_path()

# имя индекса, таблица, выражение
INDEXES = [
    ("idx_clients_mac_u", "clients", "UPPER(mac)"),
    ("idx_mac_seen_mac_u", "mac_seen", "UPPER(mac)"),
    ("idx_onus_mac_u", "onus", "UPPER(onu_mac)"),
    ("idx_mac_history_mac_u", "mac_history", "UPPER(mac)"),
]


def index_exists(conn, name: str, table: str, expr: str) -> bool:
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='index' AND name=?",
                    (name,)).fetchone():
        return True
    want = f"ON{table}({''.join(expr.split())})".upper()
    for (sql,) in conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='index' AND tbl_name=? AND sql IS NOT NULL",
            (table,)):
        norm = "".join(sql.split()).replace('"', "").replace("`", "").upper()
        if want in norm:
            return True
    return False


def main() -> int:
    conn = sqlite3.connect(DB, timeout=120)
    conn.execute("PRAGMA busy_timeout=60000")
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    created = skipped = 0
    for name, table, expr in INDEXES:
        if table not in tables:
            print(f"{name}: таблицы {table} нет — пропущено")
            continue
        if index_exists(conn, name, table, expr):
            skipped += 1
            continue
        conn.execute(f"CREATE INDEX IF NOT EXISTS {name} ON {table}({expr})")
        print(f"{name}: создан ({table} {expr})")
        created += 1
    conn.commit()
    conn.close()
    print(f"индексы: создано {created}, уже были {skipped}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
