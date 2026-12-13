#!/usr/bin/env python3
"""Текущая скорость абонента: снимаем счётчики порта дважды и считаем разницу.

Откуда берём (по порядку, что доступно):
  1. порт устройства доступа по SNMP — 64-битные счётчики ifHCInOctets/ifHCOutOctets
     (32-битные на гигабитном порту переполняются за полминуты, поэтому только HC);
  2. счётчики BRAS по IP абонента — правила в mangle с src/dst-адресом (см. bras.py).

Замер ничего не пишет в базу: сняли, посчитали, показали.
"""
from __future__ import annotations

import asyncio
import os
import sys
import time

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
import config
config.load_env()
import equip_core as core

# 64-битные счётчики байт с порта (ifHCInOctets / ifHCOutOctets)
OID_HC_IN = "1.3.6.1.2.1.31.1.1.1.6"
OID_HC_OUT = "1.3.6.1.2.1.31.1.1.1.10"
# 32-битные — как запасной вариант, если устройство не умеет HC
OID_IN = "1.3.6.1.2.1.2.2.1.10"
OID_OUT = "1.3.6.1.2.1.2.2.1.16"


def _to_int(value) -> int | None:
    if value is None:
        return None
    raw = str(value).strip()
    if not raw or raw.startswith("No Such"):
        return None
    try:
        return int(raw)
    except ValueError:
        return None


async def _sample(ip: str, community: str, version: int, if_index: int) -> tuple[int, int, bool]:
    """Одно снятие счётчиков порта: (входящие байты, исходящие байты, 64-битные ли)."""
    hc, err = await core.snmp_get(ip, community, [f"{OID_HC_IN}.{if_index}", f"{OID_HC_OUT}.{if_index}"],
                                 version)
    if not err:
        cin = _to_int(hc.get(f"{OID_HC_IN}.{if_index}"))
        cout = _to_int(hc.get(f"{OID_HC_OUT}.{if_index}"))
        if cin is not None and cout is not None:
            return cin, cout, True
    plain, _ = await core.snmp_get(ip, community, [f"{OID_IN}.{if_index}", f"{OID_OUT}.{if_index}"],
                                   version)
    return _to_int(plain.get(f"{OID_IN}.{if_index}")) or 0, _to_int(plain.get(f"{OID_OUT}.{if_index}")) or 0, False


async def _port_speed(ip: str, community: str, version: int, if_index: int, seconds: float) -> dict:
    first = await _sample(ip, community, version, if_index)
    t0 = time.monotonic()
    await asyncio.sleep(seconds)
    second = await _sample(ip, community, version, if_index)
    dt = max(0.5, time.monotonic() - t0)
    din = second[0] - first[0]
    dout = second[1] - first[1]
    if din < 0:                 # счётчик перезапустился (перезагрузка/сброс) — считаем по модулю
        din = second[0]
    if dout < 0:
        dout = second[1]
    return {
        "source": "port",
        "if_index": if_index,
        "seconds": round(dt, 1),
        "in_mbps": round(din * 8 / dt / 1e6, 2),
        "out_mbps": round(dout * 8 / dt / 1e6, 2),
        "in_bytes": second[0],
        "out_bytes": second[1],
        "hc": second[2],
        "note": "" if second[2] else "устройство отдаёт 32-битные счётчики — на быстром порту "
                                     "значение может «перескочить»",
    }


def port_speed(ip: str, community: str, version: int, if_index: int, seconds: float = 3.0) -> dict:
    """Замер скорости порта: вход (к абоненту) и выход (от абонента) в Мбит/с.

    Перед замером спрашиваем слой живости (alive.py): если устройство не в сети, счётчики не
    снимаем — замер всё равно вернёт пустое, только оператор прождёт SNMP-таймаут.
    """
    try:
        import alive  # слой живости
        conn = core.connect()
        try:
            row = alive.state_by_ip(conn, ip, kind="device")
        finally:
            conn.close()
        if row is not None and not row["alive"]:
            return {"error": f"устройство не в сети (проверено {row['checked_at']}"
                             f"{', ' + row['error'] if row['error'] else ''})"}
    except Exception:  # noqa: BLE001 — слой недоступен: замер делаем как раньше
        pass
    return asyncio.run(_port_speed(ip, community, version, if_index, seconds))


