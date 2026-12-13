#!/usr/bin/env python3
"""Движок ZTE C320 (GPON) для общего шейпера.

Как устроен лимит на этой голове (проверено на 192.168.88.150, ZXPON V1.2.5P3):

  1. Профиль скорости — глобальный:
         profile traffic DOWN-100mb sir 102400 pir 102400
  2. Line-профиль ONU, в нём лимит висит на GEM-портах:
         onu-profile gpon line L100
             fec upstream
             tcont 1 name T-INET profile UP-200mb
             gemport 1 name G-INET unicast tcont 1 dir both
             gemport 1 traffic-limit downstream DOWN-100mb
             gemport 2 name Ext unicast tcont 1 dir both
             gemport 2 traffic-limit downstream DOWN-100mb
  3. ONU привязывается к line-профилю, remote-профиль (VLAN и сервис) остаётся её прежним:
         interface gpon-olt_1/1/1
             onu 13 profile line L100 remote C-DATA_Bridge_vl20

Перезагрузка ONU не нужна: лимит начинает резать сразу после привязки (проверено
счётчиками головы и заливкой: при L30 полка 39 Мбит/с при любой заливке).

Что НЕ работает на этой прошивке и почему здесь не используется:
  * `pon-onu-mng` → `traffic-limit eth_0/1 cir` принимается молча, но в конфиг не пишется;
  * `interface gpon-onu_…` → `traffic-profile … vport 1 direction egress` отвергает любой
    профиль («Traffic profile doesn't exist»), хотя мануал V2.0 его описывает;
  * SET по SNMP не работает (таймаут), привязки профиля к ONU в MIB нет вообще.

Правило простое: класс скорости ONU = класс её line-профиля. Состояние читается из
конфига головы, поэтому «что стоит на самом деле» всегда видно.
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
import equip_core as C  # noqa: E402

PROFILE = "zte_c320"
BASE = 1_000_000          # такт tcont/upstream — не трогаем, лимит только вниз
CBS_MS = 50               # буфер полосы на ZTE: 50 мс, в килобайтах
TCONT = "UP-200mb"        # существующий upstream-профиль, общий для всех ONU

# Куда голова выгружает конфиг по FTP. Адрес и файл доступа — в настройках
# «PON и шейпер»; каталог приёмника — в каталоге данных.
FTP_DROP = config.data_file("ftpdrop")
DEFAULT_LINE = "200mb"    # профиль, на котором сейчас сидят все ONU


def _ftp_host() -> str:
    return S.setting("shaper.ftp_host", "") or S.setting("shaper.tftp_host", "")


def _ftp_creds_path() -> str:
    return S.setting("shaper.ftp_creds", "")


class Session:
    """telnet-сессия ZTE: логин → ZXAN#, дальше `configure terminal` по требованию."""

    PROMPT = re.compile(r"ZXAN(\([^)\n]*\))?#\s*$", re.M)

    def __init__(self, ip: str):
        from hpe1910_recon import clean, device_creds, strip_iac  # noqa: PLC0415
        self.clean, self.strip_iac = clean, strip_iac
        self.user, self.pw = device_creds(ip)
        self.s = socket.create_connection((ip, 23), timeout=10.0)
        self.s.settimeout(0.4)

    def read(self, quiet: float = 1.2, cap: float = 120.0, nudge: bool = True) -> str:
        """Собрать вывод команды до приглашения ZXAN…# 

        Голова иногда встаёт на паузу, не печатая `--More--` (конфиг при этом
        обрывается на середине). Поэтому на любой паузе жмём пробел, как человек,
        и останавливаемся только когда пауза наступила уже после приглашения.
        """
        out, last, start = b"", time.time(), time.time()
        while time.time() - start < cap:
            try:
                data = self.s.recv(65536)
                if not data:
                    break
                text, reply = self.strip_iac(data)
                if reply:
                    self.s.sendall(reply)
                if b"--More--" in text:
                    self.s.sendall(b" ")
                out += text
                last = time.time()
            except socket.timeout:
                pass
            except OSError:
                break
            if time.time() - last > quiet:
                if self.PROMPT.search(self.clean(out.decode("utf-8", "replace"))):
                    break
                if nudge:                 # пауза без --More--: голова ждёт нажатия
                    self.s.sendall(b" ")
                last = time.time()
        return self.clean(out.decode("utf-8", "replace")).replace("\r", "")

    def cmd(self, line: str, quiet: float = 1.2, cap: float = 60.0,
            expect: str | None = None) -> str:
        """Отправить команду и дождаться её эха.

        Голова иногда «съедает» строку (например, `interface gpon-olt_1/1/5`) и отвечает
        на следующую команду в прежнем контексте — тогда ONU уезжает не на тот порт.
        Поэтому без эха команду повторяем.
        """
        last = ""
        for _ in range(3):
            self.s.sendall(line.encode() + b"\r\n")
            out = self.read(quiet, cap)
            text = "\n".join(l.rstrip() for l in out.splitlines() if "--More--" not in l)
            last = text
            body = text[len(line):] if text.startswith(line) else text
            if not text.startswith(line.strip()) and line not in text:
                continue                      # эха нет — команда не дошла
            if expect and expect not in body:
                continue                      # эхо есть, но ответ не тот — повтор
            return text
        return last

    def login(self) -> None:
        self.read(0.8, 10, nudge=False)
        self.s.sendall(self.user.encode() + b"\r\n")
        time.sleep(0.8)
        self.read(0.8, 10, nudge=False)
        self.s.sendall(self.pw.encode() + b"\r\n")
        time.sleep(1.2)
        out = self.read(1.2, 20, nudge=False)
        if "ZXAN" not in out:
            raise RuntimeError("ZTE: вход не удался")
        # Без этого конфиг отдаётся постранично и обрывается на середине (25 КБ из 190).
        # Команда иногда теряется в баннере входа — поэтому повторяем до подтверждения.
        for _ in range(3):
            out = self.cmd("terminal length 0", 1.5, 15.0)
            if "terminal length 0" in out and "% " not in out:
                break

    def close(self) -> None:
        try:
            self.s.close()
        except OSError:
            pass


