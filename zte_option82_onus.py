#!/usr/bin/env python3
"""Включение dhcp-option82 на vport 1 всех ONU головы ZTE C320.

Зачем: глобального выключателя мало — на ZTE опция вставляется только там,
где на vport ONU стоит `dhcp-option82 enable vport 1`.

Список ONU берётся из сохранённого конфига головы (по секциям `interface gpon-onu_...`),
а не из базы, — так в работу попадают ровно те ONU, что реально сконфигурированы.

    python3 zte_option82_onus.py 112          # показать, что будет сделано
    python3 zte_option82_onus.py 112 --apply  # выполнить и записать конфиг
"""
import re
import sys
import time

sys.path.insert(0, "/var/www/equip")
import zte_c320 as Z

LOG = "/var/lib/equip/zte_option82.log"


def log(msg: str) -> None:
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')}  {msg}"
    print(line, flush=True)
    with open(LOG, "a") as fh:
        fh.write(line + "\n")


def onu_list(dev: int) -> list[str]:
    """Все ONU головы по её сохранённому конфигу."""
    ip = Z._ip(dev)
    s = Z.Session(ip)
    try:
        s.login()
        text = (Z.config_via_ftp(s, ip) or "").replace("\r", "")
    finally:
        s.close()
    if not text:
        raise RuntimeError(f"ZTE {ip}: конфиг не прочитан")
    return sorted({m.group(1) for m in re.finditer(r"^interface (gpon-onu_\S+)", text, re.M)})


def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__)
        return 2
    dev = int(sys.argv[1])
    apply = "--apply" in sys.argv
    ip = Z._ip(dev)
    onus = onu_list(dev)
    log(f"ZTE {ip}: ONU в конфиге — {len(onus)}")
    if not apply:
        log("режим просмотра, ничего не меняю")
        return 0

    s = Z.Session(ip)
    done, failed = 0, []
    try:
        s.login()
        s.cmd("configure terminal", quiet=1.2, cap=10.0)
        for i, onu in enumerate(onus, 1):
            try:
                got = s.cmd(f"interface {onu}", quiet=1.0, cap=12.0)
                if "config-if" not in got:
                    failed.append(onu)
                    continue
                s.cmd("dhcp-option82 enable vport 1", quiet=0.8, cap=10.0)
                s.cmd("exit", quiet=0.7, cap=8.0)
                done += 1
            except Exception as exc:  # noqa: BLE001
                failed.append(f"{onu}:{str(exc)[:40]}")
            if i % 25 == 0:
                log(f"  {i}/{len(onus)} — прошло {done}, ошибок {len(failed)}")
        s.cmd("exit", quiet=1.0, cap=10.0)
        log(f"ZTE {ip}: включено на {done} ONU, ошибок {len(failed)}")
        if failed:
            log("  не получилось: " + ", ".join(failed[:10]))
        if done:
            out = s.cmd("write", quiet=1.5, cap=90.0)
            log("  write: " + " ".join(out.split())[:80])
    finally:
        s.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
