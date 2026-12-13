#!/usr/bin/env python3
"""Движок BDCOM P3310 (EPON) для общего шейпера.

Механизм лимита — свой, не C-Data: у BDCOM каждая ONU живёт отдельным интерфейсом
`interface epon 0/<pon>:<onu>`, а полоса режется строкой

    epon sla downstream pir <кбит/с> cir <кбит/с>

внутри этого интерфейса (проверено на живом P3310B, софт 10.1.0B). Минимум pir — 30760.
Строки `cir 1000` держим как в заводском шаблоне T1: полка не нужна, режет именно pir.

Сопоставление с биллингом идёт НЕ по MAC самой ONU (на BDCOM он в биллинге не встречается,
проверено: 0 из 37), а по MAC за ONU — таблица `mac_seen` по `if_index`, который у этой
серии совпадает с `onu_index`. Абонент за ONU ровно один; если вдруг несколько — берём
старший тариф, чтобы не порезать сильнее, чем человек платит.

Голова не отдаёт статусы ONU по SNMP (`onus.status` пустой), поэтому фильтра живости нет:
на потерянной ONU конфиг всё равно записывается и применится при регистрации.
"""

from __future__ import annotations

import json
import os
import re
import socket
import sqlite3
import sys
import time

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)

import config  # noqa: E402
config.load_env()
sys.path.insert(0, os.path.join(config.data_dir(), "scripts"))
import olt_shaper as S  # noqa: E402
import cdata_epon11 as C  # noqa: E402  (kbps_of / pid_of — общий перевод класс↔кбит/с)

PROFILE = "bdcom_epon"
MIN_KBPS = 30760          # нижняя граница pir на P3310: ниже железо не принимает
CIR = 1000                # как в заводском шаблоне T1
FAILS = config.data_file("bdcom_fails.json")   # отсечка: ONU, которым лимит не встал
BACKOFF = 1800

TODO: dict[int, dict[int, int]] = {}


def _fails() -> dict[str, list]:
    try:
        with open(FAILS) as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _fails_save(data: dict[str, list]) -> None:
    cutoff = time.time() - 86400
    data = {k: v for k, v in data.items() if v and int(v[0]) > cutoff}
    try:
        with open(FAILS, "w") as fh:
            json.dump(data, fh)
    except OSError:
        pass


class Session:
    """telnet-сессия BDCOM: логин → enable → config. Приглашения Switch# и Switch_config#."""

    PROMPT = re.compile(r"Switch(_config)?(#|_epon[^\s#]*#)\s*$", re.M)

    def __init__(self, ip: str):
        from hpe1910_recon import clean, device_creds, strip_iac  # noqa: PLC0415
        self.clean, self.strip_iac = clean, strip_iac
        self.user, self.pw = device_creds(ip)
        self.s = socket.create_connection((ip, 23), timeout=10.0)
        self.s.settimeout(0.4)

    def read(self, quiet: float = 0.8, cap: float = 30.0) -> str:
        out, last, start = b"", time.time(), time.time()
        while time.time() - start < cap:
            try:
                d = self.s.recv(65536)
                if not d:
                    break
                t, r = self.strip_iac(d)
                if r:
                    self.s.sendall(r)
                if b"--More--" in t:
                    self.s.sendall(b" ")          # пагинация: досылаем пробел
                out += t
                last = time.time()
            except socket.timeout:
                pass
            except OSError:
                break
            txt = out.decode("utf-8", "replace")
            if self.PROMPT.search(txt.rstrip()) and time.time() - last > 0.3:
                break
            if time.time() - last > quiet:
                break
        return self.clean(out.decode("utf-8", "replace"))

    def cmd(self, line: str, wait: float = 0.5, quiet: float = 2.0, cap: float = 45.0) -> str:
        self.s.sendall(line.encode() + b"\r\n")
        time.sleep(wait)
        return self.read(quiet, cap)

    def login(self) -> None:
        self.read(2.0, 12.0)
        self.s.sendall(self.user.encode() + b"\r\n")
        time.sleep(1.2)
        self.read(1.0, 8.0)
        self.s.sendall(self.pw.encode() + b"\r\n")
        time.sleep(1.5)
        self.read(1.5, 10.0)
        self.cmd("enable", wait=0.6, quiet=2.0)
        # без этого конфиг отдаётся страницами и обрывается на «--More--»
        self.cmd("terminal length 0", wait=0.5, quiet=2.0)
        # и без широкого экрана статусы ONU ломаются переносом («auto_conf|igured»)
        self.cmd("terminal width 200", wait=0.5, quiet=2.0)

    def config(self) -> None:
        self.cmd("config", wait=0.6, quiet=2.0)

    def close(self) -> None:
        try:
            self.s.close()
        except OSError:
            pass


