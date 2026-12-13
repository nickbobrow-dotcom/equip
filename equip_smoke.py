#!/usr/bin/env python3
"""Дымовой обход панели equip с настоящей сессией (cookie заголовком, не curl).

Печатает код ответа и, если в теле есть трейсбек, первые строки ошибки.
Запуск: /var/www/equip/.venv/bin/python equip_smoke.py [базовый-URL]
"""
import http.client
import os
import re
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(ROOT, "web"))
import app  # noqa: E402

HOST = os.environ.get("EQUIP_HOST", "127.0.0.1")
PORT = int(os.environ.get("EQUIP_PORT", "9200"))
PREFIX = os.environ.get("EQUIP_PREFIX", "").rstrip("/")


def fetch(path, token):
    c = http.client.HTTPConnection(HOST, PORT, timeout=60)
    c.request("GET", PREFIX + path, headers={"Cookie": f"equip_session={token}"})
    r = c.getresponse()
    body = r.read().decode("utf-8", "replace")
    c.close()
    return r.status, body


def main():
    token = app.make_token("admin")
    paths = ["/", "/devices", "/assets", "/journal", "/monitor", "/device?id=111",
             "/device/edit?id=111", "/port?device=111&onu=2685208064",
             "/port?device=111&onu=2685207808", "/port?device=111&if=2685208064",
             "/client?params_id=3741", "/search?q=D0EA112BA776", "/api/v1/monitor"]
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
    # что видно на странице терминала 14:6 и абонента
    st, body = fetch("/port?device=111&onu=2685208064", token)
    print("\n   на карточке терминала 14:6 встречается MAC абонента:",
          "D0:EA:11:2B:A7:76" in body.upper().replace("-", ":"))
    st, body = fetch("/client?params_id=3741", token)
    txt = " ".join(re.findall(r"ONU[-\s]*14[:.]?6|терминал[^<]{0,40}", body))
    print("   на карточке абонента упомянут терминал:", txt[:200] or "(не найдено)")
    print(f"\n   проверено адресов: {len(paths)}, проблем: {bad}")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
