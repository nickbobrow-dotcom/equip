#!/usr/bin/env python3
"""Нормализованные копии полей для поиска: цифры телефона, ключи ФИО и адреса.

Зачем: поиск упирался в SQL с LIKE — «+7 921 953-16-71» не совпадал с «9219531671»,
и кандидат до фильтра просто не доходил. Функций нормализации в sqlite нет, поэтому
копии считаются заранее и хранятся в самих таблицах. Идемпотентно, безопасно повторять.
"""
import os
import sqlite3
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
import config  # noqa: E402
config.load_env()
import equip_core as core  # noqa: E402

DB = config.db_path()
COLS = {
    "subscribers": [("phone_digits", "phone"), ("name_key", "name"), ("address_key", "address")],
    "assets": [("name_key", "name"), ("mac_key", "mac")],
    "devices": [("name_key", "name")],
    "onus": [("serial_key", "serial"), ("onu_mac_key", "onu_mac")],
}


def keys_of(value: str) -> str:
    return core.name_key(value)


def digits_of(value: str) -> str:
    return core.digits_only(value)


def main() -> int:
    dry = "--dry-run" in sys.argv
    conn = sqlite3.connect(DB, timeout=120)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=60000")
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    for table, cols in COLS.items():
        if table not in tables:
            print(f"{table}: таблицы нет — пропущено")
            continue
        have = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        for col, _src in cols:
            if col not in have:
                if dry:
                    print(f"{table}.{col}: добавили бы колонку")
                else:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} TEXT")
                    print(f"{table}.{col}: колонка добавлена")
        if dry:
            continue
        rows = conn.execute(f"SELECT rowid AS _rid, * FROM {table}").fetchall()
        for row in rows:
            sets, vals = [], []
            for col, src in cols:
                value = row[src] if src in row.keys() else None
                new = digits_of(value) if col == "phone_digits" else (
                    core.mac_key_value(value) if col.endswith("mac_key") else keys_of(value))
                if (row[col] if col in row.keys() else None) != new:
                    sets.append(f"{col}=?")
                    vals.append(new)
            if sets:
                conn.execute(f"UPDATE {table} SET {', '.join(sets)} WHERE rowid=?", (*vals, row["_rid"]))
        conn.commit()
        print(f"{table}: обновлено {len(rows)} строк")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_sub_phone_digits ON subscribers(phone_digits)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_sub_name_key ON subscribers(name_key)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_sub_address_key ON subscribers(address_key)")
    if "assets" in tables:
        conn.execute("CREATE INDEX IF NOT EXISTS idx_assets_mac_key ON assets(mac_key)")
    if "onus" in tables:
        conn.execute("CREATE INDEX IF NOT EXISTS idx_onus_serial_key ON onus(serial_key)")
    conn.commit()
    print("индексы готовы")
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