def _ip(device_id: int) -> str:
    conn = sqlite3.connect(f"file:{S.DB}?mode=ro", uri=True)
    try:
        row = conn.execute("select ip from devices where id=?", (device_id,)).fetchone()
    finally:
        conn.close()
    if not row:
        raise SystemExit(f"нет устройства {device_id}")
    return row[0]


def _port_name(pon: str, onu_no: int) -> str:
    """"EPON0/2" + 27 → "epon 0/2:27" (так BDCOM зовёт интерфейс ONU)."""
    m = re.search(r"(\d+)/(\d+)", pon or "")
    if not m:
        raise ValueError(f"непонятный порт: {pon!r}")
    return f"epon {m.group(1)}/{m.group(2)}:{onu_no}"


def plan_for(device_id: int) -> dict[int, tuple[str, int, int]]:
    """{индекс ONU: (интерфейс, номер ONU, кбит/с)} по тарифам биллинга."""
    svcs = {S.norm_mac(mac): (ip, st, rate) for mac, ip, st, rate in S.services()}
    conn = sqlite3.connect(f"file:{S.DB}?mode=ro", uri=True)
    try:
        onus = conn.execute("select onu_index, onu_no, pon_port from onus where device_id=?",
                            (device_id,)).fetchall()
        behind: dict[int, list[str]] = {}
        for ifx, mac in conn.execute("select if_index, mac from mac_seen where device_id=?",
                                     (device_id,)):
            behind.setdefault(ifx, []).append(mac)
    finally:
        conn.close()

    out: dict[int, tuple[str, int, int]] = {}
    for idx, onu_no, pon in onus:
        rates = []
        for mac in behind.get(idx, []):
            hit = svcs.get(S.norm_mac(mac))
            if hit and str(hit[2]).isdigit():
                rates.append(int(hit[2]))
        if not rates:
            continue
        try:
            out[idx] = (_port_name(pon, onu_no), onu_no, C.kbps_of(int(round(max(rates) / 1_000_000))))
        except ValueError:
            continue
    return out


def plan_pids(device_id: int) -> dict[int, int]:
    """{индекс ONU: класс} — для общего состояния (единицы как у 12/16-й серии)."""
    out: dict[int, int] = {}
    for onu, (_port, _no, kbps) in plan_for(device_id).items():
        pid = C.pid_of(kbps)
        if pid is not None:
            out[onu] = pid
    return out


def state_from_head(device_id: int) -> dict[int, int]:
    """{индекс ONU: класс} — что реально стоит на голове (по running-config)."""
    ip = _ip(device_id)
    sess = Session(ip)
    try:
        sess.login()
        text = sess.cmd("show running-config", wait=1.0, quiet=6.0, cap=180.0)
    finally:
        sess.close()
    got = _parse(text)
    conn = sqlite3.connect(f"file:{S.DB}?mode=ro", uri=True)
    try:
        places = {(r[2] or "", r[1]): r[0] for r in conn.execute(
            "select onu_index, onu_no, pon_port from onus where device_id=?", (device_id,))}
    finally:
        conn.close()
    out: dict[int, int] = {}
    for (pon, onu_no), kbps in got.items():
        idx = places.get((pon, onu_no))
        pid = C.pid_of(kbps)
        if idx is not None and pid is not None:
            out[idx] = pid
    return out


def _parse(text: str) -> dict[tuple[str, int], int]:
    """{(порт, номер ONU): кбит/с} из running-config."""
    found: dict[tuple[str, int], int] = {}
    cur = None
    for line in text.replace("\r", "").split("\n"):
        m = re.match(r"\s*interface\s+EPON(\d+/\d+):(\d+)\s*$", line, re.I)
        if m:
            cur = (f"EPON{m.group(1)}", int(m.group(2)))
            continue
        if re.match(r"\s*interface\s+", line, re.I):
            cur = None
            continue
        mm = re.search(r"epon sla downstream pir (\d+)", line)
        if mm and cur:
            found[cur] = int(mm.group(1))
    return found


ONLINE = "auto_configured"     # остальные статусы (lost, deregistered) — ONU не в сети


def _parse_states(text: str) -> dict[tuple[str, int], str]:
    """{(порт, номер ONU): статус} из `show epon onu-information` (нужен terminal width 200)."""
    out: dict[tuple[str, int], str] = {}
    for line in text.replace("\r", "").split("\n"):
        m = re.match(r"\s*EPON(\d+/\d+):(\d+)\s+\S+\s+\S+\s+\S+\s+\S+\s+\S+\s+(\S+)", line)
        if m:
            out[(f"EPON{m.group(1)}", int(m.group(2)))] = m.group(3)
    return out


