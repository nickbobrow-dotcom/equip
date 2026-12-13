#!/usr/bin/env python3
"""Проверка панели по шейперу: галочка, плашка, сохранение.

    shaper_panel_check.py                 # страницы + галочка + плашка (ничего не меняет)
    shaper_panel_check.py --save-test     # плюс опыт с сохранением на голове 138 (3 ONU)

Сессионная кука берётся из app.make_token('admin'). Формы разбираются настоящим парсером,
а не регулярками: на регулярках проверка уже дважды врала.
"""
from __future__ import annotations

import sqlite3
import sys
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser

sys.path.insert(0, "/var/www/equip/web")
sys.path.insert(0, "/var/www/equip")
import app  # noqa: E402

BASE = "http://127.0.0.1:9200"
TOKEN = app.make_token("admin")
DB = "/var/lib/equip/equip.sqlite3"
SAVE_DEV = 138                 # голова с малым числом ONU — для опыта с сохранением


class Page(HTMLParser):
    """Галочка шейпера + плашки на странице."""

    def __init__(self):
        super().__init__()
        self.shaper_inputs: list[dict] = []
        self.chips: list[str] = []
        self._depth = 0
        self._txt: list[str] = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "input" and a.get("name") == "shaper":
            self.shaper_inputs.append(a)
        if tag == "span" and "chip" in (a.get("class") or ""):
            self._depth += 1
            self._txt = []

    def handle_endtag(self, tag):
        if tag == "span" and self._depth:
            self._depth -= 1
            if self._depth == 0 and self._txt:
                self.chips.append("".join(self._txt).strip())

    def handle_data(self, data):
        if self._depth:
            self._txt.append(data)


class SaveForm(HTMLParser):
    """Поля формы device/save так, как их отправил бы браузер."""

    def __init__(self):
        super().__init__()
        self.fields: list[tuple[str, str]] = []
        self.on = False
        self._sel: str | None = None
        self._first: str | None = None
        self._chosen: list[str] = []
        self._ta: str | None = None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "form":
            self.on = a.get("action", "").endswith("device/save")
            return
        if not self.on:
            return
        if tag == "input":
            t = (a.get("type") or "text").lower()
            if t in ("checkbox", "radio"):
                if "checked" in a:
                    self.fields.append((a.get("name", ""), a.get("value", "on")))
            elif t != "submit":
                self.fields.append((a.get("name", ""), a.get("value", "")))
        elif tag == "select":
            self._sel, self._first, self._chosen = a.get("name"), None, []
        elif tag == "option" and self._sel:
            v = a.get("value", "")
            if self._first is None:
                self._first = v
            if "selected" in a:
                self._chosen.append(v)
        elif tag == "textarea" and a.get("name"):
            self._ta = a["name"]

    def handle_endtag(self, tag):
        if tag == "select" and self._sel:
            for v in (self._chosen or ([self._first] if self._first is not None else [])):
                self.fields.append((self._sel, v))
            self._sel = None
        elif tag == "textarea" and self._ta:
            self.fields.append((self._ta, ""))
            self._ta = None
        elif tag == "form" and self.on:
            self.on = False


def get(path: str) -> tuple[int, str]:
    req = urllib.request.Request(BASE + path, headers={"Cookie": f"equip_session={TOKEN}"})
    try:
        with urllib.request.urlopen(req, timeout=25) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")