# ------------------------------------------------------------------ база
def _ip(dev: int) -> str:
    conn = sqlite3.connect(f"file:{S.DB}?mode=ro", uri=True)
    try:
        return conn.execute("select ip from devices where id=?", (dev,)).fetchone()[0]
    finally:
        conn.close()


def tz_key(port: int, onu: int) -> int:
    return C.zte_onu_key(port, onu)


def tz_place(key: int) -> tuple[int, int] | None:
    d = C.zte_onu_from_mac_index(key)
    return d


# ------------------------------------------------------------------ план
def plan_for(dev: int) -> dict[int, int]:
    """{ключ ONU: класс Мбит} из биллинга, как у остальных серий.

    MAC самой ONU ZTE не отдаёт (в базе вместо него серийник), поэтому берём MAC за ONU
    из таблицы MAC головы: `mac_seen.if_index` → (порт, ONU). Несколько абонентов за ONU —
    побеждает действующая услуга с большим классом.
    """
    if getattr(S, "OLT_ID", None) != dev:
        S.OLT_ID = dev
    conn = sqlite3.connect(f"file:{S.DB}?mode=ro", uri=True)
    try:
        rows = conn.execute("select if_index, mac from mac_seen where device_id=?", (dev,)).fetchall()
    finally:
        conn.close()

    best: dict[str, tuple[int, str]] = {}
    for mac, ip, status, rate in S.services():
        cls = S.mbit(rate)
        if cls:
            key = S.norm_mac(mac)
            old = best.get(key)
            if old is None or (status == "активен" and old[1] != "активен") or (status == old[1] and cls > old[0]):
                best[key] = (cls, status)

    plan: dict[int, int] = {}
    for idx, mac in rows:
        got = best.get(S.norm_mac(mac))
        if not got:
            continue
        place = C.zte_onu_from_mac_index(int(idx))
        if not place:
            continue
        key = tz_key(*place)
        cls = got[0]
        if key not in plan or cls > plan[key]:
            plan[key] = cls
    return plan


def plan_pids(dev: int) -> dict[int, int]:
    return plan_for(dev)


# ------------------------------------------------------------------ чтение головы

def _cls_of(name: str) -> int | None:
    """Класс скорости из имени профиля: L100 → 100, 200mb → 200."""
    m = re.search(r"(\d+)", name or "")
    return int(m.group(1)) if m else None