def _states(sess: Session) -> dict[tuple[str, int], str]:
    return _parse_states(sess.cmd("show epon onu-information", wait=1.0, quiet=8.0, cap=120.0))


def _save(ip: str) -> None:
    """Сохранить конфиг. Один раз, после того как всё реально встало.

    Раньше `write` шёл в каждом проходе, да ещё и по три раза на попытку: команда sla
    возвращается без ошибки, даже когда голова её не применила, поэтому «поставлено»
    считалось по отсутствию ошибки. Теперь сохраняем один раз и только если чтение
    головы подтвердило хотя бы одну ONU — иначе флеш головы пишется впустую.
    """
    sess = Session(ip)
    try:
        sess.login()                                     # логин уже оставляет нас в enable
        out = sess.cmd("write", wait=1.0, quiet=8.0, cap=120.0)
        ok = bool(re.search(r"OK!?|success|done", out, re.I))
        S.log(f"BDCOM: {ip} — запись конфига: {'сохранено' if ok else 'НЕ подтвердилось'}")
    finally:
        sess.close()


def _push(ip: str, items: dict[int, tuple[str, int, int]]) -> tuple[int, int, set[int]]:
    """Один проход по ONU: зайти в интерфейс, поставить sla, сохранить конфиг.

    Возвращает (поставлено, сбоев, индексы ONU не в сети) — офлайновые повторять бессмысленно.
    """
    sess = Session(ip)
    done = failed = 0
    offline: set[int] = set()
    try:
        sess.login()
        states = _states(sess)
        sess.config()
        for onu, (port, onu_no, kbps) in sorted(items.items(), key=lambda kv: kv[1][0]):
            key = (f"EPON{port.split()[1].split(':')[0]}", onu_no)
            st = states.get(key)
            if st and st != ONLINE:
                S.log(f"   {ip}: {port} — не в сети ({st}), вернусь, когда появится")
                offline.add(onu)
                continue
            value = max(MIN_KBPS, kbps)
            out = ""
            for attempt in range(3):
                if attempt:
                    sess.cmd("exit", wait=0.4, quiet=2.0)   # выйти из возможного чужого контекста
                out = sess.cmd(f"interface {port}", wait=0.9, quiet=3.0)
                if re.search(r"epon\s*\d+/\d+:\d+#", out, re.I):
                    break                      # вошли именно в интерфейс этой ONU
            else:
                S.log(f"   {ip}: {port} — интерфейс не открылся, пропуск")
                failed += 1
                continue
            out = sess.cmd(f"epon sla downstream pir {value} cir {CIR}", wait=1.0, quiet=3.5)
            if re.search(r"Error|Invalid|Incomplete|Ambiguous|Unknown", out, re.I):
                S.log(f"   {ip}: {port} — голова не приняла значение: {out.strip()[:80]}")
                failed += 1
            else:
                done += 1
            sess.cmd("exit", wait=0.6, quiet=2.0)
    finally:
        sess.close()
    return done, failed, offline


