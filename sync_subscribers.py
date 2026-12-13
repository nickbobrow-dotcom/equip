#!/usr/bin/env python3
"""УСТАРЕЛ с 12.10.2026: вызовы из крона убраны, замена — `bill_pull.py`. Справочник абонентов
теперь берётся из полной выгрузки `bl_billing.account.get` (один запрос вместо 15 HTML-страниц),
а связка услуг с абонентом идёт по MAC/IP. Снимок этой выгрузки читает поддержка, поэтому
в биллинг она не ходит вовсе. Оставлен для ручных разборов.

Справочник абонентов из нового биллинга: ФИО, лицевой счёт, адрес, контакты, тариф.

Зачем: в выгрузке услуг (service_inet.service_provision.get) есть только MAC/IP —
ни ФИО, ни лицевого счёта, поэтому поиск «по лицевому счёту» не работал.
Список абонентов даёт эти поля; id абонента в списке совпадает с id услуги в выгрузке
(проверено: 10 из 10), поэтому связка идёт напрямую по нему.

Таблицы: subscribers (справочник) и обновление clients (кэш услуг) — ЛС/ФИО/адрес/телефон/тариф.

Использование: sync_subscribers.py [--max-pages N] [--verbose]
"""
from __future__ import annotations

import argparse
import html as H
import http.cookiejar
import json
import os
import re
import ssl
import sys
import time
import urllib.parse
import urllib.request

sys.path.insert(0, "/var/www/equip")
import equip_core as core  # noqa: E402

BASE = "https://bill.vn-tel.ru"
SECRET_DIRS = [os.path.expanduser("~/AppData/Local/hermes/secrets"),
               "/root/.hermes/secrets",
               "/root/AppData/Local/hermes/secrets"]
PER_PAGE = 500

COLS = {
    "account_select[column][customer.id]": "1",
    "account_select[column][customer.name]": "1",
    "account_select[column][customer.contact]": "1",
    "account_select[column][connection.address.name]": "1",
    "account_select[column][personal_account.num]": "1",
    "account_select[column][block]": "1",
    "account_select[column][account_tariff.tariff.name]": "1",
}


def secret(name: str) -> str:
    for d in SECRET_DIRS:
        p = os.path.join(d, name)
        if os.path.exists(p):
            return open(p).read().strip()
    raise SystemExit(f"не найден файл с секретом {name}")


def make_opener():
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()),
                                       urllib.request.HTTPSHandler(context=ctx))


def login(op) -> bool:
    d = urllib.parse.urlencode({"action_id": "AUTH", "login": secret("vntel_bill_login.txt"),
                                "password": secret("vntel_bill_pw.txt"), "remember": "1"}).encode()
    r = op.open(urllib.request.Request(BASE + "/", data=d, headers={"User-Agent": "Mozilla/5.0"}), timeout=30)
    return "Авторизация" not in r.read().decode("utf-8", "ignore")


def api(op, method: str, **params) -> str:
    data = {"method": method}
    data.update(params)
    req = urllib.request.Request(BASE + "/php/api.php", data=urllib.parse.urlencode(data).encode(),
                                 headers={"User-Agent": "Mozilla/5.0", "X-Requested-With": "XMLHttpRequest"})
    return op.open(req, timeout=120).read().decode("utf-8", "ignore")


BRIDGE = "http://bill.vn-tel.ru:81/felix.php?funct="
PAIR_RE = re.compile(r"IP:\s*(\d+\.\d+\.\d+\.\d+)\s*,\s*MAC:\s*([0-9A-Fa-f:]{17}|[0-9A-Fa-f]{12})")


def norm_mac(mac: str | None) -> str | None:
    if not mac:
        return None
    m = "".join(ch for ch in str(mac) if ch.isalnum()).upper()
    return ":".join(m[i:i + 2] for i in range(0, 12, 2)) if len(m) == 12 else str(mac).upper()


