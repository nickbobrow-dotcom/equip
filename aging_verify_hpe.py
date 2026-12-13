#!/usr/bin/env python3
"""Проверка HP: aging в running и в saved (startup) конфиге."""
import re
import sqlite3
import sys
import time
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, "/var/lib/equip/scripts")
sys.path.insert(0, "/var/www/equip")
import access

c = sqlite3.connect("file:/var/lib/equip/equip.sqlite3?mode=ro", uri=True)
c.row_factory = sqlite3.Row
rows = c.execute("select * from devices where model like 'HPE%' and access_ok=1 order by ip").fetchall()


def work(r):
    d = dict(r)
    ip = d["ip"]
    cli = None
    try:
        cli = access._Telnet(ip, 23, timeout=5.0)
        time.sleep(1.0)
        cli.read(1.8)
        cli.send(d["access_login"] or "admin"); time.sleep(0.55); cli.read(1.1)
        cli.send(access.password_of(d) or ""); time.sleep(0.85); cli.read(1.5)
        for s in ("_cmdline-mode on", "y", "512900"):
            cli.send(s); time.sleep(0.75); cli.read(1.4)
        cli.send("display mac-address aging-time"); time.sleep(1.2)
        run_out = cli.read(2.5).replace("\r", "")
        cli.send("display saved-configuration | include aging"); time.sleep(1.8)
        sav_out = cli.read(3.0).replace("\r", "")
        m = re.search(r"aging time:\s*(\d+)", run_out)
        run = m.group(1) if m else "?"
        m2 = re.search(r"mac-address timer aging\s+(\d+)", sav_out)
        sav = m2.group(1) if m2 else "нет"
        return ip, run, sav
    except Exception as e:
        return ip, f"err:{type(e).__name__}", "?"
    finally:
        if cli:
            try:
                cli.close()
            except Exception:
                pass


res = []
with ThreadPoolExecutor(max_workers=5) as ex:
    for out in ex.map(work, rows):
        res.append(out)

both = [x for x in res if x[1] == "600" and x[2] == "600"]
print(f"HP всего {len(res)}: running=600 и saved=600 — {len(both)}")
for x in res:
    if x not in both:
        print(f"   {x[0]:<15} running={x[1]:<6} saved={x[2]}")