def apply(device_id: int, todo: dict[int, int] | None = None) -> dict[int, int]:
    """Поставить лимиты. Возвращает подтверждённое чтением головы.

    Голова иногда «проглатывает» команду, не ответив ошибкой (видно по конфигу: строка
    не появилась). Поэтому проход повторяется по тем ONU, которые не встали, — до трёх раз.
    Если и после этого не встало — ONU уходит в отсечку на полчаса, иначе пятиминутная
    проверка будет каждые пять минут тратить на неё по несколько минут.
    """
    full = plan_for(device_id)
    targets = dict(full) if todo is None else {o: full[o] for o in todo if o in full}
    if not targets:
        return {}

    ip = _ip(device_id)
    wanted = todo if todo is not None else plan_pids(device_id)
    now = time.time()
    fails = _fails()
    skipped = [o for o in targets
               if f"{device_id}:{o}" in fails and now - int(fails[f"{device_id}:{o}"][0]) < BACKOFF]
    for o in skipped:
        targets.pop(o, None)
    if skipped:
        S.log_repeat(f"bdcom:{device_id}:backoff:{len(skipped)}",
                     f"BDCOM: {ip} — пропускаю {len(skipped)} ONU, недавно не принимались, повтор позже")
    if not targets:
        return {}

    done = failed = 0
    remaining = dict(targets)
    gone: set[int] = set()
    actual: dict[int, int] = {}
    for rnd in range(3):
        d, f, off = _push(ip, remaining)
        done += d
        failed += f
        gone |= off
        for o in off:
            remaining.pop(o, None)
        actual = state_from_head(device_id)
        left = {o: v for o, v in remaining.items() if actual.get(o) != wanted.get(o)}
        if not left:
            break
        if rnd < 2:
            S.log(f"BDCOM: {ip} — проход {rnd + 1}: не встало {len(left)} из {len(remaining)}, повтор")
        remaining = left
        if not left:
            break

    # не встало ни с какого раза — не дёргать полчаса
    for o in remaining:
        fails[f"{device_id}:{o}"] = [now, int((fails.get(f"{device_id}:{o}") or [0, 0])[1]) + 1]
    for o in gone:                       # офлайновые тоже: сессию ради них не открываем
        fails[f"{device_id}:{o}"] = [now, int((fails.get(f"{device_id}:{o}") or [0, 0])[1]) + 1]
    for o in set(targets) - set(remaining) - gone:
        fails.pop(f"{device_id}:{o}", None)
    _fails_save(fails)

    if gone:
        S.log(f"BDCOM: {ip} — {len(gone)} ONU не в сети, лимит им поставится, когда вернутся")

    if not actual:                       # раундов не было — читаем один раз
        actual = state_from_head(device_id)
    confirmed = {o: pid for o, pid in wanted.items() if actual.get(o) == pid}
    if confirmed:                        # писать в флеш только когда что-то действительно изменилось
        _save(ip)
    S.log(f"BDCOM: голова {device_id} — встало {len(confirmed)} из {len(wanted)}"
          + (f", сбоев {failed}" if failed else "")
          + (f", офлайн {len(gone)}" if gone else ""))
    return confirmed


def check(device_id: int, keep: str | None = None) -> int:
    """0 — совпало, 1 — расхождения, 2 — голову не прочитать."""
    plan = plan_for(device_id)
    if not plan:
        print(f"голова {device_id}: план пуст — нечего сверять")
        return 0
    try:
        ip = _ip(device_id)
        states: dict[tuple[str, int], str] = {}
        sess = Session(ip)
        try:
            sess.login()
            text = sess.cmd("show running-config", wait=1.0, quiet=8.0, cap=180.0)
            states = _states(sess)
        finally:
            sess.close()
    except Exception as exc:                      # noqa: BLE001
        print(f"голова {device_id}: не удалось прочитать конфиг — {exc}")
        return 2

    if keep:
        with open(keep, "w") as f:
            f.write(text)
        print(f"голова {device_id}: конфиг сохранён в {keep}")

    got = _parse(text)
    ok = wrong = missing = offline = 0
    diffs: dict[int, int] = {}
    for onu, (port, onu_no, kbps) in plan.items():
        pon = port.split()[1].split(":")[0]
        key = (f"EPON{pon}", onu_no)
        have = got.get(key)
        if have == max(MIN_KBPS, kbps):
            ok += 1
            continue
        st = states.get(key)
        if st and st != ONLINE:                 # lost / deregistered — лимит некуда ставить
            offline += 1
            print(f"            ОФЛАЙН: {port} ({st}) — встанет сам, когда ONU вернётся")
            continue
        if have is None:
            missing += 1
            diffs[onu] = kbps
            print(f"            НЕТ ЛИМИТА: {port} (ждали {kbps})")
        else:
            wrong += 1
            diffs[onu] = kbps
            print(f"            РАСХОЖДЕНИЕ: {port} — на голове {have}, ждали {kbps}")
    TODO[device_id] = diffs
    print(f"голова {device_id}: в плане {len(plan)} ONU | совпало {ok} | нет лимита {missing} | не то {wrong} | офлайн {offline}")
    if diffs:
        print(f"          ИТОГ по голове {device_id}: расхождения (выше)")
        return 1
    S.state_save(device_id, {o: pid for o, pid in plan_pids(device_id).items()
                             if got.get((f"EPON{plan[o][0].split()[1].split(':')[0]}", plan[o][1]))
                             == max(MIN_KBPS, plan[o][2])})
    print(f"          ИТОГ по голове {device_id}: совпало с планом ✔ (состояние обновлено)")
    return 0


def fix(device_id: int) -> int:
    todo = TODO.get(device_id) or {}
    if not todo:
        return 0
    applied = apply(device_id, todo)
    print(f"голова {device_id}: дописано {len(applied)} ONU из {len(todo)} разошедшихся")
    if applied:
        S.state_save(device_id, applied)
    return len(applied)