def post(data: list[tuple[str, str]]) -> int:
    body = urllib.parse.urlencode(data).encode()
    req = urllib.request.Request(BASE + "/equip/device/save", data=body,
                                headers={"Cookie": f"equip_session={TOKEN}",
                                         "Content-Type": "application/x-www-form-urlencoded"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.status


def dev_row(dev: int) -> dict:
    conn = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        return dict(conn.execute("SELECT * FROM devices WHERE id=?", (dev,)).fetchone())
    finally:
        conn.close()


def main() -> int:
    fails: list[str] = []
    pages = ["/equip/", "/equip/devices", "/equip/device?id=132", "/equip/device?id=179",
             "/equip/device?id=195", "/equip/device?id=5", "/equip/device/edit?id=132",
             "/equip/device/edit?id=179", "/equip/device/edit?id=195", "/equip/device/edit?id=5",
             "/equip/monitor", "/equip/journal"]
    body: dict[str, str] = {}
    for p in pages:
        code, text = get(p)
        body[p] = text
        bad = code != 200 or "Traceback" in text
        print(f"   {p:<32} {code} {'ПРОБЛЕМА' if bad else 'ок'}")
        if bad:
            fails.append(p)

    # Галочка должна быть у голов PON и ровно в том состоянии, что записано в базе:
    # 132 — включена, 5 (коммутатор) — галочки быть не должно, 179 — как в базе (может быть любой).
    conn = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    for dev in ("132", "195", "179", "5"):
        row = conn.execute("select shaper, pon_profile from devices where id=?", (int(dev),)).fetchone()
        db_flag, pon_head = (bool(row[0]), bool(row[1])) if row else (False, False)
        page = Page()
        page.feed(body[f"/equip/device/edit?id={dev}"])
        found = bool(page.shaper_inputs)
        checked = bool(found and "checked" in page.shaper_inputs[0])
        ok = (found == pon_head) and (not found or checked == db_flag)
        print(f"   устройство {dev}: галочка {'есть' if found else 'нет'}, "
              f"{'отмечена' if checked else 'снята'} | в базе шейпер={int(db_flag)}, PON-голова={int(pon_head)} "
              f"{'ок' if ok else 'ПРОБЛЕМА'}")
        if not ok:
            fails.append(f"галочка у {dev} не совпала с базой")
    conn.close()

    card = Page(); card.feed(body["/equip/device?id=132"])
    if not [c for c in card.chips if "Скорость абонентов" in c]:
        fails.append("карточка 132: нет плашки про ограничение скорости")
    for dev in ("195", "179"):
        conn2 = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
        flag = bool(conn2.execute("select shaper from devices where id=?", (int(dev),)).fetchone()[0])
        conn2.close()
        page = Page(); page.feed(body[f"/equip/device?id={dev}"])
        has_chip = bool([c for c in page.chips if "Скорость абонентов" in c])
        if has_chip != flag:
            fails.append(f"карточка {dev}: плашка {'есть' if has_chip else 'нет'}, а в базе шейпер={int(flag)}")
        else:
            print(f"   карточка {dev}: плашка {'есть' if has_chip else 'нет'} — совпало с базой ок")

    if "--save-test" in sys.argv:
        before = dev_row(SAVE_DEV)
        print(f"\nопыт с сохранением на устройстве {SAVE_DEV} (флаг сейчас {before['shaper']}):")
        for want in (1, 0):
            form = SaveForm()
            form.feed(get(f"/equip/device/edit?id={SAVE_DEV}")[1])
            # Значения адресных списков подставляет JS, поэтому в опыте берём их из базы:
            # иначе опыт стирал бы улицу, которой нет в вариантах выпадающего списка.
            keep = {k: before[k] for k in ("nasp", "street", "house")}
            data = [(k, v) for k, v in form.fields
                    if k not in ("shaper", "nasp", "street", "house")]
            data += [(k, v) for k, v in keep.items() if v]
            if want:
                data.append(("shaper", "1"))
            print(f"   отправляю: полей {len(data)}, галочка {'включена' if want else 'снята'} → HTTP {post(data)}")
            got = dev_row(SAVE_DEV)["shaper"]
            print(f"   флаг в базе: {got} (ожидали {want})")
            if got != want:
                fails.append(f"сохранение: флаг не стал {want}")
        after = dev_row(SAVE_DEV)
        diff = {k: (before[k], after[k]) for k in before
                if k not in ("shaper", "updated_at") and before[k] != after[k]}
        print(f"   другие поля изменились: {diff or 'нет'}")
        if diff:
            fails.append(f"форма изменила посторонние поля: {list(diff)}")

    print("\nИТОГ:", "всё чисто ✔" if not fails else "проблемы: " + "; ".join(fails))
    return 1 if fails else 0


if __name__ == "__main__":
    raise SystemExit(main())