def fetch_account_map() -> tuple[dict, dict]:
    """Полная выгрузка аккаунтов: MAC/IP → (customer_id, account_id, ЛС, ФИО).

    Зачем отдельная выгрузка: в услугах (`service_inet.service_provision.get`) ключ верхнего
    уровня — это `account.id`, а справочник абонентов отдаёт `customer_id`. Это два разных
    пространства id, и связывать их напрямую нельзя: так 1344 строки из 7022 получили чужого
    абонента. Общий признак у двух выгрузок один — IP/MAC из `params`, по нему и связываем.
    """
    raw = urllib.request.urlopen(BRIDGE + "bl_billing.account.get", timeout=180).read()
    data = json.loads(raw.decode("utf-8", "ignore"))
    by_mac: dict[str, dict] = {}
    by_ip: dict[str, dict] = {}
    for a in data.get("account") or []:
        cust = a.get("customer") or {}
        cid = int(a.get("customer_id") or 0)
        if not cid:
            continue
        info = {
            "customer_id": cid,
            "account_id": int(a.get("id") or 0),
            "ls": re.sub(r"\D", "", str((a.get("personal_account") or {}).get("num") or "")) or None,
            "name": cust.get("name"),
        }
        text = a.get("params")
        if isinstance(text, (dict, list)):
            text = json.dumps(text, ensure_ascii=False)
        for ip, mac in PAIR_RE.findall(str(text or "")):
            by_ip.setdefault(ip, info)
            m = norm_mac(mac)
            if m:
                by_mac.setdefault(m, info)
    return by_mac, by_ip


def link_clients(conn, by_mac: dict, by_ip: dict, dry: bool = False) -> dict:
    """Привязать услугу к абоненту по MAC/IP. customer_id в clients уникален: указателем
    помечаем первую услугу абонента, у остальных customer_id пустой, а ЛС/ФИО те же.

    Старые указатели снимаем ДО переназначения: иначе UPDATE падает на UNIQUE (у абонента
    несколько услуг, и прежний указатель мог стоять на другой строке).
    """
    stat = {"linked": 0, "unresolved": 0, "mislabeled_fixed": 0, "first_rows": 0}
    ts = core.now()
    rows = conn.execute("SELECT id, mac, ip, customer_id, ls FROM clients ORDER BY id").fetchall()

    planned: list[tuple[int, dict, str | None]] = []
    for r in rows:
        info = by_mac.get(norm_mac(r["mac"]) or "") or by_ip.get((r["ip"] or "").strip())
        if not info:
            stat["unresolved"] += 1
            continue
        if (r["ls"] or None) != info["ls"]:
            stat["mislabeled_fixed"] += 1
        planned.append((r["id"], info, r["ls"]))

    cids = sorted({p[1]["customer_id"] for p in planned})
    if dry:
        stat["linked"] = len(planned)
        stat["first_rows"] = len(cids)
        return stat

    conn.executemany("UPDATE clients SET customer_id=NULL WHERE customer_id=?",
                     [(c,) for c in cids])
    used: set[int] = set()
    for rid, info, _old_ls in planned:
        cid = info["customer_id"]
        sub = conn.execute("SELECT address, phone, tariff FROM subscribers WHERE customer_id=?",
                           (cid,)).fetchone()
        take_ptr = cid not in used
        if take_ptr:
            used.add(cid)
            stat["first_rows"] += 1
        conn.execute(
            """UPDATE clients SET customer_id=:cid, ls=:ls, name=:name, address=:addr,
                                  phone=:ph, tariff=COALESCE(:tariff, tariff), synced_at=:ts
               WHERE id=:rid""",
            {"cid": cid if take_ptr else None, "ls": info["ls"], "name": info["name"],
             "addr": sub["address"] if sub else None, "ph": sub["phone"] if sub else None,
             "tariff": sub["tariff"] if sub else None, "ts": ts, "rid": rid})
        stat["linked"] += 1
    conn.commit()
    return stat


def cells(tr: str) -> list[str]:
    return [re.sub(r"\s+", " ", H.unescape(re.sub(r"<[^>]+>", "", c))).strip()
            for c in re.findall(r"(?s)<td[^>]*>(.*?)</td>", tr)]


def parse_contacts(text: str) -> tuple[list[str], list[str]]:
    phones, emails = [], []
    for m in re.findall(r"\d[\d\s\-()]{9,}", text or ""):
        d = re.sub(r"\D", "", m)
        if len(d) == 11 and d[0] in "78":
            d = d[1:]
        if len(d) == 10 and d not in phones:
            phones.append(d)
    for m in re.findall(r"[\w.+-]+@[\w-]+\.[\w.]+", text or ""):
        if m not in emails:
            emails.append(m)
    return phones, emails


