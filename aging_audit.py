#!/usr/bin/env python3
"""Сверка aging на всём парке D-Link: фактическое значение с каждого устройства."""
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

rows = c.execute("select ip, model from devices where model like 'D-Link%' order by ip").fetchall()


def read_one(r):
    ip = r["ip"]
    cli = None
    try:
        cli = access._Telnet(ip, 23, timeout=4.0)
        time.sleep(0.8)
        cli.read(1.5)
        cli.send("admin")
        cli.read(1.0)
        cli.send(access.password_of({"ip": ip}) if False else "")
        cli.read(1.2)
    except Exception:
        pass
    finally:
        if cli:
            try:
                cli.close()
            except Exception:
                pass
    return ip, r["model"], "n/a"


DEVS = {}
for row in rows:
    DEVS[row["ip"]] = dict(c.execute("select * from devices where ip=?", (row["ip"],)).fetchone())


def probe(r):
    ip = r["ip"]
    d = DEVS[ip]
    cli = None
    try:
        cli = access._Telnet(ip, 23, timeout=4.0)
        time.sleep(0.8)
        cli.read(1.5)
        cli.send(d["access_login"] or "admin")
        cli.read(1.0)
        cli.send(access.password_of(d) or "")
        cli.read(1.3)
        cli.send("")
        cli.read(0.7)
        cli.send("show fdb aging_time")
        time.sleep(0.8)
        out = cli.read(1.8).replace("\r", "")
        m = re.search(r"=\s*(\d+)", out)
        return ip, r["model"], (m.group(1) if m else "?")
    except Exception as e:
        return ip, r["model"], f"ошибка:{type(e).__name__}"
    finally:
        if cli:
            try:
                cli.close()
            except Exception:
                pass


res = []
with ThreadPoolExecutor(max_workers=6) as ex:
    for out in ex.map(probe, rows):
        res.append(out)

from collections import Counter
print("значения aging:", Counter(x[2] for x in res).most_common())
bad = [x for x in res if x[2] not in ("1200", "600")]
print(f"всего {len(res)}, не на целевом значении: {len(bad)}")
for ip, model, v in bad:
    print(f"   {ip:<15}{model[:26]:<28}{v}")