# --- скорость с BRAS: правила-счётчики в mangle ------------------------------------------
# Берём mangle, а не filter: в mangle action=accept не влияет на фильтрацию пакетов (то есть
# правила ничего не разрешают и не запрещают) — а счётчики байт по адресу абонента видно.
RULE_TX = "equip_monitor_tx"      # от абонента (src-address) — это его отдача
RULE_RX = "equip_monitor_rx"      # к абоненту (dst-address) — это его загрузка


def monitor_rules(api, ip: str, reset: bool = False, create: bool = False) -> dict:
    """Готовит правила-счётчики под адрес абонента и возвращает их байты/пакеты.

    create=False — правила не создаём, а только пользуемся существующими: заведение правил на
    рабочем BRAS делается осознанно, по кнопке в интерфейсе.
    """
    out = {}
    changed = False
    for comment, key in ((RULE_TX, "src-address"), (RULE_RX, "dst-address")):
        rows = api.talk(["/ip/firewall/mangle/print", f"?comment={comment}",
                         "=.proplist=.id,src-address,dst-address,bytes,packets,disabled,comment"])
        if not rows:
            if not create:
                raise RuntimeError(f"на BRAS нет правила-счётчика {comment}")
            api.talk(["/ip/firewall/mangle/add", "=chain=forward", "=action=accept",
                      f"=comment={comment}"])
            rows = api.talk(["/ip/firewall/mangle/print", f"?comment={comment}",
                             "=.proplist=.id,src-address,dst-address,bytes,packets,disabled"])
        if not rows:
            raise RuntimeError(f"не удалось завести правило {comment} на BRAS")
        rule = rows[0]
        cur = (rule.get(key) or "").strip()
        if cur != ip:
            # В правиле остался адрес предыдущего абонента: переставляем на текущий и сразу
            # сбрасываем счётчики, иначе в первый отсчёт попадёт чужой трафик.
            api.talk(["/ip/firewall/mangle/set", f"=numbers={rule['.id']}", f"={key}={ip}"])
            api.talk(["/ip/firewall/mangle/reset-counters", f"=numbers={rule['.id']}"])
            # Счётчики обнуляются не мгновенно: даём устройству долю секунды и перечитываем
            # правило, чтобы базой для следующего отсчёта было настоящее значение с устройства,
            # а не наша «нулёвка» (иначе первый расчёт скорости показывал гигабиты).
            time.sleep(0.6)
            fresh = api.talk(["/ip/firewall/mangle/print", f"?comment={comment}",
                              "=.proplist=.id,bytes,packets"])
            if fresh:
                rule = fresh[0]
            else:
                rule["bytes"] = "0"
                rule["packets"] = "0"
            changed = True
        if reset and not changed:
            api.talk(["/ip/firewall/mangle/reset-counters", f"=numbers={rule['.id']}"])
            rule["bytes"] = "0"
            rule["packets"] = "0"
        out["tx" if key == "src-address" else "rx"] = {
            "bytes": int(rule.get("bytes") or 0), "packets": int(rule.get("packets") or 0)}
    # Перенастроили правило на другого абонента — счётчики сброшены, первый отсчёт будет базовым.
    out["reset"] = changed or reset
    return out


if __name__ == "__main__":
    import argparse
    import sqlite3
    import sys

    ap = argparse.ArgumentParser(description="Замер текущей скорости порта абонента")
    ap.add_argument("--ip", required=True, help="адрес устройства доступа (коммутатор/OLT)")
    ap.add_argument("--if", dest="if_index", type=int, required=True, help="номер порта (if_index)")
    ap.add_argument("--seconds", type=float, default=3.0)
    args = ap.parse_args()

    conn = sqlite3.connect(config.db_path())
    conn.row_factory = sqlite3.Row
    dev = conn.execute("SELECT * FROM devices WHERE ip=?", (args.ip,)).fetchone()
    if not dev:
        print(f"устройство {args.ip} не найдено")
        raise SystemExit(1)
    res = port_speed(dev["ip"], dev["community"], dev["snmp_version"] or 2, args.if_index, args.seconds)
    print(f"{dev['ip']} порт {args.if_index}: к абоненту {res['in_mbps']} Мбит/с, "
          f"от абонента {res['out_mbps']} Мбит/с (за {res['seconds']} с)")
    if res["note"]:
        print("  " + res["note"])