def fetch(op, max_pages: int | None, verbose: bool) -> list[list[str]]:
    rows, offset, page = [], 0, 0
    while True:
        resp = api(op, "bl_billing.account.account_select_form.select",
                   **{**COLS, "account_select[limit_rows]": str(PER_PAGE),
                      "account_select[limit_offset]": str(offset)})
        got = 0
        for tr in re.findall(r"(?s)<tr[^>]*>(.*?)</tr>", resp):
            c = cells(tr)
            if not c or len(c) < 5 or not c[0].isdigit():
                continue
            rows.append(c)
            got += 1
        page += 1
        if verbose:
            print(f"   страница {page}: +{got} (всего {len(rows)})", flush=True)
        # биллинг отдаёт не ровно PER_PAGE строк (бывает 499), поэтому останавливаемся
        # только когда страница пришла пустой
        if got == 0:
            break
        if max_pages and page >= max_pages:
            break
        if page >= 60:
            print("   стоп: больше 60 страниц — похоже на зацикливание", file=sys.stderr)
            break
        offset += PER_PAGE
        time.sleep(0.2)
    return rows


def sync(rows: list[list[str]]) -> dict:
    conn = core.connect()
    ts = core.now()
    stat = {"subscribers": 0, "clients_updated": 0, "with_ls": 0, "with_phone": 0, "no_service": 0}
    seen = set()
    for c in rows:
        cid, name, contact, address, ls, status, tariff = (c + [""] * 7)[:7]
        if not cid.isdigit():
            continue
        cid = int(cid)
        phones, emails = parse_contacts(contact)
        ls = re.sub(r"\D", "", ls) or None
        stat["subscribers"] += 1
        stat["with_ls"] += 1 if ls else 0
        stat["with_phone"] += 1 if phones else 0
        seen.add(cid)
        conn.execute(
            """INSERT INTO subscribers(customer_id, ls, name, address, phone, emails, status, tariff, synced_at)
               VALUES(?,?,?,?,?,?,?,?,?)
               ON CONFLICT(customer_id) DO UPDATE SET
                 ls=excluded.ls, name=excluded.name, address=excluded.address, phone=excluded.phone,
                 emails=excluded.emails, status=excluded.status, tariff=excluded.tariff, synced_at=excluded.synced_at""",
            (cid, ls, name or None, address or None, ", ".join(phones) or None,
             ", ".join(emails) or None, status or None, tariff or None, ts))
        # Привязка услуг к абоненту здесь БОЛЬШЕ НЕ ДЕЛАЕТСЯ: раньше строка искалась по
        # clients.account_id = customer_id, а это разные пространства id (account.id против
        # customer_id) — из-за этого 1344 строки из 7022 показывали чужого абонента.
        # Связка вынесена в link_clients() и идёт по MAC/IP.
    conn.commit()
    # услуги, для которых абонента в списке не нашлось (обычно отключённые)
    stat["no_service"] = conn.execute(
        "SELECT COUNT(*) c FROM clients WHERE customer_id IS NULL").fetchone()["c"]
    conn.close()
    return stat


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--max-pages", type=int, default=0)
    ap.add_argument("--verbose", action="store_true")
    ap.add_argument("--dry", action="store_true", help="только показать, что изменится")
    args = ap.parse_args()

    core.init_db()
    op = make_opener()
    if not login(op):
        print("не удалось войти в биллинг (логин/пароль сервисной учётки)", file=sys.stderr)
        return 1
    rows = fetch(op, args.max_pages or None, args.verbose)
    if not rows:
        print("список абонентов пуст — проверь настройки колонок у сервисной учётки", file=sys.stderr)
        return 1
    st = sync(rows)
    print(f"абонентов получено: {st['subscribers']} (с ЛС {st['with_ls']}, с телефоном {st['with_phone']})")
    # связка услуг с абонентом — по MAC/IP (см. fetch_account_map): id-пространства у двух
    # выгрузок разные, поэтому по id связывать нельзя
    by_mac, by_ip = fetch_account_map()
    conn = core.connect()
    lk = link_clients(conn, by_mac, by_ip, dry=args.dry)
    print(f"услуг связано по MAC/IP: {lk['linked']} (исправлено чужих ЛС: {lk['mislabeled_fixed']}, "
          f"абонентов-указателей: {lk['first_rows']}, не удалось связать: {lk['unresolved']})")
    if args.dry:
        print("это пробный прогон — база не менялась")
    total = conn.execute("SELECT COUNT(*) c FROM subscribers").fetchone()["c"]
    linked = conn.execute("SELECT COUNT(*) c FROM clients WHERE customer_id IS NOT NULL").fetchone()["c"]
    conn.close()
    print(f"в справочнике абонентов: {total}, услуг с известным абонентом: {linked}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
