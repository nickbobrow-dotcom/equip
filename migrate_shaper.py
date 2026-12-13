#!/usr/bin/env python3
"""Флаг «ограничивать скорость абонентов» у оборудования (шейпер на OLT).

Зачем: включение шейпера должно быть настройкой устройства, а не правкой скрипта.
Колонка `devices.shaper`: 1 — к этому устройству шейпер применяется, 0 — не применяется.

Идемпотентно: колонка добавляется один раз, включение делается только в момент её появления.
Сразу включается у 132 — там, где лимиты уже стоят; остальные головы включаются осознанно
из панели (галочка в карточке оборудования).
"""
import os
import sqlite3
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
import config  # noqa: E402
config.load_env()
DB = config.db_path()
COL = "shaper"
ENABLE_NOW = ("132",)          # устройства, где шейпер уже работает


def main() -> int:
    dry = "--dry-run" in sys.argv
    conn = sqlite3.connect(DB, timeout=120)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=60000")

    have = {r[1] for r in conn.execute("PRAGMA table_info(devices)")}
    added = COL not in have
    if added:
        if dry:
            print(f"devices.{COL}: добавили бы колонку")
        else:
            conn.execute(f"ALTER TABLE devices ADD COLUMN {COL} INTEGER NOT NULL DEFAULT 0")
            print(f"devices.{COL}: колонка добавлена (у всех выключено)")
    else:
        print(f"devices.{COL}: колонка уже есть")

    if dry:
        conn.close()
        return 0

    if added:
        for dev in ENABLE_NOW:
            cur = conn.execute(
                "UPDATE devices SET shaper=1 WHERE id=? AND pon_profile IS NOT NULL", (dev,))
            if cur.rowcount:
                print(f"устройство {dev}: шейпер включён")

    conn.commit()
    rows = conn.execute("SELECT id, name, shaper FROM devices WHERE shaper=1").fetchall()
    print("включён у:", ", ".join(f"{r['id']} {r['name'] or ''}".strip() for r in rows) or "(никого)")
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
