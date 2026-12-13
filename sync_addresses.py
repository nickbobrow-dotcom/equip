#!/usr/bin/env python3
"""Справочник адресов из нового биллинга + привязка адресов установки устройств.

Источник (API нового биллинга, тот же вход, что у остальных скриптов):
  cat_address.address.get  ->  [{id, address_type, building_id, name, number, mountpoint}]
Название выглядит так: «д. Гостилицы, Центральная, д. 5, кв. 12» — разбираю его на части,
чтобы искать по н.п./улице/дому, а не сравнивать строки целиком.

  sync_addresses.py            # только справочник
  sync_addresses.py --link     # справочник + привязка устройств
"""
from __future__ import annotations

import argparse
import http.cookiejar
import json
import os
import re
import ssl
import sys
import urllib.parse
import urllib.request

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
import config  # noqa: E402
config.load_env()
import equip_core as core  # noqa: E402

SUPPORT_DIR = os.environ.get("EQUIP_SUPPORT_DIR") or "/root/vntel-support/scripts/bill"

PART_RE = re.compile(r"^\s*(?P<nasp>[^,]+),\s*(?P<street>[^,]+),\s*(?:д\.\s*)?(?P<house>[^,]+?)\s*(?:,\s*(?P<flat>.+))?$")


def split_name(name: str) -> dict:
    m = PART_RE.match(name or "")
    if not m:
        return {"nasp": None, "street": None, "house": None, "flat": None}
    parts = m.groupdict()
    return {
        "nasp": (parts["nasp"] or "").strip() or None,
        "street": (parts["street"] or "").strip() or None,
        "house": (parts["house"] or "").strip() or None,
        "flat": (parts["flat"] or "").strip() or None,
    }


def norm(text: str | None) -> str:
    t = (text or "").lower().replace("ё", "е")
    t = re.sub(r"\b(д|пос|п|с|рп|кп|снт|дер)\.?\s+", "", t)  # «д.», «КП» и прочие приставки
    t = re.sub(r"[^0-9a-zа-я]+", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def _felix_http() -> tuple[urllib.request.OpenerDirector, str]:
    base = config.env_value("FELIX_URL", "https://bill.vn-tel.ru")[0].rstrip("/")
    ctx = ssl.create_default_context()
    if config.env_value("FELIX_INSECURE")[0] == "1":
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}),             # в окружении терминала прокси обрывает ответ
        urllib.request.HTTPCookieProcessor(jar),
        urllib.request.HTTPSHandler(context=ctx),
    )
    return opener, base


def _felix_local(method: str) -> str:
    """Запрос к API Felix без внешнего модуля поддержки; логин/пароль — из .env."""
    login = config.env_value("FELIX_LOGIN")[0]
    password = config.env_value("FELIX_PASSWORD")[0]
    opener, base = _felix_http()
    data = urllib.parse.urlencode({"action_id": "AUTH", "login": login,
                                   "password": password, "remember": "1"}).encode()
    req = urllib.request.Request(base + "/", data=data, headers={"User-Agent": "Mozilla/5.0"})
    with opener.open(req, timeout=30) as resp:
        page = resp.read().decode("utf-8", "ignore")
    if "Авторизация" in page:
        raise SystemExit("не удалось войти в новый биллинг (FELIX_LOGIN/FELIX_PASSWORD)")
    data = urllib.parse.urlencode({"method": method}).encode()
    req = urllib.request.Request(base + "/php/api.php", data=data,
                                 headers={"User-Agent": "Mozilla/5.0",
                                          "X-Requested-With": "XMLHttpRequest"})
    with opener.open(req, timeout=60) as resp:
        return resp.read().decode("utf-8", "ignore")


def fetch_catalog() -> list[dict]:
    login = config.env_value("FELIX_LOGIN")[0]
    password = config.env_value("FELIX_PASSWORD")[0]
    if login and password:
        resp = _felix_local("cat_address.address.get")
    else:
        if not os.path.isdir(SUPPORT_DIR):
            raise SystemExit("нет FELIX_LOGIN/FELIX_PASSWORD и каталога EQUIP_SUPPORT_DIR")
        if SUPPORT_DIR not in sys.path:
            sys.path.insert(0, SUPPORT_DIR)
        try:
            import felix  # noqa: PLC0415  (старый модуль поддержки, если он есть)
        except ImportError as exc:
            raise SystemExit(f"нет клиента Felix: {exc}") from exc
        if not felix.login():
            raise SystemExit("не удалось войти в новый биллинг")
        resp = felix.api("cat_address.address.get")
    m = re.search(r"<!--#\s*(\{.*?\})\s*#-->", resp, re.S)
    if not m:
        raise SystemExit("в ответе биллинга нет JSON со справочником адресов")
    return json.loads(m.group(1)).get("address") or []


