#!/usr/bin/env python3
"""Раскатка aging 600 на SNR, Qtech QSW и Cisco C3550.

SNR/QSW: enable -> config -> mac-address-table aging-time 600 -> end -> write -> Y
Cisco  : enable -> configure terminal -> mac address-table aging-time 600 -> end -> write memory
После записи значение перечитывается с устройства.
"""
import re
import sqlite3
import sys
import time
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, "/var/lib/equip/scripts")
sys.path.insert(0, "/var/www/equip")
import access

TARGET = "600"
LOG = "/var/lib/equip/reports/aging_rollout_snr_20261029.log"

c = sqlite3.connect("file:/var/lib/equip/equip.sqlite3?mode=ro", uri=True)
c.row_factory = sqlite3.Row

rows = c.execute("""
    select d.ip, d.model from devices d
    where (d.model like 'SNR-%' or d.model like 'QSW-%' or d.model like 'Cisco %')
      and d.access_ok=1
    order by d.ip
""").fetchall()
DEVS = {r["ip"]: dict(c.execute("select * from devices where ip=?", (r["ip"],)).fetchone()) for r in rows}


def drain(cli, wait=2.0, max_pages=8):
    out = cli.read(wait).replace("\r", "")
    n = 0
    while "--More--" in out and n < max_pages:
        cli.send(" ")
        time.sleep(0.35)
        out += cli.read(1.3).replace("\r", "")
        n += 1
    return out


def send(cli, s, wait=1.5):
    cli.send(s)
    time.sleep(0.55)
    return drain(cli, wait)


def login(d):
    cli = access._Telnet(d["ip"], 23, timeout=5.0)
    time.sleep(1.1)
    cli.read(1.9)
    cli.send(d["access_login"] or "admin")
    time.sleep(0.65)
    cli.read(1.2)
    cli.send(access.password_of(d) or "")
    time.sleep(0.9)
    cli.read(1.6)
    cli.send("")
    time.sleep(0.45)
    cli.read(0.8)
    send(cli, "enable")
    return cli


def work(row):
    ip, model = row["ip"], row["model"]
    d = DEVS[ip]
    cli = None
    try:
        cli = login(d)
        if model.lower().startswith("cisco"):
            send(cli, "configure terminal")
            send(cli, f"mac address-table aging-time {TARGET}")
            send(cli, "end")
            out = send(cli, "show mac address-table aging-time")
            vals = re.findall(r"^\s*\d+\s+(\d+)\s*$", out, re.M)
            if not vals:
                vals = re.findall(r"Global Aging Time:\s*(\d+)", out)
            got = vals[0] if vals else "?"
            ok = got == TARGET
            if ok:
                send(cli, "write memory", 3.0)
        else:
            send(cli, "config")
            send(cli, f"mac-address-table aging-time {TARGET}")
            send(cli, "end")
            out = send(cli, "show mac-address-table aging-time")
            m = re.search(r"Aging-time is:(\d+)", out)
            got = m.group(1) if m else "?"
            ok = got == TARGET
            if ok:
                send(cli, "write")
                send(cli, "Y", 2.5)
        return ip, model, got, ok
    except Exception as e:
        return ip, model, f"ошибка:{type(e).__name__}", False
    finally:
        if cli:
            try:
                cli.close()
            except Exception:
                pass


log = open(LOG, "w")
res = []
with ThreadPoolExecutor(max_workers=4) as ex:
    for out in ex.map(work, rows):
        res.append(out)
        log.write(f"{out[0]:<15} {out[1][:26]:<28} aging={out[2]} {'OK' if out[3] else 'НЕ ПРИМЕНЕНО'}\n")
        log.flush()

ok = [r for r in res if r[3]]
bad = [r for r in res if not r[3]]
print(f"всего {len(res)}: применено {len(ok)}, не применено {len(bad)}")
for r in bad:
    print(f"   {r[0]:<15}{r[1][:26]:<28}{r[2]}")
log.write(f"\nИТОГО: применено {len(ok)} из {len(res)}\n")
log.close()
