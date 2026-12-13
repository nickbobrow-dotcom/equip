#!/usr/bin/env python3
"""Привязка устройств к справочнику адресов нового биллинга.

Адрес устройства берём не из текста, а по связке старой базы:
  billing_switch.switch_ulica -> billing_ulica -> billing_nasp   (н.п. + улица)
  billing_switch.switch_dom   -> billing_dom                     (дом + литера)
Выгрузка лежит в /etc/equip/addresses_147.json (её делает export_addresses_147.php на 147).

Дальше ищем этот адрес в справочнике нового биллинга (addr_address) по н.п./улице/дому
и пишем привязку в device_address. Текстовые поля devices.nasp/street/house заполняем
значениями из справочника — чтобы в интерфейсе был адрес как в биллинге, а не как в старой базе.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
import config  # noqa: E402
config.load_env()
import equip_core as core  # noqa: E402

MAP_PATH = config.env_value("EQUIP_ADDRESSES_MAP")[0]


def norm(text: str | None) -> str:
    t = (text or "").lower().replace("ё", "е")
    t = re.sub(r"\b(д|пос|п|с|рп|кп|снт|дер|г)\.?\s+", "", t)
    t = re.sub(r"[^0-9a-zа-я]+", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def load_map() -> dict:
    if not MAP_PATH:
        raise SystemExit("не задан EQUIP_ADDRESSES_MAP в .env")
    with open(MAP_PATH, encoding="utf-8") as fh:
        return json.load(fh)


def resolve(sw: dict, amap: dict) -> tuple[str | None, str | None, str | None]:
    """(н.п., улица, дом) для устройства по связкам старой базы."""
    ulica = amap["ulica"].get(sw.get("ulica") or "")
    nasp = amap["nasp"].get((ulica or {}).get("nasp") or "") if ulica else None
    dom = amap["dom"].get(sw.get("dom") or "") if sw.get("dom") else None
    house = None
    if dom:
        house = (dom.get("name") or "").strip()
        if dom.get("letter"):
            house = f"{house}{dom['letter'].strip()}"
    return ((nasp or {}).get("name"), (ulica or {}).get("name"), house)


def link(verbose: bool = False) -> dict:
    amap = load_map()
    conn = core.connect()
    ts = core.now()
    stats = {"high": 0, "medium": 0, "none": 0, "no_house": 0, "devices": 0}

    # справочник адресов целиком в память: 7 тыс. записей, сравнение делаем нормализованными
    # частями, иначе «д. Гостилицы» из биллинга и «д. Гостилицы» из старой базы расходятся на префиксах
    addr_rows = conn.execute(
        """SELECT id, name, nasp, street, house, address_type, mountpoint FROM addr_address""").fetchall()
    exact: dict[tuple, list] = {}
    by_street: dict[tuple, list] = {}
    for row in addr_rows:
        if not (row["name"] or "").strip():
            continue  # в справочнике есть 9 пустых записей — они не адреса
        key = (norm(row["nasp"]), norm(row["street"]), norm(row["house"]))
        exact.setdefault(key, []).append(row)
        by_street.setdefault((key[0], key[1]), []).append(row)

    # чистим только АВТОпривязки: ручные (из карточки устройства) не трогаем —
    # иначе вечерняя правка адреса затиралась бы ночной синхронизацией
    conn.execute("DELETE FROM device_address WHERE source='auto_by_147_address' OR source IS NULL")
    conn.commit()

    for dev in conn.execute("SELECT id, ip, name, nasp, street, house FROM devices"):
        stats["devices"] += 1
        manual = conn.execute("SELECT 1 FROM device_address WHERE device_id=? "
                              "AND source<>'auto_by_147_address' LIMIT 1", (dev["id"],)).fetchone()
        if manual:
            stats["manual"] = stats.get("manual", 0) + 1
            continue  # адрес выставлен человеком в карточке — не перебиваем
        sw = amap["switch"].get(dev["ip"])
        if not sw:
            stats["none"] += 1
            continue
        nasp, street, house = resolve(sw, amap)
        if not street and not house:
            stats["none"] += 1
            continue
        if not house:
            stats["no_house"] += 1
        key = (norm(nasp), norm(street), norm(house))
        rows, confidence = [], None
        if key in exact:
            rows, confidence = exact[key], "high"
        else:
            candidates = by_street.get((key[0], key[1]), [])
            if house:
                rows = [r for r in candidates if norm(r["house"]).startswith(key[2])]
            else:
                rows = list(candidates)
            if rows:
                confidence = "medium"
        if not rows:
            stats["none"] += 1
            if verbose:
                print(f"   нет адреса: {dev['ip']:16s} {dev['name'][:18]:18s} {nasp}/{street}/{house}")
            continue
        # для оборудования логичнее дом или монтажная точка, а не квартира
        rows = sorted(rows, key=lambda r: (0 if r["mountpoint"] else 1,
                                           0 if str(r["address_type"]) in ("102", "6", "0", "2", "7") else 1,
                                           len(r["name"])))
        best = rows[0]
        conn.execute(
            "UPDATE devices SET nasp=COALESCE(NULLIF(nasp,''),?), street=COALESCE(NULLIF(street,''),?),"
            " house=COALESCE(NULLIF(house,''),?) WHERE id=?",
            (best["nasp"] or nasp, best["street"] or street, best["house"] or house, dev["id"]))
        conn.execute("DELETE FROM device_address WHERE device_id=? AND source='auto_by_147_address'",
                     (dev["id"],))
        for row in rows[:5]:
            conn.execute(
                """INSERT INTO device_address(device_id, address_id, source, confidence, matched_at)
                   VALUES(?,?,?,?,?) ON CONFLICT(device_id, address_id) DO UPDATE SET
                     source=excluded.source, confidence=excluded.confidence, matched_at=excluded.matched_at""",
                (dev["id"], row["id"], "auto_by_147_address",
                 confidence if row["id"] == best["id"] else "low", ts))
        stats[confidence] += 1
        if verbose:
            print(f"   {dev['ip']:16s} {dev['name'][:18]:18s} -> {best['name']} ({confidence})")
    conn.commit()
    conn.close()
    return stats


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--verbose", action="store_true")
    args = ap.parse_args()
    stats = link(args.verbose)
    print("привязка адресов: " + ", ".join(f"{k}={v}" for k, v in stats.items()))
    conn = core.connect()
    for conf in ("high", "medium"):
        n = conn.execute(
            """SELECT COUNT(*) c FROM device_address da WHERE da.confidence=?""", (conf,)).fetchone()["c"]
        print(f"  связей с уверенностью {conf}: {n}")
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
