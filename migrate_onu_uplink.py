#!/usr/bin/env python3
"""Терминалы-магистрали текстом в карточке оборудования (`devices.onu_uplink`, `5:41`).

Добавляет колонку и переносит метки из `onu_marks`; `--drop` удаляет таблицу.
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


def main() -> int:
    conn = sqlite3.connect(DB, timeout=120)
    conn.execute("PRAGMA busy_timeout=60000")
    have = {r[1] for r in conn.execute("PRAGMA table_info(devices)")}
    if "onu_uplink" not in have:
        conn.execute("ALTER TABLE devices ADD COLUMN onu_uplink TEXT")
        print("devices.onu_uplink: колонка добавлена")
    else:
        print("devices.onu_uplink: колонка уже есть")
    marks = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='onu_marks'").fetchone()
    moved = 0
    if marks:
        for dev, in conn.execute("SELECT DISTINCT device_id FROM onu_marks").fetchall():
            pairs = []
            for pon_port, onu_no in conn.execute(
                    "SELECT o.pon_port, o.onu_no FROM onu_marks m "
                    "JOIN onus o ON o.device_id=m.device_id AND o.onu_index=m.onu_index "
                    "WHERE m.device_id=? AND m.usage='uplink' ORDER BY o.onu_index", (dev,)):
                nums = [int(x) for x in __import__("re").findall(r"\d+", str(pon_port or ""))]
                if nums and onu_no:
                    pairs.append(f"{nums[-1]}:{int(onu_no)}")
            if pairs:
                conn.execute("UPDATE devices SET onu_uplink=? WHERE id=?",
                             (",".join(pairs), dev))
                moved += len(pairs)
                print(f"  устройство {dev}: перенесено {', '.join(pairs)}")
        if "--drop" in sys.argv:
            conn.execute("DROP TABLE onu_marks")
            print("onu_marks: таблица удалена, источник правды — devices.onu_uplink")
        else:
            print("onu_marks: оставлена (удалить после того, как старые процессы закончат: --drop)")
    conn.commit()
    rows = conn.execute("SELECT id, ip, onu_uplink FROM devices WHERE COALESCE(onu_uplink,'')<>''").fetchall()
    print(f"терминалов-магистралей в базе: {moved}")
    for r in rows:
        print("   ", r)
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
