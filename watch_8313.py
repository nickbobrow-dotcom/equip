#!/usr/bin/env python3
"""Слежение: совпадают ли перезагрузки 192.168.83.13 с DHCP-всплесками 8 клиентов."""
import re
import subprocess
import time

IPS = {"10.20.4.21", "10.20.4.143", "10.20.20.88", "10.20.20.66",
       "10.20.6.27", "10.20.15.9", "10.20.6.87", "10.20.13.136"}
LOG = "/var/lib/equip/reports/watch_8313.log"
DUR = 6 * 60 * 60

pat = re.compile(r"^(\S+) .* dhcp,info bras-dhcp:: \S+ (assigned|deassigned) ([\d.]+) for ")


def uptime():
    p = subprocess.run(["snmpget", "-v2c", "-c", "public", "-t", "3", "-r", "1", "-Ovq",
                        "192.168.83.13", "1.3.6.1.2.1.1.3.0"], capture_output=True, text=True, timeout=15)
    return (p.stdout or p.stderr).strip()


def secs(s):
    m = re.match(r"(\d+):(\d+):(\d+):(\d+)\.(\d+)", s)
    if not m:
        return None
    d, h, mi, se = map(int, m.groups()[:4])
    return d * 86400 + h * 3600 + mi * 60 + se


out = open(LOG, "w")
up0 = uptime()
base = secs(up0)
print(f"старт: uptime={up0} ({base} с)")
out.write(f"старт {time.strftime('%H:%M:%S')} uptime={up0}\n")
out.flush()

pos = 0
t0 = time.time()
last_up = base
while time.time() - t0 < DUR:
    cur = uptime()
    cs = secs(cur)
    if cs is not None and last_up is not None and cs < last_up:
        line = f"{time.strftime('%H:%M:%S')} ПЕРЕЗАГРУЗКА: было {last_up} с, стало {cs} с"
        print(line, flush=True)
        out.write(line + "\n"); out.flush()
    last_up = cs if cs is not None else last_up

    with open("/var/log/bras-dhcp/" + time.strftime("%Y-%m-%d.log"), errors="replace") as f:
        f.seek(pos)
        chunk = f.read()
        pos = f.tell()
    hits = []
    for line in chunk.split("\n"):
        m = pat.match(line)
        if m and m.group(3) in IPS and m.group(2) == "deassigned":
            hits.append(m.group(1)[11:19])
    if hits:
        line = f"{time.strftime('%H:%M:%S')} DHCP: {len(hits)} событий ({', '.join(hits[:4])}), uptime={cur}"
        print(line, flush=True)
        out.write(line + "\n"); out.flush()
    time.sleep(20)
out.write("конец наблюдения\n")
out.close()
print("наблюдение завершено")
