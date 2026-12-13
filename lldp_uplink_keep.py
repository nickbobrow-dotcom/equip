#!/usr/bin/env python3
"""Гарантировать, что на аплинках D-Link LLDP остаётся включённым (tx_and_rx)."""
import re
import sqlite3
import sys
import time
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, "/var/lib/equip/scripts")
sys.path.insert(0, "/var/www/equip")
import access


def rd(cli, w=1.8):
    time.sleep(0.5)
    out = cli.read(w).replace("\r", "")
    n = 0
    while "--More--" in out and n < 6:
        cli.send(" "); time.sleep(0.3); out += cli.read(1.2).replace("\r", ""); n += 1
    return out


def send(cli, s, w=1.8):
    cli.send(s)
    return rd(cli, w)


def work(row):
    d = dict(row)
    conn = sqlite3.connect("file:/var/lib/equip/equip.sqlite3?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    ups = [re.findall(r"\d+", r["if_name"] or "") for r in
           conn.execute("select if_name from ports where device_id=? and usage='uplink'", (d["id"],))]
    conn.close()
    ups = [u[-1] for u in ups if u]
    if not ups:
        return d["ip"], d["model"], "аплинк не указан"
    cli = None
    try:
        cli = access._Telnet(d["ip"], 23, timeout=5.0)
        time.sleep(1.0); cli.read(1.8)
        cli.send(d["access_login"] or "admin"); time.sleep(0.55); cli.read(1.1)
        cli.send(access.password_of(d) or ""); time.sleep(0.9); cli.read(1.6)
        cli.send(""); time.sleep(0.4); cli.read(0.7)
        state = {}
        for u in ups:
            o = send(cli, f"show lldp ports {u}", 2.2)
            if "Invalid" in o or "Invalid input" in o or "Invalid" in o:
                state[u] = "нет LLDP"
                continue
            m = re.search(r"Admin Status\s*:\s*(\S+)", o)
            state[u] = m.group(1) if m else "?"
        need = [u for u, s in state.items() if s.lower() in ("disable", "disabled")]
        if need:
            send(cli, f"config lldp ports {','.join(need)} admin_status tx_and_rx", 2.0)
            send(cli, "save", 4.0)
        after = {}
        for u in ups:
            o = send(cli, f"show lldp ports {u}", 2.0)
            m = re.search(r"Admin Status\s*:\s*(\S+)", o)
            after[u] = m.group(1) if m else "?"
        return d["ip"], d["model"], "аплинк " + ", ".join(f"{u}={after[u]}" for u in ups)
    except Exception as e:
        return d["ip"], d["model"], f"ошибка {type(e).__name__}"
    finally:
        if cli:
            try:
                cli.close()
            except Exception:
                pass


c = sqlite3.connect("file:/var/lib/equip/equip.sqlite3?mode=ro", uri=True)
c.row_factory = sqlite3.Row
rows = c.execute("select * from devices where access_ok=1 and model like 'D-Link%' order by ip").fetchall()

res = []
with ThreadPoolExecutor(max_workers=5) as ex:
    for out in ex.map(work, rows):
        res.append(out)

bad = [r for r in res if "TX_and_RX" not in r[2] and "не указан" not in r[2] and "нет LLDP" not in r[2] and "ошибка" not in r[2]]
print(f"проверено {len(res)}; аплинки не в TX_and_RX: {len(bad)}")
for r in bad:
    print("  ", r[0], r[1][:20], r[2])
open("/var/lib/equip/reports/lldp_uplinks_20261029.log", "w").write(
    "\n".join(f"{a:<15}{b[:22]:<24}{cc}" for a, b, cc in res) + "\n")