SLOT: dict[int, int] = {}          # слот головы: .150 — 1, .151 — 2


ZTE_PORT_PER_SLOT = 16


def port_global(slot: int, local: int) -> int:
    """Сквозной номер порта, как его считает таблица MAC головы (слот 2 → 17…32)."""
    return (slot - 1) * ZTE_PORT_PER_SLOT + local


def port_split(global_port: int) -> tuple[int, int]:
    slot = (global_port - 1) // ZTE_PORT_PER_SLOT + 1
    return slot, (global_port - 1) % ZTE_PORT_PER_SLOT + 1


def _slot_of(text: str) -> int:
    m = re.search(r"gpon-olt_1/(\d+)/\d+", text)
    return int(m.group(1)) if m else 1


def _parse_states(text: str) -> dict[int, bool]:
    out: dict[int, bool] = {}
    for line in text.splitlines():
        m = re.match(r"\s*gpon-onu_1/\d+/(\d+):(\d+)\s+(.*)$", line)
        if m:
            out[tz_key(int(m.group(1)), int(m.group(2)))] = "OffLine" not in m.group(3)
    return out


def _bindings(block: str, port: int) -> dict[int, tuple[str, str]]:
    """Из блока порта: {ключ ONU: (line-профиль, remote-профиль)}."""
    out: dict[int, tuple[str, str]] = {}
    for line in block.splitlines():
        m = re.match(r"\s*onu (\d+) profile\s+line (\S+) remote (\S+)", line)
        if m:
            out[tz_key(port, int(m.group(1)))] = (m.group(2), m.group(3))
    return out


_TEXT: dict[int, str] = {}          # последний снятый конфиг головы — для сверок без повторного чтения


def _ftp_creds() -> tuple[str, str]:
    path = _ftp_creds_path()
    if not path:
        raise RuntimeError("не задан файл доступа FTP в настройках шейпера")
    with open(path, encoding="utf-8") as fh:
        d = dict(l.split("=", 1) for l in fh.read().splitlines() if "=" in l)
    return d["user"].strip(), d["pass"].strip()


def config_via_ftp(s: Session, ip: str) -> str | None:
    """Снять конфиг головы через её же выгрузку на наш FTP и вернуть текстом.

    Голова кладёт СОХРАНЁННЫЙ конфиг (startrun.dat), не рабочий — это то, что переживёт
    перезагрузку, и именно его сравниваем с планом. Пароль в вывод не попадает.
    """
    user, pw = _ftp_creds()
    host = _ftp_host()
    if not host:
        return None
    path = os.path.join(FTP_DROP, ip, "startrun.dat")
    before = os.path.getmtime(path) if os.path.exists(path) else 0
    out = s.cmd(f"upload cfg startrun.dat ftp ip {host} user {user} password {pw}", 3.0, 180.0)
    if "Successfully" not in out:
        return None
    for _ in range(20):
        if os.path.exists(path) and os.path.getmtime(path) > before:
            time.sleep(0.3)                       # дать приёмнику дописать файл
            try:
                with open(path, errors="replace") as f:
                    return f.read()
            except OSError:
                return None
        time.sleep(0.5)
    return None


def _binds_from_config(text: str) -> dict[int, tuple[str, str]]:
    """Привязки из полного конфига: идём по секциям `interface gpon-olt_1/<слот>/<порт>`."""
    binds: dict[int, tuple[str, str]] = {}
    cur = None
    for line in text.splitlines():
        m = re.match(r"interface gpon-olt_1/(\d+)/(\d+)", line)
        if m:
            cur = port_global(int(m.group(1)), int(m.group(2)))
            continue
        m = re.match(r"\s*onu (\d+) profile\s+line (\S+) remote (\S+)", line)
        if m and cur is not None:
            binds[tz_key(cur, int(m.group(1)))] = (m.group(2), m.group(3))
    return binds


