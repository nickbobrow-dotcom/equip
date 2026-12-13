#!/usr/bin/env python3
"""3Com 2928/2920/2952 (как HP: _cmdline-mode on) и Huawei S5320: aging 600 + save."""
import re
import sqlite3
import sys
import time
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, "/var/lib/equip/scripts")
sys.path.insert(0, "/var/www/equip")
import access

TARGET = "600"
LOG = "/var/lib/equip/reports/aging_rollout_3com_huawei_20261029.log"

c = sqlite3.connect("file:/var/lib/equip/equip.sqlite3?mode=ro", uri=True)
c.row_factory = sqlite3.Row
rows = c.execute("""select * from devices
                    where (vendor='3Com' or vendor='Huawei') and access_ok=1 order by vendor, ip""").fetchall()


def rd(cli, w=1.6):
    time.sleep(0.5)
    return cli.read(w).replace("\r", "")


def send(cli, s, w=1.6):
    cli.send(s)
    return rd(cli, w)


def work(r):
    d = dict(r)
    ip, vendor = d["ip"], d["vendor"]
    cli = None
    try:
        cli = access._Telnet(ip, 23, timeout=5.0)
        time.sleep(1.0)
        cli.read(1.8)
        cli.send(d["access_login"] or "admin"); time.sleep(0.6); cli.read(1.2)
        cli.send(access.password_of(d) or ""); time.sleep(1.0); cli.read(1.8)

        if vendor == "3Com":
            for s in ("_cmdline-mode on", "y", "512900"):
                cli.send(s); time.sleep(0.85); cli.read(1.6)
            send(cli, "system-view", 1.4)
            send(cli, f"mac-address timer aging {TARGET}", 1.4)
            send(cli, "quit", 1.2)
            out = send(cli, "display mac-address aging-time", 1.6)
            sav_cmd = "save force"
        else:
            send(cli, "system-view", 1.6)
            send(cli, f"mac-address aging-time {TARGET}", 1.6)
            send(cli, "return", 1.4)
            out = send(cli, "display mac-address aging-time", 1.8)
            sav_cmd = "save"

        m = re.search(r"aging[- ]time[:\s]+(\d+)", out, re.I)
        got = m.group(1) if m else "?"
        if got != TARGET:
            return ip, vendor, got, False, "not-set"

        if sav_cmd == "save force":
            sv = send(cli, "save force", 3.5)
            # перечитать сохранённый конфиг
            chk = send(cli, "display saved-configuration | include aging", 2.5)
            saved = "aging" in chk.lower() and TARGET in chk
        else:
            send(cli, "save", 1.8)
            send(cli, "Y", 4.0)
            chk = send(cli, "display saved-configuration | include aging", 3.0)
            saved = TARGET in chk
        return ip, vendor, got, True, "saved" if saved else "save?"
    except Exception as e:
        return ip, vendor, f"err:{type(e).__name__}", False, "err"
    finally:
        if cli:
            try:
                cli.close()
            except Exception:
                pass


res = []
with ThreadPoolExecutor(max_workers=4) as ex:
    for out in ex.map(work, rows):
        res.append(out)
        print(f"{out[0]:<15}{out[1]:<8}aging={out[2]:<6}{out[4]}")

open(LOG, "w").write("\n".join(f"{r[0]}\t{r[1]}\t{r[2]}\t{r[4]}" for r in res) +
                     f"\n\nИТОГО: {sum(1 for r in res if r[3] and r[4]=='saved')} из {len(res)}\n")
