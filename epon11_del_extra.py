#!/usr/bin/env python3
"""Чистка старых привязок лимита на 11-й серии (FD1108S).

Лимит на этих головах живёт в конфиге ONU (`slot-1 olt-N onu-M`), а в контекст
ONU голова пускает только когда он в работе. Поэтому старые привязки снимаются
удалением самой регистрации офлайн-ONU: `offline-onu del <id>` — уходит и секция
конфига вместе с `ctc egress-policing`.

Удаляем только ONU, которых нет в плане биллинга, которые не в работе и у которых
ни разу не было MAC в таблицах и аренд. Живые ONU не трогаем.

    python3 epon11_del_extra.py --olt 215           # показать список
    python3 epon11_del_extra.py --olt 215 --apply   # удалить и сохранить
"""
import sqlite3
import sys
import time

sys.path.insert(0, "/var/www/equip")
import cdata_epon11 as E
import olt_shaper as S

LOG = "/var/lib/equip/epon11_del_extra.log"


def log(msg: str) -> None:
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')}  {msg}"
    print(line, flush=True)
    with open(LOG, "a") as fh:
        fh.write(line + "\n")


def extras(dev: int) -> list[tuple[int, int, int]]:
    """[(pon, onu_no, кбит/с)] — привязки в конфиге, которых нет в плане."""
    S.OLT_ID = dev
    plan = E.plan_for(dev)
    плановые = {(p, n) for p, n, _ in plan.values()}
    ip = E.head_ip(dev)
    sess = E.Session(ip)
    try:
        sess.login()
        path = E.pull_onu_config(ip, sess)
    finally:
        sess.close()
    got = E._parse_archive(path, ip)

    conn = sqlite3.connect(f"file:{S.DB}?mode=ro", uri=True)
    try:
        rows = conn.execute(
            "select if_index from mac_seen where device_id=?"
            " union select onu_index from lease82 where device_id=?", (dev, dev)).fetchall()
    finally:
        conn.close()
    живые_следы = {r[0] for r in rows}

    out = []
    for (pon, onu), kbps in sorted(got.items()):
        if (pon, onu) in плановые:
            continue
        if pon * 1000 + onu in живые_следы:
            continue
        out.append((pon, onu, kbps))
    return out


def main() -> int:
    dev = int(sys.argv[sys.argv.index("--olt") + 1])
    apply = "--apply" in sys.argv
    todo = extras(dev)
    ip = E.head_ip(dev)
    log(f"{ip}: старых привязок {len(todo)}")
    for pon, onu, kbps in todo[:8]:
        log(f"   olt {pon} onu {onu} — {kbps} кбит/с")
    if not apply or not todo:
        return 0

    sess = E.Session(ip)
    done = 0
    errors = 0
    try:
        sess.login()
        текущий = None
        for pon, onu, kbps in todo:
            if pon != текущий:
                if текущий is not None:
                    sess.cmd("exit", quiet=0.8)
                sess.cmd(f"olt {pon}", quiet=1.2)
                текущий = pon
            out = sess.cmd(f"offline-onu del {onu}", quiet=1.2, cap=15.0)
            if "Error" in out or "Invalid" in out:
                errors += 1
                log(f"   не удалось olt {pon} onu {onu}: {out.strip().splitlines()[-1][:60]}")
            else:
                done += 1
            if done and done % 25 == 0:
                log(f"   удалено {done} из {len(todo)}")
        if текущий is not None:
            sess.cmd("exit", quiet=0.8)
        log(f"   удалено {done}, ошибок {errors}")
        if done:
            res = sess.cmd("system save all", wait=1.0, quiet=6.0, cap=420.0)
            log("   system save all: " + ("сохранено" if "save" in res.lower() or "success" in res.lower() else res.strip()[-60:]))
    finally:
        sess.close()

    осталось = extras(dev)
    log(f"   после чистки старых привязок: {len(осталось)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