def snapshot(dev: int, ports: list[int] | None = None) -> tuple[dict[int, tuple[str, str]], dict[int, bool]]:
    """Привязки и состояние ONU.

    Основной путь — выгрузка конфига по FTP (`upload cfg startrun.dat ftp …`): файл приходит
    целиком (193 КБ за пару секунд), тогда как `show running-config` по telnet отдаётся
    нестабильно — обрывается на ~25 КБ и рвёт сессию. Запасной путь — чтение по одному
    PON-порту (~5 КБ за 3 с), он остаётся на случай, если FTP-приёмник недоступен.
    """
    ip = _ip(dev)
    s = Session(ip)
    problem = ""
    try:
        s.login()
        text = config_via_ftp(s, ip)
        binds: dict[int, tuple[str, str]] = {}
        if text:
            slot = _slot_of(text)
            SLOT[dev] = slot
            binds = _binds_from_config(text)
            _TEXT[dev] = text
        states = _parse_states(s.cmd("show gpon onu state", 1.5, 120.0))
        # Привязок заметно меньше, чем ONU в состоянии, — значит прочитали не всё.
        # Такое состояние сохранять нельзя, иначе пятиминутка решит, что лимитов нет,
        # и начнёт ставить их заново. Тогда — по портам, как раньше.
        if not binds or (states and len(binds) < 0.9 * len(states)):
            if text:
                print(f"ZTE {ip}: по FTP привязок {len(binds)} против {len(states)} ONU — "
                      f"читаю по портам", flush=True)
            listed = s.cmd("show running-config | include interface gpon-olt", 1.5, 40.0)
            slot = _slot_of(listed)
            SLOT[dev] = slot
            if ports is None:
                ports = sorted({int(m) for m in re.findall(rf"gpon-olt_1/{slot}/(\d+)", listed)})
            if not ports:
                raise RuntimeError("не нашёл PON-портов в конфиге")
            binds = {}
            for port in ports:
                block = s.cmd(f"show running-config interface gpon-olt_1/{slot}/{port}", 2.0, 60.0)
                binds.update(_bindings(block, port_global(slot, port)))
        # Порция — это осознанно неполное чтение (apply читает только нужные порты),
        # поэтому 90 % от всех ONU проверяем лишь при полном обходе.
        if ports is None and states and len(binds) < 0.9 * len(states):
            raise RuntimeError(f"привязок {len(binds)} против {len(states)} ONU — чтение оборвалось")
        return binds, states
    except Exception as exc:                        # noqa: BLE001
        problem = str(exc)
        raise RuntimeError(f"ZTE {ip}: голову не прочитать — {problem}") from exc
    finally:
        s.close()


def state_from_head(dev: int) -> dict[int, int]:
    binds, _ = snapshot(dev)
    state: dict[int, int] = {}
    for key, (line, _remote) in binds.items():
        cls = _cls_of(line)
        if cls:
            state[key] = cls
    return state


# ------------------------------------------------------------------ запись
def _existing(s: Session) -> tuple[set[str], set[str]]:
    """Имена уже созданных профилей: (профили скорости, line-профили)."""
    traffic = {m for m in re.findall(r"Name\s*:(\S+)", s.cmd("show gpon profile traffic", 1.5, 40.0))}
    lines = {m for m in re.findall(r"onu-profile gpon line (\S+)",
                                   s.cmd("show running-config | include onu-profile gpon line", 1.5, 40.0))}
    return traffic, lines


