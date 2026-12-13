#!/usr/bin/env python3
"""HPE V1910: aging 600 через SNMP (dot1dTpAgingTime), запись community из базы или 'private'."""
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor

OID = "1.3.6.1.2.1.17.4.2.0"
TARGET = 600
LOG = "/var/lib/equip/reports/aging_rollout_hpe_20261029.log"

c = sqlite3.connect("file:/var/lib/equip/equip.sqlite3?mode=ro", uri=True)
c.row_factory = sqlite3.Row
rows = c.execute("""
    select ip, model, community from devices
    where model like 'HPE%' and access_ok=1 order by ip
""").fetchall()


def one(r):
    ip, model = r["ip"], r["model"]
    rc = (r["community"].decode() if isinstance(r["community"], bytes) else r["community"]) or ""
    comms = [x for x in (rc, "private") if x]
    for comm in comms:
        s = subprocess.run(["snmpset", "-v", "2c", "-c", comm, "-t", "3", "-r", "1", ip, OID, "i", str(TARGET)],
                           capture_output=True, text=True, timeout=25)
        out = (s.stdout or s.stderr).strip()
        if f"= INTEGER: {TARGET}" in out:
            g = subprocess.run(["snmpget", "-v", "2c", "-c", comm, "-t", "3", "-r", "1", ip, OID],
                               capture_output=True, text=True, timeout=20)
            got = (g.stdout or g.stderr).strip().split("INTEGER:")[-1].strip()
            return ip, model, got, got == str(TARGET), "snmp"
    # не вышло — читаем, что стоит
    g = subprocess.run(["snmpget", "-v", "2c", "-c", (comms[0] if comms else "public"), "-t", "2", "-r", "1", ip, OID],
                       capture_output=True, text=True, timeout=15)
    got = (g.stdout or g.stderr).strip().split("INTEGER:")[-1].strip()[:8] or "нет ответа"
    return ip, model, got, got == str(TARGET), "snmp-fail"


log = open(LOG, "w")
res = []
with ThreadPoolExecutor(max_workers=8) as ex:
    for out in ex.map(one, rows):
        res.append(out)
        log.write(f"{out[0]:<15}{out[1][:24]:<26}aging={out[2]:<8}{'OK' if out[3] else 'НЕ ПРИМЕНЕНО'}\n")
        log.flush()

ok = sum(1 for r in res if r[3])
print(f"HPE всего {len(res)}, применено {ok}, не применено {len(res) - ok}")
for r in res:
    if not r[3]:
        print("  ", r[0], r[1][:20], r[2])
log.write(f"\nИТОГО: {ok} из {len(res)}\n")
log.close()
