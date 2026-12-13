#!/usr/bin/env python3
"""Включение option82 на головах — по одной, с проверкой по сохранённому конфигу.

16-я серия: свой формат `vnt` — circuit-id с серийником ONU, remote-id = MAC головы.
12-я серия: встроенный `type3` — circuit-id = MAC ONU, remote-id = MAC головы.
Политика `keep`: чужой option82 не трогаем, свой только добавляем.

Запуск: python3 enable_option82.py 99 122 195
"""
import sys

sys.path.insert(0, "/var/www/equip")
import olt_shaper as S

HEAD16 = [
    "dhcp option82 format user-define vnt ascii cid vlan/slot/ponid/onusn",
    "dhcp option82 format user-define vnt ascii rid oltmac",
    "dhcp option82 format user-define vnt",
    "dhcp option82 policy keep",
    "dhcp option82 enable",
]
HEAD12 = [
    "dhcp-snooping option82 format type3",
    "dhcp-snooping option82 policy keep",
    "dhcp-snooping option82 enable",
]


def run(dev: int) -> None:
    conn = S.sqlite3.connect(f"file:{S.DB}?mode=ro", uri=True)
    try:
        prof = conn.execute("select pon_profile from devices where id=?", (dev,)).fetchone()[0]
        ip = conn.execute("select ip from devices where id=?", (dev,)).fetchone()[0]
    finally:
        conn.close()
    cmds = HEAD16 if prof == "cdata_fd16xxs" else HEAD12
    print(f"=== {ip} (голова {dev}, {prof}) ===", flush=True)
    head = S.Head(dev)
    try:
        head.login()
        head.to_config()
        for c in cmds:
            out = head.cmd(c).replace("\r", "")
            bad = [l.strip() for l in out.split("\n")
                   if "nvalid" in l.lower() or "Unknown" in l or "exist" in l.lower() or "% " in l]
            print(f"   {c[:66]:<66} {'ОШИБКА: ' + bad[0][:40] if bad else 'ок'}", flush=True)
        print("   save:", "сохранено" if head.save() else "НЕ подтвердился", flush=True)
    finally:
        head.close()

    check = S.Head(dev)
    try:
        check.login()
        text = (S.config_from_tftp(check, dev) or "").replace("\r", "")
    finally:
        check.close()
    lines = [l.strip() for l in text.split("\n") if "option82" in l.lower()]
    print(f"   в сохранённом конфиге: {len(lines)} строк(и)", flush=True)
    for l in lines:
        print("     ", l[:100], flush=True)


if __name__ == "__main__":
    for dev in [int(a) for a in sys.argv[1:]]:
        try:
            run(dev)
        except Exception as exc:  # noqa: BLE001
            print(f"голова {dev}: сбой — {exc}", flush=True)