def sync(rows: list[dict]) -> int:
    conn = core.connect()
    ts = core.now()
    for row in rows:
        parts = split_name(row.get("name", ""))
        conn.execute(
            """INSERT INTO addr_address(id, address_type, building_id, name, nasp, street, house, flat,
                                       mountpoint, synced_at)
               VALUES(?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(id) DO UPDATE SET
                 address_type=excluded.address_type, building_id=excluded.building_id, name=excluded.name,
                 nasp=excluded.nasp, street=excluded.street, house=excluded.house, flat=excluded.flat,
                 mountpoint=excluded.mountpoint, synced_at=excluded.synced_at""",
            (int(row["id"]), int(row.get("address_type") or 0), int(row.get("building_id") or 0),
             row.get("name") or "", parts["nasp"], parts["street"], parts["house"], parts["flat"],
             int(row.get("mountpoint") or 0), ts))
    conn.commit()
    conn.close()
    return len(rows)


def link_devices() -> dict:
    """Ищет для каждого устройства адрес установки в справочнике по н.п./улице/дому."""
    conn = core.connect()
    devices = conn.execute("SELECT id, ip, name, nasp, street, house FROM devices").fetchall()
    stats = {"high": 0, "medium": 0, "none": 0, "devices": len(devices)}
    ts = core.now()
    for dev in devices:
        d_nasp, d_street, d_house = norm(dev["nasp"]), norm(dev["street"]), norm(dev["house"])
        if not (d_nasp or d_house):
            stats["none"] += 1
            continue
        hits = conn.execute(
            """SELECT id, name, nasp, street, house, address_type, mountpoint FROM addr_address
               WHERE (nasp IS NULL OR lower(replace(nasp,'ё','е')) LIKE ?)
                 AND (street IS NULL OR lower(replace(street,'ё','е')) LIKE ?)
                 AND (house IS NULL OR lower(replace(house,'ё','е')) LIKE ?)""",
            (f"%{d_nasp}%" if d_nasp else "%", f"%{d_street}%" if d_street else "%",
             f"%{d_house}%" if d_house else "%")).fetchall()
        # предпочитаем монтажные точки/узлы (там реально стоит железо), потом дома
        hits = sorted(hits, key=lambda h: (0 if h["mountpoint"] else 1,
                                           0 if str(h["address_type"]) in ("102", "6") else 1,
                                           len(h["name"])))
        if not hits:
            stats["none"] += 1
            continue
        best = hits[0]
        confidence = "high" if (d_nasp and d_house and norm(best["nasp"]) == d_nasp
                                and norm(best["house"]) == d_house) else "medium"
        conn.execute("DELETE FROM device_address WHERE device_id=?", (dev["id"],))
        for h in hits[:5]:
            conn.execute(
                """INSERT INTO device_address(device_id, address_id, source, confidence, matched_at)
                   VALUES(?,?,?,?,?) ON CONFLICT(device_id, address_id) DO UPDATE SET
                     source=excluded.source, confidence=excluded.confidence, matched_at=excluded.matched_at""",
                (dev["id"], h["id"], "auto_by_name", confidence if h["id"] == best["id"] else "low", ts))
        stats[confidence] += 1
    conn.commit()
    conn.close()
    return stats


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--link", action="store_true",
                    help="устарело: привязка идёт по связям старой базы, см. link_addresses.py")
    args = ap.parse_args()

    core.init_db()
    rows = fetch_catalog()
    n = sync(rows)
    conn = core.connect()
    total = conn.execute("SELECT COUNT(*) c FROM addr_address").fetchone()["c"]
    buildings = conn.execute("SELECT COUNT(DISTINCT building_id) c FROM addr_address").fetchone()["c"]
    mounts = conn.execute("SELECT COUNT(*) c FROM addr_address WHERE mountpoint=1").fetchone()["c"]
    conn.close()
    print(f"справочник адресов: получено {n}, в базе {total} (домов {buildings}, монтажных точек {mounts})")

    if args.link:
        stats = link_devices()
        print("привязка по тексту (черновая): " + ", ".join(f"{k}={v}" for k, v in stats.items()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
