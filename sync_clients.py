#!/usr/bin/env python3
"""УСТАРЕЛ с 12.10.2026: вызовы из крона убраны, замена — `bill_pull.py` (собирает услуги
и справочник абонентов одним проходом по биллингу и сразу связывает их по MAC/IP).
Оставлен для ручных разборов: логика обновления услуг та же.

Синхронизация абонентов из нового биллинга (Felix) в локальный кэш.

Источник: мостик нового биллинга
  http://bill.vn-tel.ru:81/felix.php?funct=service_inet.service_provision.get
Ответ: {account: {account_id: {block, block_date, params: {params_id: {ip, mac}}, service}}, errno}
Даёт связку params_id ↔ account_id ↔ MAC/IP — то, по чему открывается диагностика.
ФИО/адрес/ЛС/тариф подтягиваются отдельным шагом (api.php) — поле ls/name/address здесь пока пустые.

Использование: sync_clients.py [--url ...] [--print-sample]
"""
from __future__ import annotations

import argparse
import json
import sys
import urllib.request

sys.path.insert(0, "/var/www/equip")
import equip_core as core  # noqa: E402

DEFAULT_URL = "http://bill.vn-tel.ru:81/felix.php?funct=service_inet.service_provision.get"


def norm_mac(mac: str | None) -> str | None:
    if not mac:
        return None
    m = "".join(ch for ch in mac if ch.isalnum()).upper()
    if len(m) != 12:
        return mac.upper()
    return ":".join(m[i:i + 2] for i in range(0, 12, 2))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default=DEFAULT_URL)
    ap.add_argument("--print-sample", action="store_true")
    args = ap.parse_args()

    with urllib.request.urlopen(args.url, timeout=60) as resp:
        data = json.loads(resp.read().decode("utf-8", "ignore"))
    if data.get("errno") not in (0, "0", None):
        print("биллинг вернул ошибку:", data.get("errno"), file=sys.stderr)
        return 1
    accounts = data.get("account") or {}

    conn = core.connect()
    ts = core.now()
    seen_params, added, updated = set(), 0, 0
    for account_id, acc in accounts.items():
        params = (acc.get("params") or {})
        for params_id, pr in params.items():
            mac = norm_mac((pr or {}).get("mac"))
            ip = ((pr or {}).get("ip") or "").strip() or None
            row = conn.execute("SELECT id FROM clients WHERE params_id=?", (int(params_id),)).fetchone()
            payload = dict(
                account_id=int(account_id), params_id=int(params_id), mac=mac, ip=ip,
                status=("заблокирован" if str(acc.get("block")) == "1" else "активен"),
                raw=json.dumps(pr, ensure_ascii=False), synced_at=ts,
            )
            if row:
                conn.execute("""UPDATE clients SET account_id=:account_id, mac=:mac, ip=:ip,
                                       status=:status, raw=:raw, synced_at=:synced_at
                                WHERE params_id=:params_id""", payload)
                updated += 1
            else:
                conn.execute("""INSERT INTO clients(account_id, params_id, mac, ip, status, raw, synced_at)
                                VALUES(:account_id, :params_id, :mac, :ip, :status, :raw, :synced_at)""", payload)
                added += 1
            seen_params.add(int(params_id))
    conn.commit()

    total = conn.execute("SELECT COUNT(*) c FROM clients").fetchone()["c"]
    with_mac = conn.execute("SELECT COUNT(*) c FROM clients WHERE mac IS NOT NULL").fetchone()["c"]
    with_ls = conn.execute("SELECT COUNT(*) c FROM clients WHERE ls IS NOT NULL").fetchone()["c"]
    print(f"аккаунтов в выгрузке: {len(accounts)}, услуг: {len(seen_params)}")
    print(f"добавлено: {added}, обновлено: {updated}, всего в кэше: {total} (с MAC: {with_mac}, с ЛС: {with_ls})")
    if args.print_sample:
        for r in conn.execute("SELECT account_id, params_id, mac, ip, status FROM clients LIMIT 3"):
            print("   ", dict(r))
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
