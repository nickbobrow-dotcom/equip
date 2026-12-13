#!/usr/bin/env python3
"""HP V1910: aging 600 через полный CLI (_cmdline-mode on / 512900) + save force."""
import re
import sqlite3
import sys
import time
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, "/var/lib/equip/scripts")
sys.path.insert(0, "/var/www/equip")
import access

TARGET = "600"
LOG = "/var/lib/equip/reports/aging_rollout_hpe_cli_20261029.log"

c = sqlite3.connect("file:/var/lib/equip/equip.sqlite3?mode=ro", uri=True)
c.row_factory = sqlite3.Row
rows = c.execute("select * from devices where model like 'HPE%' and access_ok=1 order by ip").fetchall()


def rd(cli, w=1.6):
    time.sleep(0.5)
    out = cli.read(w).replace("\r", "")
    n = 0
    while "--More--" in out and n < 6:
        cli.send(" ")
        time.sleep(0.3)
        out += cli.read(1.2).replace("\r", "")
        n += 1
    return out


def send(cli, s, w=1.6):
    cli.send(s)
    return rd(cli, w)


def work(r):
    d = dict(r)
    ip = d["ip"]
    cli = None
    try:
        cli = access._Telnet(ip, 23, timeout=5.0)
        time.sleep(1.1)
        cli.read(1.9)
        cli.send(d["access_login"] or "admin")
        time.sleep(0.6)
        cli.read(1.2)
        cli.send(access.password_of(d) or "")
        time.sleep(0.9)
        cli.read(1.6)
        cli.send("_cmdline-mode on")
        rd(cli, 1.2)
        cli.send("y")
        rd(cli, 1.2)
        cli.send("512900")
        rd(cli, 2.0)
        send(cli, "system-view", 1.4)
        send(cli, f"mac-address timer aging {TARGET}", 1.4)
        send(cli, "quit", 1.2)
        out = send(cli, "display mac-address aging-time", 1.6)
        m = re.search(r"aging time:\s*(\d+)", out)
        got = m.group(1) if m else "?"
        if got == TARGET:
            sv = send(cli, "save force", 3.5)
            ok = "successfully" in sv.lower()
            tail = "saved" if ok else "SAVE?"
        else:
            tail = "not-set"
        return ip, d["model"], got, got == TARGET, tail
    except Exception as e:
        return ip, d["model"], f"ошибка:{type(e).__name__}", False, "err"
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
        log.write(f"{out[0]:<15}{out[1][:24]:<26}aging={out[2]:<6}{out[4]}\n")
        log.flush()

ok = [x for x in res if x[3] and x[4] == "saved"]
print(f"HPE всего {len(res)}: выставлено и сохранено {len(ok)}")
for x in res:
    if x[0] not in {y[0] for y in ok}:
        print(f"   {x[0]:<15}{x[1][:22]:<24}aging={x[2]} {x[4]}")
log.write(f"\nИТОГО сохранено {len(ok)} из {len(res)}\n")
log.close()
