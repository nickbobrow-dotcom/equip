#!/usr/bin/env python3
"""Дымовой обход панели equip с настоящей сессией (cookie заголовком, не curl).

Печатает код ответа и, если в теле есть трейсбек, первые строки ошибки.
Карточки объектов берутся из текущей базы; на пустой базе проверяются общие страницы.
Запуск: /var/www/equip/.venv/bin/python equip_smoke.py
"""
import http.client
import os
import re
import sqlite3
import sys
import urllib.parse

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "web"))
import config  # noqa: E402
config.load_env()
import app  # noqa: E402

HOST = config.env_value("EQUIP_HOST", "127.0.0.1")[0]
PORT = int(config.env_value("EQUIP_PORT", "9200")[0])
PREFIX = config.env_value("EQUIP_PREFIX", "")[0].rstrip("/")


def fetch(path, token):
    c = http.client.HTTPConnection(HOST, PORT, timeout=60)
    c.request("GET", PREFIX + path, headers={"Cookie": f"equip_session={token}"})
    r = c.getresponse()
    body = r.read().decode("utf-8", "replace")
    c.close()
    return r.status, body


def smoke_paths() -> list[str]:
    """Базовые страницы плюс карточки реальных объектов, если база не пустая."""
    paths = ["/", "/devices", "/assets", "/journal", "/monitor", "/settings",
             "/service", "/bootstrap", "/api/v1/monitor", "/search?q=1"]
    db = config.db_path()
    if not os.path.exists(db):
        return paths
    conn = sqlite3.connect(db)
    try:
        def one(sql, args=()):
            try:
                row = conn.execute(sql, args).fetchone()
                return row[0] if row else None
            except sqlite3.Error:
                return None

        dev = one("SELECT id FROM devices ORDER BY id LIMIT 1")
        if dev:
            paths += [f"/device?id={dev}", f"/device/edit?id={dev}"]
            onu = one("SELECT onu_index FROM onus WHERE device_id=? ORDER BY onu_index LIMIT 1", (dev,))
            if onu is not None:
                paths.append(f"/port?device={dev}&onu={onu}")
            port = one("SELECT if_index FROM ports WHERE device_id=? ORDER BY if_index LIMIT 1", (dev,))
            if port is not None:
                paths.append(f"/port?device={dev}&if={port}")
        row = None
        try:
            row = conn.execute("SELECT params_id, mac FROM clients WHERE params_id IS NOT NULL LIMIT 1").fetchone()
        except sqlite3.Error:
            pass
        if row:
            paths.append(f"/client?params_id={row[0]}")
            q = row[1] or "1"
            paths.append("/search?q=" + urllib.parse.quote(str(q)))
    finally:
        conn.close()
    return paths


def main():
    token = app.make_token("admin")
    paths = smoke_paths()
    bad = 0
    for p in paths:
        try:
            st, body = fetch(p, token)
        except Exception as e:  # noqa: BLE001
            print(f"   {p:44s} ОШИБКА СОЕДИНЕНИЯ: {e}")
            bad += 1
            continue
        tb = re.search(r"(?i)traceback|Internal Server Error|NameError|TypeError", body)
        mark = "ок" if st == 200 and not tb else "ПРОБЛЕМА"
        if mark != "ок":
            bad += 1
        print(f"   {p:44s} {st}  {mark}" + (f"  ← {tb.group(0)}" if tb else ""))
    print(f"\n   проверено адресов: {len(paths)}, проблем: {bad}")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
