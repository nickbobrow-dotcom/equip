#!/usr/bin/env python3
"""Один проход по биллингу: услуги, справочник абонентов и снимок для поддержки.

Зачем объединение. Раньше в биллинг ходили четыре задачи: услуги (мостик), справочник
абонентов (15 HTML-страниц), поисковый индекс поддержки (те же 15 страниц) и адреса.
Полная выгрузка `bl_billing.account.get` отдаёт всё нужное одним запросом — поэтому разбор
страниц больше не нужен, а её снимок читает поддержка, вообще не заходя в биллинг.

Что делает за один проход
  1. `clients`      — услуги: account_id, params_id, mac, ip, статус (мостик service_provision);
  2. `subscribers`  — абоненты: ЛС, ФИО, телефоны, почта, адрес, тариф, статус (полная выгрузка);
  3. `clients.customer_id/ls/name` — связка услуги с абонентом по account_id, иначе по MAC/IP;
  4. снимок выгрузки `/var/lib/equip/bill/accounts.json` — его читает поддержка (build_index.py);
  5. нормализованные поисковые ключи (`migrate_search_keys.py`) — их до сих пор никто не
     пересчитывал, поиск по телефону в панели мог отставать.

Запуск: bill_pull.py [--addresses] [--dry]
  --addresses  дополнительно справочник адресов и привязка устройств (раз в сутки)
  --dry        показать, что изменилось бы, базу не трогать
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import urllib.request

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
import config  # noqa: E402
config.load_env()
import equip_core as core  # noqa: E402
import settings_schema as st  # noqa: E402  (глобальные настройки установки)

BRIDGE = "http://bill.vn-tel.ru:81/felix.php?funct="
SNAPSHOT = config.data_file("bill/accounts.json")
WEB_ROOT = ROOT
PAIR_RE = re.compile(r"IP:\s*(\d+\.\d+\.\d+\.\d+)\s*,\s*MAC:\s*([0-9A-Fa-f:]{17}|[0-9A-Fa-f]{12})")
BLOCK_WORDS = {1: "Финансовая блокировка", 2: "Добровольная блокировка",
               3: "Административная блокировка", 9: "Отключена"}
PRUNE_MIN_PERCENT = 80  # не удалять строки, если выгрузка заметно неполная


def _can_prune(existing: int, incoming: int) -> bool:
    """Удалять пропавшие строки можно только по полной выгрузке."""
    return existing <= 0 or (incoming > 0 and incoming * 100 >= existing * PRUNE_MIN_PERCENT)


def plural(n: int, one: str, few: str, many: str) -> str:
    n10, n100 = n % 10, n % 100
    if n10 == 1 and n100 != 11:
        return one
    if 2 <= n10 <= 4 and not 12 <= n100 <= 14:
        return few
    return many


def bridge(funct: str, timeout: int = 180, base: str | None = None) -> dict:
    """Запрос к мостику Felix; база и таймаут приходят из настроек установки."""
    with urllib.request.urlopen((base or BRIDGE) + funct, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "ignore"))


def norm_mac(mac: str | None) -> str | None:
    if not mac:
        return None
    m = "".join(ch for ch in str(mac) if ch.isalnum()).upper()
    return ":".join(m[i:i + 2] for i in range(0, 12, 2)) if len(m) == 12 else str(mac).upper()


def parse_contact(text) -> tuple[list[str], list[str]]:
    """Телефоны и почта из contact полной выгрузки.

    Формат — строки вида `11|1|79117295974`, `19|1|+7 (911) 1922477`, `21|1|mail@dom.ru`.
    Разбирать построчно обязательно: `\\s` в общем шаблоне съедает перевод строки и склеивает
    соседние контакты в одно число.
    """
    phones: list[str] = []
    emails: list[str] = []
    for line in str(text or "").splitlines():
        val = (line.split("|")[-1] if "|" in line else line).strip()
        if not val:
            continue
        if "@" in val:
            emails.append(val)
            continue
        d = re.sub(r"\D", "", val)
        if len(d) == 11 and d[0] in "78":
            d = d[1:]
        if len(d) == 10 and d not in phones:
            phones.append(d)
    return phones, emails


def status_text(block, block_date, paid_till, now: float) -> str:
    """Текст статуса как в биллинге: активна (с датой оплаты) или блокировка с числом дней.

    Коды блокировки: 1 — финансовая, 2 — добровольная, 3 — административная, 9 — отключена.
    Меньше суток показываем часами, как это делал список («Финансовая блокировка ( 9 часов )»).
    """
    b = str(block or "0")
    if b == "0":
        try:
            if str(paid_till or "0") not in ("", "0"):
                return "Активна ( оплачено до %s )" % time.strftime("%d.%m.%Y",
                                                                   time.localtime(int(paid_till)))
        except (TypeError, ValueError, OSError):
            pass
        return "Активна"
    word = BLOCK_WORDS.get(int(b) if b.isdigit() else -1, "Блокировка ( код %s )" % b)
    try:
        if str(block_date or "0") not in ("", "0"):
            seconds = max(0.0, now - int(block_date))
            if seconds < 86400:
                hours = max(1, int(seconds // 3600))
                return "%s ( %d %s )" % (word, hours, plural(hours, "час", "часа", "часов"))
            days = int(seconds // 86400)
            return "%s ( %d %s )" % (word, days, plural(days, "день", "дня", "дней"))
    except (TypeError, ValueError):
        pass
    return word


def pull_services(conn, accounts: dict, ts: str) -> dict:
    """Таблица услуг: params_id ↔ account_id ↔ MAC/IP + скорости (как было в sync_clients.py)."""
    st = {"added": 0, "updated": 0, "seen": 0}
    existing = conn.execute("SELECT COUNT(*) FROM clients").fetchone()[0]
    for account_id, acc in accounts.items():
        svc = acc.get("service") or {}
        for params_id, pr in (acc.get("params") or {}).items():
            mac = norm_mac((pr or {}).get("mac"))
            ip = ((pr or {}).get("ip") or "").strip() or None
            row = conn.execute("SELECT id FROM clients WHERE params_id=?", (int(params_id),)).fetchone()
            # raw: пара ip/mac + скорости услуги (бит/с) — по ним считается класс скорости для OLT
            raw = dict(pr or {})
            raw.update(rate_in=svc.get("rate_in"), rate_out=svc.get("rate_out"))
            payload = dict(account_id=int(account_id), params_id=int(params_id), mac=mac, ip=ip,
                           status=("заблокирован" if str(acc.get("block")) == "1" else "активен"),
                           raw=json.dumps(raw, ensure_ascii=False), synced_at=ts)
            if row:
                conn.execute("""UPDATE clients SET account_id=:account_id, mac=:mac, ip=:ip,
                                       status=:status, raw=:raw, synced_at=:synced_at
                                WHERE params_id=:params_id""", payload)
                st["updated"] += 1
            else:
                conn.execute("""INSERT INTO clients(account_id, params_id, mac, ip, status, raw, synced_at)
                                VALUES(:account_id, :params_id, :mac, :ip, :status, :raw, :synced_at)""",
                             payload)
                st["added"] += 1
            st["seen"] += 1
    # услуги, пропавшие из выгрузки, убираем — иначе остаются чужие ЛС и MAC
    if _can_prune(existing, st["seen"]):
        st["removed"] = conn.execute(
            "DELETE FROM clients WHERE COALESCE(synced_at,'')<>?", (ts,)).rowcount
    else:
        st["removed"] = 0
        st["prune_skipped"] = True
        print(f"услуги: получено {st['seen']} из {existing} — удаление пропущено",
              file=sys.stderr)
    return st


def pull_accounts(conn, accounts: list, now: float, ts: str) -> tuple[dict, dict, dict, dict]:
    """Справочник абонентов + карты MAC/IP/ID счёта → абонент для связки услуг."""
    st = {"subscribers": 0, "ok": 0, "no_contact": 0}
    existing = conn.execute("SELECT COUNT(*) FROM subscribers").fetchone()[0]
    seen_customers: set[int] = set()
    by_mac: dict[str, dict] = {}
    by_ip: dict[str, dict] = {}
    by_account: dict[str, dict] = {}
    for a in accounts:
        cust = a.get("customer") or {}
        cid = int(a.get("customer_id") or 0)
        if not cid:
            continue
        seen_customers.add(cid)
        # ЛС храним как в биллинге: у юрлиц/ИП он с префиксом «ЮЛ-1602» / «ИП-2305»
        ls = re.sub(r"\s+", "", str((a.get("personal_account") or {}).get("num") or "")).upper() or None
        name = cust.get("name")
        phones, emails = parse_contact(cust.get("contact"))
        address = ((a.get("connection") or {}).get("address") or {}).get("name")
        tariff = ((a.get("account_tariff") or {}).get("tariff") or {}).get("name")
        status = status_text(a.get("block"), a.get("block_date"), a.get("paid_till"), now)
        conn.execute(
            """INSERT INTO subscribers(customer_id, ls, name, address, phone, emails, status, tariff, synced_at)
               VALUES(?,?,?,?,?,?,?,?,?)
               ON CONFLICT(customer_id) DO UPDATE SET
                 ls=excluded.ls, name=excluded.name, address=excluded.address, phone=excluded.phone,
                 emails=excluded.emails, status=excluded.status, tariff=excluded.tariff,
                 synced_at=excluded.synced_at""",
            (cid, ls, name or None, address or None, ", ".join(phones) or None,
             ", ".join(emails) or None, status, tariff or None, ts))
        st["subscribers"] += 1
        st["ok" if phones else "no_contact"] += 1
        info = {"customer_id": cid, "account_id": int(a.get("id") or 0), "ls": ls, "name": name}
        by_account[str(a.get("id"))] = info
        text = a.get("params")
        if isinstance(text, (dict, list)):
            text = json.dumps(text, ensure_ascii=False)
        for ip, mac in PAIR_RE.findall(str(text or "")):
            by_ip.setdefault(ip, info)
            m = norm_mac(mac)
            if m:
                by_mac.setdefault(m, info)
    # абоненты, пропавшие из выгрузки, убираем
    st["customers"] = len(seen_customers)
    if _can_prune(existing, st["customers"]):
        st["removed"] = conn.execute(
            "DELETE FROM subscribers WHERE COALESCE(synced_at,'')<>?", (ts,)).rowcount
    else:
        st["removed"] = 0
        st["prune_skipped"] = True
        print(f"абоненты: получено {st['customers']} из {existing} — удаление пропущено",
              file=sys.stderr)
    return by_mac, by_ip, by_account, st


def link_clients(conn, by_mac: dict, by_ip: dict, ts: str, by_account: dict | None = None) -> dict:
    """Связка услуги с абонентом по id счёта (account_id), иначе по MAC/IP.
    customer_id в clients уникален: указателем помечаем первую услугу абонента,
    у остальных пустой. Старые указатели снимаем ДО переназначения, иначе UPDATE падает на UNIQUE."""
    st = {"linked": 0, "unresolved": 0, "mislabeled_fixed": 0}
    rows = conn.execute("SELECT id, account_id, mac, ip, ls FROM clients ORDER BY id").fetchall()
    planned = []
    for r in rows:
        info = ((by_account or {}).get(str(r["account_id"] or ""))
                or by_mac.get(norm_mac(r["mac"]) or "") or by_ip.get((r["ip"] or "").strip()))
        if not info:
            st["unresolved"] += 1
            continue
        if (r["ls"] or None) != info["ls"]:
            st["mislabeled_fixed"] += 1
        planned.append((r["id"], info))
    # Связка пересчитывается каждый проход: старые указатели и ФИО снимаем целиком,
    # иначе у несопоставленной услуги остаётся чужой абонент с прошлого раза.
    conn.execute("UPDATE clients SET customer_id=NULL, ls=NULL, name=NULL")
    used: set[int] = set()
    for rid, info in planned:
        cid = info["customer_id"]
        take = cid not in used
        used.add(cid)
        conn.execute(
            """UPDATE clients SET customer_id=:cid, ls=:ls, name=:name, synced_at=:ts WHERE id=:rid""",
            {"cid": cid if take else None, "ls": info["ls"], "name": info["name"], "ts": ts, "rid": rid})
        st["linked"] += 1
    return st


def write_snapshot(accounts: list) -> str:
    """Снимок выгрузки для поддержки. Пишется целиком и только если изменился."""
    # built_at меняется каждый проход; в хеш входят только данные, иначе файл переписывался бы зря.
    digest = hashlib.sha1(json.dumps(accounts, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()
    if os.path.exists(SNAPSHOT) and os.path.exists(SNAPSHOT + ".sha1"):
        with open(SNAPSHOT + ".sha1", encoding="utf-8") as fh:
            if fh.read().strip() == digest:
                return "без изменений"
    payload = json.dumps({"built_at": core.now(), "accounts": accounts},
                         ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    os.makedirs(os.path.dirname(SNAPSHOT), exist_ok=True)
    tmp = SNAPSHOT + ".tmp"
    with open(tmp, "wb") as fh:
        fh.write(payload)
    os.replace(tmp, SNAPSHOT)
    with open(SNAPSHOT + ".sha1", "w") as fh:
        fh.write(digest + "\n")
    return "%.1f МБ" % (len(payload) / 1024 / 1024)


def run_script(args: list[str], title: str) -> None:
    print(f"── {title}")
    r = subprocess.run([os.path.join(WEB_ROOT, ".venv/bin/python"), os.path.join(WEB_ROOT, args[0])] + args[1:],
                       capture_output=True, text=True, timeout=900)
    for line in (r.stdout or "").strip().splitlines()[-6:]:
        print("   " + line[:150])
    for line in (r.stderr or "").strip().splitlines()[-4:]:
        print("   ! " + line[:150])
    print(f"   код возврата: {r.returncode}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--addresses", action="store_true", help="ещё справочник адресов (раз в сутки)")
    ap.add_argument("--dry", action="store_true")
    args = ap.parse_args()

    core.init_db()
    conn = core.connect()
    if st.effective(conn, "billing.enabled") != "1":
        print("сбор из биллинга выключен в настройках (billing.enabled=0)")
        conn.close()
        return 0
    ts = core.now()
    t0 = time.time()

    print(f"═══ сбор из биллинга, {ts}")
    _base = st.effective(conn, "billing.bridge_url") or BRIDGE
    try:
        _timeout = int(st.effective(conn, "billing.timeout") or 180)
    except ValueError:
        _timeout = 180
    services = bridge("service_inet.service_provision.get", timeout=_timeout, base=_base)
    if services.get("errno") not in (0, "0", None):
        print("биллинг вернул ошибку по услугам:", services.get("errno"), file=sys.stderr)
        return 1
    acc_data = bridge("bl_billing.account.get", timeout=_timeout, base=_base)
    accounts = acc_data.get("account") or []
    if not accounts:
        print("полная выгрузка абонентов пуста — сбор прерван, база не тронута", file=sys.stderr)
        return 1
    service_map = services.get("account") or {}
    incoming_services = sum(len((acc or {}).get("params") or {}) for acc in service_map.values())
    existing_clients = conn.execute("SELECT COUNT(*) FROM clients").fetchone()[0]
    existing_subscribers = conn.execute("SELECT COUNT(*) FROM subscribers").fetchone()[0]
    incoming_customers = len({int(a.get("customer_id") or 0) for a in accounts
                              if int(a.get("customer_id") or 0)})
    if not _can_prune(existing_clients, incoming_services):
        print(f"неполная выгрузка услуг: пришло {incoming_services}, в базе {existing_clients} — "
              "сбор прерван, база не тронута", file=sys.stderr)
        conn.close()
        return 1
    if not _can_prune(existing_subscribers, incoming_customers):
        print(f"неполная выгрузка абонентов: пришло {incoming_customers}, в базе {existing_subscribers} — "
              "сбор прерван, база не тронута", file=sys.stderr)
        conn.close()
        return 1

    svc = pull_services(conn, service_map, ts)
    print(f"услуги:    получено {svc['seen']} (добавлено {svc['added']}, обновлено {svc['updated']}, "
          f"удалено {svc.get('removed', 0)})")
    by_mac, by_ip, by_account, sub = pull_accounts(conn, accounts, time.time(), ts)
    print(f"абоненты:  получено {sub['subscribers']} (с телефоном {sub['ok']}, удалено {sub.get('removed', 0)}), "
          f"карт: MAC {len(by_mac)}, IP {len(by_ip)}, счёт {len(by_account)}")
    lk = link_clients(conn, by_mac, by_ip, ts, by_account=by_account)
    print(f"связка:    услуг {lk['linked']}, исправлено чужих ЛС {lk['mislabeled_fixed']}, "
          f"без абонента {lk['unresolved']}")

    if args.dry:
        conn.rollback()
        conn.close()
        print("это пробный прогон — база и снимок не менялись")
        return 0

    conn.commit()
    print("снимок для поддержки:", write_snapshot(accounts))
    conn.close()
    run_script(["migrate_search_keys.py"], "поисковые ключи (телефон/ФИО/адрес)")
    if args.addresses:
        run_script(["sync_addresses.py", "--link"], "справочник адресов и привязка устройств")
    print(f"═══ готово за {time.time() - t0:.1f} с")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