def _ensure_profiles(s: Session, classes: set[int]) -> None:
    """Создать/обновить профили скорости и line-профили для нужных классов.

    Профили пишутся всегда одними и теми же командами: повтор для существующего
    профиля ничего не портит, зато не нужно отдельно выяснять, что там уже есть.
    """
    have_traffic, have_lines = _existing(s)
    for cls in sorted(classes):
        traf = f"DOWN-{cls}mb"
        burst = max(64, round(cls * 128 * CBS_MS / 1024))   # 50 мс полосы; голова считает CBS в КБ
        if traf in have_traffic and f"L{cls}" in have_lines:
            # буфер доставляем и уже созданным профилям: правится на месте, привязки целы
            s.cmd("configure terminal", 1.0, expect="(config)#")
            s.cmd("gpon", 1.0, expect="(config-gpon)#")
            s.cmd(f"profile traffic {traf} sir {cls * 1024} pir {cls * 1024} "
                  f"cbs {burst} pbs {burst}", 1.2)
            s.cmd("end", 0.8)
            continue
        s.cmd("configure terminal", 1.0, expect="(config)#")
        s.cmd("gpon", 1.0, expect="(config-gpon)#")
        if traf not in have_traffic:
            s.cmd(f"profile traffic {traf} sir {cls * 1024} pir {cls * 1024} "
                  f"cbs {burst} pbs {burst}", 1.2)
        s.cmd("end", 0.8)
        s.cmd("configure terminal", 1.0, expect="(config)#")
        s.cmd("pon", 1.0, expect="(config-pon)#")
        s.cmd(f"onu-profile gpon line L{cls}", 1.2)
        for c in ("fec upstream",
                  f"tcont 1 name T-INET profile {TCONT}",
                  "gemport 1 name G-INET unicast tcont 1 dir both",
                  f"gemport 1 traffic-limit downstream {traf}",
                  "gemport 2 name Ext unicast tcont 1 dir both",
                  f"gemport 2 traffic-limit downstream {traf}"):
            s.cmd(c)
        # Без commit голова не даёт привязывать ONU: "modified but not committed".
        s.cmd("commit", 1.2, 40.0)
        s.cmd("end", 0.6)
        S.log(f"  ZTE: профиль класса {cls} Мбит готов ({traf} → L{cls})")


ZTE_FAILS = config.data_file("zte_fails.json")
BACKOFF = 1800


