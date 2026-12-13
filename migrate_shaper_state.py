#!/usr/bin/env python3
"""Состояние шейпера: что уже стоит на головах (таблица shaper_state).

Зачем: частая проверка «не сменился ли тариф» должна быть дешёвой. Мы сравниваем свежий план
из биллинга (0.7 с, без обращения к голове) с этим состоянием и открываем telnet только когда
расхождение есть. Плюс таблица хранит, что и когда применено.

Идемпотентно: повторный запуск ничего не меняет.
"""
import os
import sqlite3
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
import config  # noqa: E402
config.load_env()
DB = config.db_path()


def main() -> int:
    dry = "--dry-run" in sys.argv
    conn = sqlite3.connect(DB, timeout=120)
    conn.execute("PRAGMA busy_timeout=60000")
    have = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='shaper_state'").fetchone()
    if have:
        print("shaper_state: таблица уже есть")
    elif dry:
        print("shaper_state: создали бы таблицу")
    else:
        conn.execute("""CREATE TABLE shaper_state (
                            device_id  INTEGER NOT NULL,
                            onu_index  INTEGER NOT NULL,
                            profile_id INTEGER NOT NULL,
                            applied_at TEXT,
                            PRIMARY KEY (device_id, onu_index))""")
        print("shaper_state: таблица создана")
    if not dry:
        conn.commit()
        n = conn.execute("SELECT COUNT(*) FROM shaper_state").fetchone()[0]
        print(f"записей в таблице: {n}")
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