def _fails() -> dict[str, list]:
    """Отсечка: какие ONU недавно не привязались, чтобы не ходить по ним каждые 5 минут."""
    try:
        with open(ZTE_FAILS, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _fails_save(data: dict[str, list]) -> None:
    try:
        with open(ZTE_FAILS, "w", encoding="utf-8") as f:
            json.dump(data, f)
    except OSError:
        pass


def _save(dev: int) -> None:
    """Записать конфиг в постоянный. Вызывается только когда привязка подтвердилась чтением."""
    s = Session(_ip(dev))
    try:
        s.login()
        s.cmd("write", 1.5, 90.0)
    finally:
        s.close()


def apply(dev: int, todo: dict[int, int] | None = None,
          binds: dict[int, tuple[str, str]] | None = None) -> dict[int, int]:
    """Привязать ONU к line-профилю своего класса. Возвращает подтверждённое чтением."""
    if getattr(S, "OLT_ID", None) != dev:
        S.OLT_ID = dev
    plan = plan_for(dev)
    wanted = dict(plan) if todo is None else {k: plan[k] for k in todo if k in plan}
    if not wanted:
        return {}
    fails = _fails()
    now = time.time()
    quiet = [k for k in wanted
             if f"{dev}:{k}" in fails and now - int(fails[f"{dev}:{k}"][0]) < BACKOFF]
    for k in quiet:
        wanted.pop(k, None)
    if quiet:
        S.log_repeat(f"zte:{dev}:backoff:{len(quiet)}",
                     f"ZTE: голова {dev} — {len(quiet)} ONU недавно не привязывались, пропускаю")
    if not wanted:
        return {}

    if binds is None:
        # читаем только те порты, где есть что менять: полный обход головы стоит ~60 с
        need = sorted({port_split(tz_place(k)[0])[1] for k in wanted if tz_place(k)})
        binds, _states = snapshot(dev, ports=need)
    current = {}
    for key, (line_name, remote) in binds.items():
        place = tz_place(key)
        if place:
            current[key] = (place[0], place[1], remote)

    if dev not in SLOT:
        probe = Session(_ip(dev))
        try:
            probe.login()
            SLOT[dev] = _slot_of(probe.cmd("show running-config | include interface gpon-olt", 1.5, 40.0))
        finally:
            probe.close()

    ip = _ip(dev)
    s = Session(ip)
    done = 0
    failed = 0
    try:
        s.login()
        _ensure_profiles(s, set(wanted.values()))
        s.cmd("configure terminal", 1.0, expect="(config)#")
        for key, cls in sorted(wanted.items()):
            spot = current.get(key)
            if not spot:
                failed += 1
                fails[f"{dev}:{key}"] = [now, int((fails.get(f"{dev}:{key}") or [0, 0])[1]) + 1]
                S.log(f"  ZTE: ONU {key} нет в конфиге головы — пропускаю")
                continue
            port, onu, remote = spot
            # После каждой ONU выходим в общий режим: если входить из одного интерфейса
            # сразу в другой, голова «съедает» команду интерфейса и ONU уходит не на тот порт.
            pslot, plocal = port_split(port)
            s.cmd(f"interface gpon-olt_1/{pslot}/{plocal}", 1.2, expect="(config-if)#")
            out = s.cmd(f"onu {onu} profile line L{cls} remote {remote}", 1.5, expect="Successful")
            s.cmd("exit", 0.8, expect="(config)#")
            if "Successful" in out:
                done += 1
            else:
                failed += 1
                S.log(f"  ZTE: ONU {onu} на порту {port} не приняла привязку: {' '.join(out.split())[-90:]}")
        s.cmd("end", 0.6)
    finally:
        s.close()

    # snapshot читает порты в локальной нумерации слота, а ключи — в сквозной
    touched = sorted({(tz_place(k) or (0, 0))[0] for k in wanted if tz_place(k)})
    local = sorted({port_split(p)[1] for p in touched})
    again, _st = snapshot(dev, ports=local)
    actual = {k: _cls_of(v[0]) for k, v in again.items()}
    confirmed = {k: cls for k, cls in wanted.items() if actual.get(k) == cls}
    if confirmed:                          # в флеш — только подтверждённое чтением, иначе пишем впустую
        _save(dev)
    for k in wanted:                       # не привязалось — не дёргать полчаса
        key = f"{dev}:{k}"
        if k in confirmed:
            fails.pop(key, None)
        else:
            fails[key] = [now, int((fails.get(key) or [0, 0])[1]) + 1]
    _fails_save(fails)
    S.log(f"ZTE: голова {dev} — привязано {done}, сбоев {failed}, подтверждено чтением {len(confirmed)} из {len(wanted)}")
    return confirmed


# ------------------------------------------------------------------ сверка
TODO: dict[int, dict[int, int]] = {}


def check(dev: int, keep: str | None = None) -> int:
    """0 — совпало, 1 — расхождения, 2 — голову не прочитать."""
    plan = plan_for(dev)
    if not plan:
        print(f"голова {dev}: план пуст — нечего сверять")
        return 0
    try:
        binds, states = snapshot(dev)
    except Exception as exc:                       # noqa: BLE001
        print(f"голова {dev}: не удалось прочитать голову — {exc}")
        return 2

    got: dict[int, int] = {}
    for key, (line_name, _remote) in binds.items():
        cls = _cls_of(line_name)
        if cls:
            got[key] = cls

    ok = wrong = missing = offline = 0
    diffs: dict[int, int] = {}
    for key, cls in plan.items():
        have = got.get(key)
        place = tz_place(key)
        spot = f"порт {place[0]} ONU {place[1]}" if place else str(key)
        if have == cls:
            ok += 1
            continue
        if not states.get(key, True):               # OffLine — лимит некуда ставить
            offline += 1
            print(f"            ОФЛАЙН: {spot} — встанет сам, когда ONU вернётся")
            continue
        if have is None:
            missing += 1
        else:
            wrong += 1
        diffs[key] = cls
        print(f"            {'НЕТ ЛИМИТА' if have is None else 'РАСХОЖДЕНИЕ'}: {spot} — на голове {have}, ждали {cls}")

    TODO[dev] = diffs
    print(f"голова {dev}: в плане {len(plan)} ONU | совпало {ok} | нет лимита {missing} | не то {wrong} | офлайн {offline}")
    if diffs:
        print(f"          ИТОГ по голове {dev}: расхождения (выше)")
        return 1
    S.state_save(dev, {o: S.profile_id(c) for o, c in got.items()})   # классы → id профилей
    print(f"          ИТОГ по голове {dev}: совпало с планом ✔ (состояние обновлено)")
    return 0


def fix(dev: int) -> int:
    todo = TODO.get(dev) or {}
    if not todo:
        return 0
    applied = apply(dev, todo)
    print(f"голова {dev}: дописано {len(applied)} ONU из {len(todo)} разошедшихся")
    if applied:
        S.state_save(dev, {o: S.profile_id(c) for o, c in applied.items()})
    return len(applied)

