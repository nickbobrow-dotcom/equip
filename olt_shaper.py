#!/usr/bin/env python3
"""Шейпер абонентов на C-Data OLT (GPON, 16-я серия): ставит лимит по скорости тарифа.

Два источника:
  1) класс скорости — прямо из биллинга, мостиком: service_inet.service_provision.get
     (`service.rate_in`, входящая скорость услуги, бит/с). Данные свежие на момент прогона;
     тот же мостик использует штатный сбор equip (bill_pull.py, раз в 30 минут);
  2) абонент → ONU — из `mac_seen` в equip.sqlite3 (её собирает сам equip, свежесть минуты).

Применение — одна telnet-сессия головы: `ont port car <порт> <ONU> eth <порт> outbound <профиль>`,
конфиг сохраняется один раз в конце.

Профили на голове: id = Мбит (1..200), для 300/400/500/800/1000 — 251..255.

Запуск:
    olt_shaper.py --dry-run            # показать план, ничего не менять
    olt_shaper.py                      # применить и напечатать аудит привязок
    olt_shaper.py --check              # частая дешёвая проверка всех голов с галочкой (для крона)
    olt_shaper.py --check --olt 179    # только одна голова
    olt_shaper.py --olt 179            # другая голова

`--check` — рабочий режим для расписания: считает свежий план из биллинга (доли секунды, без
обращения к голове; список услуг берётся один раз на все головы), сравнивает с состоянием
`shaper_state` («что уже стоит») и открывает сессию головы только если что-то разошлось. Нет
расхождений — нет ни записи в голову, ни строки в журнале. Состояние ведёт скрипт: после каждого
применения, а при первом запуске снимает его с самой головы (из `show saved-config`), чтобы не
переписывать всё заново.

Применение разрешено только если у устройства включён флаг «шейпер» (в панели, карточка
оборудования, галочка «ограничивать скорость абонентов»); иначе скрипт только объяснит и выйдет.
План (`--dry-run`) считается всегда — это чтение.

Журнал: /var/log/olt_shaper.log
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
import time
from datetime import datetime

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
import config  # noqa: E402
config.load_env()
import access  # noqa: E402
import bill_pull  # noqa: E402
import equip_core as core  # noqa: E402
import settings_schema as st  # noqa: E402

DB = config.db_path()
DEFAULT_OLT = 132            # голова Новосельцево (C-Data FD1608S); другая — через --olt
OLT_ID = DEFAULT_OLT
ETH = 1                      # порт ONU, на который вешаем лимит
LOG = "/var/log/olt_shaper.log"
BIG = {300: 251, 400: 252, 500: 253, 800: 254, 1000: 255}   # классы 300+ живут в id 251..255
NO_LIMIT_EPON = 1        # заводской сервис-профиль EPON (`srvprofile_1`) — без ds-policing
_SERVICES: list | None = None                                 # кэш услуг биллинга на время процесса


def log(text: str) -> None:
    """Журнал шейпера — в stdout: крон сам направляет его в /var/log/olt_shaper.log.

    Файл здесь не открываем: крон уже перенаправляет вывод в этот же файл, и каждая
    строка ложилась бы дважды (проверено на живой автоматике).
    """
    print(f"{datetime.now():%Y-%m-%d %H:%M:%S} {text}", flush=True)


THROTTLE_FILE = config.data_file("log_throttle.json")
_SETTING_CACHE: dict[str, str] = {}


def setting(key: str, default: str = "") -> str:
    """Значение из реестра; одно чтение на процесс, чтобы не открывать базу в цикле."""
    if key not in _SETTING_CACHE:
        conn = core.connect()
        try:
            _SETTING_CACHE[key] = st.effective(conn, key) or default
        finally:
            conn.close()
    return _SETTING_CACHE[key]


def log_repeat(key: str, text: str, seconds: int = 3600) -> None:
    """Та же строка не чаще раза в час — для «ONU всё ещё офлайн», которые не меняются сутками.

    Ключ включает число ONU, поэтому как только оно изменилось, строка выходит сразу.
    Без этого один и тот же офлайн-набор давал по шесть строк каждые пять минут, и в
    журнале не было видно ничего другого.
    """
    try:
        with open(THROTTLE_FILE, encoding="utf-8") as f:
            seen = json.load(f)
    except Exception:
        seen = {}
    now = int(time.time())
    if now - int(seen.get(key, 0)) < seconds:
        return
    seen[key] = now
    seen = {k: v for k, v in seen.items() if now - int(v) < 86400}
    try:
        with open(THROTTLE_FILE, "w", encoding="utf-8") as f:
            json.dump(seen, f)
    except OSError:
        pass
    log(text)


def mbit(bps) -> int | None:
    """бит/с → класс в Мбит. None — скорости нет или класс нецелый (профиля под него нет)."""
    try:
        value = int(bps)
    except (TypeError, ValueError):
        return None
    if value <= 0:
        return None
    m = value / 1_000_000
    return int(round(m)) if abs(m - round(m)) < 0.05 else None


def profile_id(mbit_val: int | None) -> int | None:
    """id профиля на голове для класса скорости; None — профиля нет, ставить нечего."""
    if mbit_val is None:
        return None
    if mbit_val in BIG:
        return BIG[mbit_val]
    return mbit_val if 1 <= mbit_val <= 200 else None


def mbit_of_pid(pid: int | None) -> int | None:
    """id профиля -> класс скорости в Мбит (251 → 300 и т.д.)."""
    if pid is None:
        return None
    for mb, big_id in BIG.items():
        if big_id == pid:
            return mb
    return pid


def de_term(text: str) -> str:
    """Разобрать вывод головы как терминал.

    Голова обрывает длинную строку на границе экрана и дорисовывает остаток управляющими
    символами: `\b` стирает предыдущий символ, `\\x00` — мусор просмотра. Без этой обработки
    строка вида `ont add 1 8 … ont-srvprofile-id 100` приходит как `… ont-srvprofile-id   --More`
    и разбор решает, что привязки нет (ложное расхождение, за которым идёт повторная запись).
    """
    out: list[str] = []
    for ch in text:
        if ch == "\b":
            if out:
                out.pop()
        elif ch == "\x00":
            continue
        else:
            out.append(ch)
    return "".join(out)


def norm_mac(m: str) -> str:
    return re.sub(r"[^0-9a-f]", "", (m or "").lower())


def port_number(place: str) -> int | None:
    """«gpon 0/0/2» / «pon0/0/1» / «PON-порт 1» → номер порта для команд головы."""
    nums = re.findall(r"\d+", place or "")
    return int(nums[-1]) if nums else None


def onu_places(device_id: int | None = None) -> dict[int, tuple[int, int]]:
    """{индекс ONU: (номер PON-порта, номер ONU)} — готовое место из базы (таблица `onus`).

    Расшифровывать индекс самим нельзя: у 16-й, 12-й и 11-й серии C-Data формулы разные.
    Место уже разобрал штатный сбор, и только он знает все три семейства.
    """
    conn = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    try:
        rows = conn.execute("select onu_index, pon_port, onu_no from onus where device_id=?",
                            (device_id or OLT_ID,)).fetchall()
    finally:
        conn.close()
    out: dict[int, tuple[int, int]] = {}
    for idx, pon_port, onu_no in rows:
        port = port_number(pon_port)
        if port and onu_no:
            out[int(idx)] = (port, int(onu_no))
    return out


def place(onu_index: int) -> tuple[int, int]:
    """Индекс ONU → (PON-порт, номер ONU) по правилу 16-й серии — запасной путь.

    Основной путь — `onu_places()` из базы: он верен и для 12-й, и для 11-й серии.
    """
    return ((onu_index & 0xF000) >> 12) + 1, onu_index & 0xFFF


# ------------------------------------------------------------------ источники
def services(refresh: bool = False) -> list[tuple[str, str, str, str | None]]:
    """[(MAC, IP, статус, rate_in)] — услуги из биллинга, мостиком (свежие на момент прогона).

    Список кэшируется на время процесса: при проверке всех голов биллинг опрашивается один раз,
    а не по разу на голову (запрос весит ~1.5 МБ и ~0.8 с).
    """
    global _SERVICES
    if _SERVICES is not None and not refresh:
        return _SERVICES
    try:
        _timeout = int(setting("billing.timeout", "120") or 120)
    except ValueError:
        _timeout = 120
    data = bill_pull.bridge("service_inet.service_provision.get", timeout=_timeout,
                            base=setting("billing.bridge_url", bill_pull.BRIDGE))
    if data.get("errno") not in (0, "0", None):
        raise RuntimeError(f"биллинг вернул ошибку: errno={data.get('errno')}")
    out: list[tuple[str, str, str, str | None]] = []
    for acc in (data.get("account") or {}).values():
        status = "заблокирован" if str(acc.get("block")) == "1" else "активен"
        rate_in = (acc.get("service") or {}).get("rate_in")
        for pr in (acc.get("params") or {}).values():
            mac = (pr or {}).get("mac")
            ip = ((pr or {}).get("ip") or "").strip()
            if mac and ip:
                out.append((mac, ip, status, rate_in))
    _SERVICES = out
    return out


def onu_by_mac() -> dict[str, int]:
    """{MAC: индекс ONU} по свежайшей записи mac_seen, но только по реально существующим ONU.

    Проверка обязательна: в mac_seen попадаются записи с индексом, которого на голове нет
    (например 0x80004 — голова отвечает «The ONT does not exist»). Существующие ONU знает
    таблица `onus`, её наполняет сбор с головы.
    """
    conn = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    try:
        rows = conn.execute(
            "select m.mac, m.if_index, max(m.last_seen) from mac_seen m "
            "join onus o on o.device_id = m.device_id and o.onu_index = m.if_index "
            "where m.device_id = ? group by m.mac", (OLT_ID,)).fetchall()
    finally:
        conn.close()
    return {norm_mac(r[0]): int(r[1]) for r in rows}


def onu_by_lease(device_id: int | None = None) -> dict[str, int]:
    """{MAC: индекс ONU} по арендам DHCP с option82 (таблица `lease82`).

    Это точнее `mac_seen`: circuit-id несёт серийник ONU, поэтому клиент находится, даже если
    его MAC не попал в MAC-таблицу головы. Собирает `dhcp82.py`; если таблицы нет — пусто.
    """
    conn = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    try:
        rows = conn.execute(
            "select l.mac, l.onu_index from lease82 l "
            "join onus o on o.device_id = l.device_id and o.onu_index = l.onu_index "
            "where l.device_id = ? and l.seen_at > datetime('now', '-1 day')",
            (device_id or OLT_ID,)).fetchall()
    except sqlite3.OperationalError:
        return {}                        # таблицы ещё нет — работаем как раньше
    finally:
        conn.close()
    return {norm_mac(r[0]): int(r[1]) for r in rows}


def shaper_enabled(device_id: int | None = None) -> bool:
    """Включён ли шейпер у этого устройства (флаг в панели, колонка devices.shaper)."""
    conn = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    try:
        row = conn.execute("select shaper from devices where id=?", (device_id or OLT_ID,)).fetchone()
    except sqlite3.OperationalError:
        return False                      # колонки нет — значит флаг ещё не заводили
    finally:
        conn.close()
    return bool(row and row[0])


def uplink_onus(device_id: int | None = None) -> set[int]:
    """Индексы ONU, помеченных магистралью (`devices.onu_uplink`, формат `5:41`)."""
    dev = device_id or OLT_ID
    conn = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    try:
        return core.onu_uplink_indexes(conn, dev)
    except sqlite3.OperationalError:
        return set()
    finally:
        conn.close()


def state_all(device_id: int | None = None) -> dict[int, int]:
    """{индекс ONU: профиль} — что, по нашей записи, уже стоит на голове."""
    conn = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    try:
        rows = conn.execute("select onu_index, profile_id from shaper_state "
                            "where device_id=? and onu_index > 0",
                            (device_id or OLT_ID,)).fetchall()
    except sqlite3.OperationalError:
        return {}                        # таблицы нет — считаем, что ещё ничего не применяли
    finally:
        conn.close()
    return {int(r[0]): int(r[1]) for r in rows}


def state_initialized(device_id: int) -> bool:
    """Состояние уже читали: есть записи или маркер пустой головы onu_index=0."""
    conn = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    try:
        return conn.execute("select 1 from shaper_state where device_id=? limit 1",
                            (device_id,)).fetchone() is not None
    except sqlite3.OperationalError:
        return False
    finally:
        conn.close()


def state_save(device_id: int, mapping: dict[int, int]) -> None:
    """Запомнить, что применено (или снято с головы) — чтобы следующая проверка была дешёвой."""
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    rows = [(device_id, 0, -1, now)]      # маркер «состояние прочитано»
    rows += [(device_id, int(onu), int(pid), now) for onu, pid in mapping.items()]
    conn = sqlite3.connect(DB, timeout=60)
    try:
        conn.execute("PRAGMA busy_timeout=60000")
        conn.executemany(
            "insert into shaper_state (device_id, onu_index, profile_id, applied_at) values (?,?,?,?) "
            "on conflict(device_id, onu_index) do update set profile_id=excluded.profile_id, "
            "applied_at=excluded.applied_at", rows)
        conn.commit()
    finally:
        conn.close()


def state_forget(device_id: int, onus) -> None:
    """Убрать из состояния ONU, с которых лимит снят (или которых больше нет в плане)."""
    onus = [int(o) for o in onus]
    if not onus:
        return
    conn = sqlite3.connect(DB, timeout=60)
    try:
        conn.execute("PRAGMA busy_timeout=60000")
        marks = ", ".join("?" * len(onus))
        conn.execute(f"delete from shaper_state where device_id=? and onu_index in ({marks})",
                     (int(device_id), *onus))
        conn.commit()
    finally:
        conn.close()


def state_from_head(device_id: int | None = None) -> dict[int, int]:
    """Снять привязки прямо с головы (из её конфига) — для первого прогона.

    Нужно, чтобы первая же проверка не «применяла» заново то, что уже стоит.
    У 16-й серии привязки лежат в `show saved-config` строками `ont port car …,` у EPON — в
    `show current-config` внутри строки регистрации ONU (`ont add … ont-srvprofile-id N`).
    ONU без явного профиля сервиса в состояние не попадают: лимита у них нет, план их досчитает.
    """
    dev = device_id or OLT_ID
    if is_epon11(dev):                                  # 11-я серия читается своим движком
        import cdata_epon11
        return cdata_epon11.state_from_head(dev)
    if is_bdcom(dev):                                   # BDCOM P3310 — своим
        import bdcom_epon
        return bdcom_epon.state_from_head(dev)
    if is_zte(dev):                                     # ZTE C320 — своим
        import zte_c320
        # Движок ZTE думает классами (300/500 Мбит), а план и состояние — id профилей
        # (251/253). Без перевода пять минут каждый раз видит те же ONU «изменёнными»
        # и заново пишет их на голову.
        return {o: profile_id(c) for o, c in zte_c320.state_from_head(dev).items()}
    head = Head(dev)
    try:
        head.login()
        if head.epon:
            head.to_config()
        # Конфиг приходит файлом по TFTP — это точнее и быстрее чтения с экрана.
        # Файл — СОХРАНЁННЫЙ конфиг, поэтому если он расходится с планом, дело может быть
        # просто в несохранённом конфиге (см. save(); снятое по TFTP видно и в архиве).
        text = (config_from_tftp(head, dev) or "").replace("\r", "")
        if "ont " not in text:                 # не пришёл — читаем с экрана, как раньше
            if head.epon:
                text = de_term(head.cmd("show current-config").replace("\r", ""))
            else:
                head.cmd("end")
                head.cmd("end")
                text = de_term(head.cmd("show saved-config").replace("\r", ""))
    finally:
        head.close()
    by_place = {pl: idx for idx, pl in onu_places(dev).items()}
    found: dict[int, int] = {}
    for line in text.split("\n"):
        m = re.match(r"\s*ont port car (\d+) (\d+) eth \d+ outbound (\d+)", line)
        if not m:                                # строка регистрации ONU на EPON с нашим профилем
            m = re.search(r"^\s*ont add (\d+) (\d+) .*?ont-srvprofile-id (\d+)\s*$", line)
        if m:
            port, onu, pid = (int(x) for x in m.groups())
            idx = by_place.get((port, onu))
            if idx:
                found[idx] = pid
    if head.epon:
        # Профиль 1 — заводской, без ограничения: в состояние не пишем.
        found = {o: p for o, p in found.items() if p != NO_LIMIT_EPON}
    return found


def build_plan(verbose: bool = False, quiet: bool = False) -> dict[int, int]:
    """{индекс ONU: профиль}. Лимит ставим всем, включая заблокированных (решение от 16.10).

    Если на одной ONU оказались разные классы (например старая заблокированная услуга и
    действующая), выигрывает класс действующей услуги; при двух действующих с разными
    классами ONU не трогаем вовсе.
    """
    onus = {**onu_by_mac(), **onu_by_lease()}   # аренды с option82 главнее MAC-таблиц
    places = onu_places()
    uplink = uplink_onus()                       # за терминалом коммутатор/OLT — лимит не ставим
    chosen: dict[int, tuple[int, bool]] = {}      # индекс ONU -> (профиль, услуга активна)
    skipped = {"без скорости": 0, "нет профиля": 0, "нет ONU": 0, "конфликт": 0, "нет места": 0,
               "магистраль": 0}
    for mac, ip, status, rate in services():
        active = status != "заблокирован"
        cls = mbit(rate)
        if cls is None:
            skipped["без скорости" if not rate else "нет профиля"] += 1
            continue
        pid = profile_id(cls)
        if pid is None:
            skipped["нет профиля"] += 1
            log(f"  нет профиля под скорость {cls} Мбит (ip {ip})")
            continue
        onu = onus.get(norm_mac(mac))
        if not onu:
            skipped["нет ONU"] += 1
            continue
        if onu in uplink:                         # станция/коммутатор за терминалом — не трогаем
            skipped["магистраль"] += 1
            continue
        if onu not in places:                     # база не разобрала место — командой голову не тронуть
            skipped["нет места"] += 1
            continue
        was = chosen.get(onu)
        if was and was[0] != pid:
            if was[1] and active:                 # две действующие услуги с разными классами
                skipped["конфликт"] += 1
                chosen.pop(onu, None)
                continue
            if not active:                        # новая — заблокированная, оставляем действующую
                continue
        chosen[onu] = (pid, active)
        if verbose:
            port, num = places[onu]
            print(f"   порт {port}/ONU {num:<4} профиль {pid:>3} ({cls} Мбит)  MAC {mac}  IP {ip}"
                  + ("" if active else "  [заблокирован]"))
    plan = {onu: pid for onu, (pid, _) in chosen.items()}
    if not quiet:
        log("план: ONU %d | пропущено: %s" % (len(plan), ", ".join(f"{k} {v}" for k, v in skipped.items() if v)))
    return plan


# ------------------------------------------------------------------ голова
class Head:
    """Минимальная telnet-сессия с головой: вход, режимы, команды."""

    PROMPT = re.compile(r"[>#]\s*$")

    def __init__(self, device_id: int):
        conn = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        self.row = conn.execute("select * from devices where id=?", (device_id,)).fetchone()
        conn.close()
        self.pw = access.password_of(self.row) or ""
        self.cli = access._Telnet(self.row["ip"], 23)
        # 12-я и 11-я серия — это EPON: vtysh-подобная оболочка, другие команды и другая отправка
        self.family = (self.row["pon_profile"] or "")
        self.epon = self.family in ("cdata_fd1xxx", "cdata_fd1108s")

    # Метка постраничного вывода: у 16-й серии «---- More ----», у EPON — «--More ( Press 'Q' to quit )--»
    PAGE_RE = re.compile(r"-{2,}\s*more\s*-{2,}|--more--|press\s+'?q'?\s*to\s*quit|press any key", re.I)

    def _until_prompt(self, timeout: float = 20.0, nudge_after: float = 3.0,
                      mid_line_after: float = 20.0) -> str:
        """Читать до приглашения, перелистывая страницы.

        Две тонкости головы: длинный вывод идёт десятки секунд (поэтому таймаут считается
        по простою, а не на весь ответ), а постраничный вывод может «замолчать», не напечатав
        метку — тогда его двигает пробел.

        Пробел шлём на ЦЕЛОЙ строке: если пнуть посередине, голова обрывает строку на этом месте
        (в дампе остаётся «ont add … ont-srvprofile-id » и сразу метка просмотра), и сверка видит
        ложное расхождение. Если строка не закончена, но голова молчит уже очень долго, двигаем всё
        равно — иначе ожидание растягивается на минуты.
        """
        buf, last, nudges = "", time.time(), 0
        while True:
            chunk = self.cli.read(0.2)
            if chunk:
                buf += chunk
                last = time.time()
                tail = buf.rstrip()[-80:]
                if self.PAGE_RE.search(tail):
                    self.cli.send(" ")
                    continue
                if self.PROMPT.search(tail):
                    return buf
                continue
            idle = time.time() - last
            if idle > nudge_after and (buf.endswith(("\n", "\r")) or idle > mid_line_after):
                self.cli.send(" ")                        # вероятно, страница ждёт нажатия
                nudges += 1
                last = time.time()
                if nudges > 60:
                    raise TimeoutError(f"голова молчит: {buf[-120:]!r}")

    def send_line(self, line: str, style: int = 0) -> None:
        """Отправить строку. Для EPON — с эскалацией способа: голова иногда теряет пробелы.

        style 0 — кусками по 4 символа, 1 — посимвольно медленно, 2 — целиком.
        Перед отправкой буфер дренируется: остатки предыдущего вывода мешают разбору эха.
        """
        if not self.epon:
            self.cli.send(line)
            return
        for _ in range(4):
            if not self.cli.read(0.1):
                break
        if style == 0:
            for i in range(0, len(line), 4):
                self.cli.sock.sendall(line[i:i + 4].encode())
                time.sleep(0.02)
            self.cli.sock.sendall(b"\r\n")
        elif style == 1:
            for ch in line:
                self.cli.sock.sendall(ch.encode())
                time.sleep(0.05)
            self.cli.sock.sendall(b"\r")
        else:
            self.cli.send(line)

    def cmd(self, line: str, tries: int = 3) -> str:
        """Выполнить команду. Если эхо вернулось искажённым — повторить другим способом отправки."""
        out = ""
        for attempt in range(max(1, tries)):
            self.send_line(line, style=min(attempt, 2))
            out = self._until_prompt()
            if not self.epon or line.strip() in out.replace("\r", ""):
                return out
        return out

    CONFIG_PROMPT = re.compile(r"\(config\)#\s*$")

    def to_config(self, tries: int = 4) -> str:
        """Гарантировать режим настройки.

        Выход из подконтекста на этой прошивке — `exit` (команды `end` в контекстах нет), из `OLT>`
        нужен `enable`, затем `config`. Проверяем именно `(config)#`, а не подконтекст.
        """
        out = ""
        for _ in range(max(1, tries)):
            self.cmd("exit")
            self.cmd("enable")
            out = self.cmd("config")
            if self.CONFIG_PROMPT.search(out.replace("\r", "").rstrip()):
                return out
        return out

    def ctx(self, line: str, expect: str, tries: int = 3) -> str:
        """Войти в контекст (профиль/порт) и убедиться по приглашению, что мы именно там."""
        out = ""
        for _ in range(max(1, tries)):
            self.to_config()
            out = self.cmd(line)
            if expect in out:
                return out
        raise RuntimeError(f"не удалось войти в контекст {line!r}: {out[-160:]!r}")

    def login(self) -> None:
        text = self.cli.read(1.5)
        if re.search(r"(user\s*name|username|login)", text, re.I):
            self.cli.send(self.row["access_login"] or "admin")
            text += self.cli.read(1.2)
        if re.search(r"(password|пароль)\s*[:>]\s*$", text, re.I):
            self.cli.send(self.pw)
            self.cli.read(1.8)
        self.cmd("enable")
        self.cmd("config")                     # и у EPON: enable даёт OLT#, настройка — после config
        if not self.epon:                      # на 16-й серии лимиты ставим внутри контекста портов
            self.cmd("interface gpon 0/0")

    def save(self, tries: int = 3) -> bool:
        """Записать рабочий конфиг в постоянный: иначе привязки пропадут при перезагрузке головы.

        Голова печатает проценты и заканчивает «100%». Ответ проверяем обязательно: без этого
        «конфиг сохранён» — только наше слово. Проверка не формальность: снятый по TFTP файл
        показывает на диске именно СОХРАНЁННЫЙ конфиг, поэтому по нему и видно, прошла ли запись.
        """
        if self.epon:                          # у EPON save берётся из режима конфигурации
            for _ in range(max(1, tries)):
                self.to_config()               # и не из подконтекста: там save не проходит
                out = self.cmd("save")
                if "100%" in out:
                    return True
                log("  сохранение не подтвердилось (100% не увидели) — повтор")
            log("  ВНИМАНИЕ: конфиг головы не сохранился — после перезагрузки правки пропадут")
            return False
        self.cmd("end")
        self.cmd("config")
        out = self.cmd("save")
        self.cmd("interface gpon 0/0")
        if re.search(r"(?i)\b(error|invalid|failed|unable|denied)\b", out or ""):
            log("  ВНИМАНИЕ: голова не подтвердила сохранение конфига")
            return False
        return True

    def close(self) -> None:
        try:
            self.cmd("end")
            self.cmd("end")
        except Exception:
            pass
        self.cli.close()


TFTP_IP = "91.233.47.133"                  # наш приёмник конфигов (уже работает, решение владельца)
CONFIGS = config.data_file("configs_backup")  # куда приёмник складывает снятые конфиги, по датам


def config_file_stamp(name: str) -> tuple[str, float]:
    """Свежий снятый конфиг по имени: (путь, время правки). Приёмник хранит их по датам."""
    import glob
    import os
    best, best_m = "", 0.0
    for path in glob.glob(f"{CONFIGS}/*/{name}*"):
        m = os.path.getmtime(path)
        if m > best_m:
            best, best_m = path, m
    return best, best_m


def config_from_tftp(head: "Head", dev: int, wait: float = 60.0) -> str | None:
    """Снять конфиг головы по TFTP — голова сама отдаёт файл нашему приёмнику.

    Файл идёт открытым текстом и содержит и привязки ONU, и содержимое профилей сервиса вместе
    с ограничением (`port eth 1 ds-policing N`). Это и точнее чтения с экрана (там голова обрывает
    строки на границе страницы), и попутно даёт датированный архив конфига головы. Ждём именно
    свежий файл: тот же конфиг в тот же день приёмник переписывает, поэтому смотрим время правки.
    """
    name = "cdata_" + str(head.row["ip"]).replace(".", "_")
    _, before = config_file_stamp(name)
    _tftp = setting("shaper.tftp_host", TFTP_IP)
    if head.epon:                              # 12-я серия
        head.cmd(f"backup configuration format txt tftp {_tftp} {name}")
    else:                                      # 16-я: другая команда и обязательно из общего режима
        head.cmd("exit")                       # из (config-gpon-0/0) в (config), там backup и живёт
        head.cmd(f"backup saved-config format txt tftp {_tftp} {name}")
    deadline = time.time() + wait
    while time.time() < deadline:
        path, stamp = config_file_stamp(name)
        if path and stamp > before:
            time.sleep(0.5)                    # дать приёмнику дописать файл
            try:
                with open(path, errors="replace") as f:
                    return f.read()
            except OSError:
                return None
        time.sleep(1.0)
    log(f"  голова {dev}: конфиг по TFTP не пришёл за {wait:.0f} с — читаю с экрана")
    return None


def profile_limits(text: str) -> dict[int, int]:
    """{профиль сервиса: с каким профилем полосы он связан} из снятого конфига.

    Идём по файлу: строкой `ont-srvprofile epon profile-id N` начинается профиль, а следующая
    строка `port eth 1 ds-policing M` внутри него и есть ограничение (его отсутствие = без лимита).
    """
    limits: dict[int, int] = {}
    current: int | None = None
    for line in text.splitlines():
        s = line.strip()
        m = re.match(r"ont-srvprofile epon profile-id (\d+)", s)
        if m:
            current = int(m.group(1))
            continue
        m = re.match(r"port eth 1 ds-policing (\d+)", s)
        if m and current is not None:
            limits[current] = int(m.group(1))
    return limits


CBS_MS = 50          # буфер полосы: 50 мс на скорости класса (вендор советует 100–200 мс)
CBS_MAX = 8_000_000  # голова принимает до 8 МБ, 16 МБ молча отбрасывает (проверено)

# Привязанный профиль полосы на C-Data не изменить и не удалить (`has been bound`),
# поэтому буфер живёт в отдельном профиле под своим id из свободного диапазона 201..220.
# Соответствие «скорость → id профиля» фиксированное, чтобы прогоны были идемпотентны.
SHAPE = [1, 5, 10, 15, 20, 25, 30, 40, 50, 60, 75, 80, 100, 150, 200, 300, 400, 500, 800, 1000]
TRAFFIC_ID = {mb: 201 + i for i, mb in enumerate(SHAPE)}


def epon_profile_has_limit(head: "Head", cls: int, tid: int | None = None) -> bool:
    """Стоит ли в профиле сервиса ограничение вниз? Читаем с головы, а не верим своей команде.

    В таблице CAR профиля строка `ETH 1` — это ссылка на профиль полосы: `Unconcern` значит
    «ограничения нет», число — id профиля полосы. Голова принимает первую настройку свежесозданного
    профиля, а последующие может молча съесть, поэтому проверять обязательно.
    """
    out = de_term(head.cmd(f"show ont-srvprofile epon profile-id {cls}").replace("\r", ""))
    lines = out.split("\n")
    for i, line in enumerate(lines):
        if "CAR-ID" in line:
            for j in range(i + 1, min(i + 5, len(lines))):
                parts = lines[j].split()
                if len(parts) >= 4 and parts[0] == "ETH" and parts[1] == "1":
                    return parts[3] == str(tid if tid is not None else cls)   # Down-traffic = id профиля полосы
    return False


def traffic_profiles(head) -> dict[int, tuple]:
    """Что сейчас лежит в таблице профилей полосы: id → (cir, pir, cbs, pbs, bind)."""
    out = head.cmd("show traffic-profile all").replace("\r", "")
    profs = {}
    for line in out.splitlines():
        p = line.split()
        if len(p) >= 6 and p[0].isdigit():
            try:
                profs[int(p[0])] = (int(p[2]), int(p[3]), int(p[4]), int(p[5]),
                                     int(p[6]) if len(p) > 6 else 0)
            except ValueError:
                continue
    return profs


def epon_ensure_profiles(head: "Head", classes: list[int]) -> None:
    """Создать/донастроить на EPON профили под классы скорости: полосу и профиль сервиса.

    Профиль сервиса обязательно получает `ont-port eth adaptive`: профиль без заданных портов
    оставит абонента без порта, привязывать такой нельзя. Порядок идемпотентен — повторный
    прогон перезаписывает те же значения.

    Грабля головы: внутри свежесозданного профиля она принимает команду только при первом заходе,
    дальше молча съедает (в профиле остаётся `Unconcern`), а на экран отвечает как обычно. Поэтому
    после настройки профиль перечитывается и при отсутствии ограничения заход повторяется — иначе
    получается «привязка есть, лимита нет».

    Вторая грабля: привязанный профиль полосы нельзя ни изменить (`modify` отвечает
    `has been bound`), ни удалить, ни пересоздать под тем же id. Поэтому буфер задаётся отдельным
    профилем под своим id (201..220), а сервис-профиль класса переводится на него строкой
    `port eth 1 ds-policing <id>` — ONU перепривязывать не нужно, привязка пересчитывается сама.
    """
    head.to_config()
    table = traffic_profiles(head)
    for cls in classes:
        # cls — это id сервис-профиля; для 300+ Мбит он код (251..255), а не сама скорость
        mb = mbit_of_pid(cls)
        tid = TRAFFIC_ID.get(mb, cls)
        kbps = mb * 1024
        burst = min(mb * 128 * CBS_MS, CBS_MAX)      # полоса × 50 мс в байтах
        cur = table.get(tid)
        if not cur or cur[:4] != (kbps, kbps, burst, burst):
            if tid in table:
                head.cmd(f"traffic-profile modify profile-id {tid} cir {kbps} pir {kbps} "
                         f"cbs {burst} pbs {burst}")
            else:
                head.cmd(f"traffic-profile profile-id {tid} profile-name speed_{mb}m_car "
                         f"cir {kbps} pir {kbps} cbs {burst} pbs {burst}")
        for attempt in range(1, 4):
            head.cmd(f"ont-srvprofile epon profile-id {cls} profile-name speed_{mb}m")
            head.cmd("ont-port eth adaptive pots 0 catv 0")
            head.cmd(f"port eth 1 ds-policing {tid}")
            head.cmd("commit")
            head.cmd("exit")                     # читать профиль точечно можно из режима настройки
            if epon_profile_has_limit(head, cls, tid):
                break
            log(f"  профиль класса {cls} Мбит: ограничение не легло, повтор {attempt}")
        else:
            raise RuntimeError(f"профиль класса {cls} Мбит: ограничение не удалось поставить")
        log(f"  класс {mb} Мбит: профиль {tid} ({kbps} кбит/с, буфер {burst} Б), "
            f"лимит проверен чтением")
    # старые профили того же класса, оставшиеся без привязки, убираем — чтобы не путали
    after = traffic_profiles(head)
    for cls in classes:
        mb = mbit_of_pid(cls)
        tid = TRAFFIC_ID.get(mb, cls)
        if cls != tid and after.get(cls, (0, 0, 0, 0, 1))[4] == 0 and cls in after:
            head.cmd(f"no traffic-profile profile-id {cls}")
            log(f"  старый профиль {cls} (без привязки) удалён")


def is_epon11(device_id: int) -> bool:
    """Голова 11-й серии (FD1108S): свой шелл `epon#`, лимит ставится командой на каждой ONU."""
    conn = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    try:
        row = conn.execute("select pon_profile from devices where id=?", (device_id,)).fetchone()
    finally:
        conn.close()
    return bool(row and row[0] == "cdata_fd1108s")


def is_bdcom(device_id: int) -> bool:
    """Голова BDCOM P3310 (EPON): лимит — `epon sla downstream pir` на интерфейсе ONU."""
    conn = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    try:
        row = conn.execute("select pon_profile from devices where id=?", (device_id,)).fetchone()
    finally:
        conn.close()
    return bool(row and row[0] == "bdcom_epon")


def is_zte(device_id: int) -> bool:
    """Голова ZTE C320 (GPON): лимит — line-профиль, привязанный к ONU."""
    conn = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    try:
        row = conn.execute("select pon_profile from devices where id=?", (device_id,)).fetchone()
    finally:
        conn.close()
    return bool(row and row[0] == "zte_c320")


def apply_plan(plan: dict[int, int]) -> dict[int, int]:
    """Поставить лимиты из плана. Возвращает то, что реально записалось (это и есть состояние)."""
    if not plan:
        log("применять нечего")
        return {}
    if is_epon11(OLT_ID):
        import cdata_epon11                            # второй движок, подключается по требованию
        cdata_epon11.TFTP_IP = setting("shaper.tftp_host", cdata_epon11.TFTP_IP)
        written = cdata_epon11.apply(OLT_ID, plan)
        if written:
            state_save(OLT_ID, written)                # состояние — как у 12/16-й серии
        return written
    if is_bdcom(OLT_ID):
        import bdcom_epon                              # BDCOM P3310: свой механизм SLA
        written = bdcom_epon.apply(OLT_ID, plan)
        if written:
            state_save(OLT_ID, written)
        return written
    if is_zte(OLT_ID):
        import zte_c320                                # ZTE C320: line-профиль на класс скорости
        written = zte_c320.apply(OLT_ID, plan)
        if written:                                    # классы → id профилей, как в плане
            written = {o: profile_id(c) for o, c in written.items()}
            state_save(OLT_ID, written)
        return written
    head = Head(OLT_ID)
    done = 0
    failed = 0
    written: dict[int, int] = {}
    places = onu_places()
    try:
        head.login()
        if head.epon:
            log(f"сессия открыта (EPON), готовлю профили под классы {sorted(set(plan.values()))}")
            epon_ensure_profiles(head, sorted(set(plan.values())))
            head.ctx("interface epon 0/0", "interface-epon-0/0")
            for onu, pid in sorted(plan.items()):
                spot = places.get(onu)
                if not spot:
                    failed += 1
                    log(f"  нет места для ONU {onu} — база не разобрала порт, пропускаю")
                    continue
                port, num = spot
                out = head.cmd(f"ont modify {port} {num} ont-srvprofile-id {pid}")
                if re.search(r"error|unknown command|does not exist", out, re.I) \
                        and "repeatedly" not in out.lower():
                    failed += 1
                    log(f"  ОШИБКА на порт {port}/ONU {num}: {' '.join(out.split())[-100:]}")
                    continue
                done += 1
                written[onu] = pid
                if done % 25 == 0:
                    log(f"  привязано {done} из {len(plan)}")
        else:
            log("сессия открыта, ставим лимиты (вниз)")
            for onu, pid in sorted(plan.items()):
                spot = places.get(onu)
                if not spot:
                    failed += 1
                    log(f"  нет места для ONU {onu} — база не разобрала порт, пропускаю")
                    continue
                port, num = spot
                out = head.cmd(f"ont port car {port} {num} eth {ETH} outbound {pid}")
                if re.search(r"error|unknown command|% ", out, re.I):
                    failed += 1
                    log(f"  ОШИБКА на порт {port}/ONU {num}: {' '.join(out.split())[-100:]}")
                    continue
                done += 1
                written[onu] = pid
                if done % 25 == 0:
                    log(f"  поставлено {done} из {len(plan)}")
    finally:
        if done:
            head.save()
            log(f"применено {done} ONU на голове {OLT_ID} (ошибок {failed}), конфиг сохранён")
            if head.epon:
                # подтверждение по голове: в состояние пишем только то, что видно в её конфиге
                try:
                    actual = state_from_head(OLT_ID)
                except Exception as exc:          # noqa: BLE001
                    log(f"  подтверждение с головы не снялось ({exc}) — оставляю как применилось")
                    actual = None
                if actual is not None:
                    # источник истины для EPON — прочитанный конфиг головы, а не ответ на команду
                    # (на повторную привязку голова отвечает «Make configuration repeatedly» — это не сбой)
                    confirmed = {onu: pid for onu, pid in plan.items() if actual.get(onu) == pid}
                    if len(confirmed) != len(written):
                        log(f"  по голове подтвердилось {len(confirmed)} из {len(written)} — "
                            f"в состояние идёт подтверждённое, остальное допишет следующий проход")
                    written = confirmed
            state_save(OLT_ID, written)
            audit = head.cmd("show traffic-profile all")
            for line in audit.replace("\r", "").split("\n"):
                if re.search(r"speed_\d+m", line):
                    print("   ", " ".join(line.split()))
        head.close()
    return written


def enabled_heads() -> list[int]:
    """Головы, у которых в панели включена галочка «ограничивать скорость абонентов»."""
    conn = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    try:
        return [int(r[0]) for r in conn.execute("select id from devices where shaper=1 order by id")]
    finally:
        conn.close()


def _bound_from_config(text: str) -> dict[tuple[int, int], int]:
    """{(PON-порт, ONU): профиль} из конфига головы — обе серии (EPON и 16-я)."""
    bound: dict[tuple[int, int], int] = {}
    for line in text.replace("\r", "").split("\n"):
        m = re.match(r"\s*ont port car (\d+) (\d+) eth \d+ outbound (\d+)", line)
        if not m:
            m = re.search(r"^\s*ont add (\d+) (\d+) .*?ont-srvprofile-id (\d+)\s*$", line)
        if m:
            bound[(int(m.group(1)), int(m.group(2)))] = int(m.group(3))
    return bound


def clear_limits(device_id: int, onus) -> set[int]:
    """Снять лимит: EPON 12xx — профиль 1 (заводской, без policing), 16xx — без `ont port car`.
    Возвращает только подтверждённое чтением головы."""
    dev = device_id or OLT_ID
    onus = [int(o) for o in onus]
    if not onus:
        return set()
    if is_epon11(dev) or is_bdcom(dev) or is_zte(dev):
        log(f"  голова {dev}: снимать лимит на этом семействе движок пока не умеет — "
            f"снимите вручную (ONU: {', '.join(map(str, onus))})")
        return set()
    places = onu_places(dev)
    spots = [(o, places[o]) for o in onus if o in places]
    if not spots:
        return set()
    head = Head(dev)
    sent: set[int] = set()
    already: set[int] = set()
    text = ""
    try:
        head.login()
        if head.epon:
            head.to_config()
            head.ctx("interface epon 0/0", "interface-epon-0/0")
        for onu, (port, num) in spots:
            if head.epon:
                out = head.cmd(f"ont modify {port} {num} ont-srvprofile-id {NO_LIMIT_EPON}")
            else:
                out = head.cmd(f"no ont port car {port} {num} eth {ETH} outbound")
            if out and "repeatedly" in out.lower():
                already.add(onu)           # голова отвечает так, когда уже стоит то же самое
                continue
            if re.search(r"error|unknown command|does not exist", out, re.I):
                log(f"  снять лимит {port}/{num}: {' '.join(out.split())[-100:]}")
                continue
            sent.add(onu)
        if sent:
            head.save()
            text = (config_from_tftp(head, dev) or "").replace("\r", "")
            if "ont " not in text:             # файл не пришёл — читаем с экрана
                if head.epon:
                    text = de_term(head.cmd("show current-config").replace("\r", ""))
                else:
                    text = de_term(head.cmd("show saved-config").replace("\r", ""))
    finally:
        head.close()
    if not sent:
        if already:
            log(f"голова {dev}: лимит уже снят у {len(already)} терминалов")
        return already
    bound = _bound_from_config(text)
    cleared = {o for o in sent
               if bound.get(places[o]) is None
               or (head.epon and bound.get(places[o]) == NO_LIMIT_EPON)}
    cleared |= already
    log(f"голова {dev}: снят лимит с {len(cleared)} из {len(sent) + len(already)} терминалов, "
        f"конфиг сохранён")
    return cleared


def check_head(dev: int) -> int:
    """Дешёвая проверка одной головы: сравнить свежий план с тем, что уже стоит, дописать отличия.

    Голову не трогаем, пока расхождений нет: обычный прогон — это чтение состояния и уже
    полученный список услуг биллинга. Так смена тарифа доезжает за минуты, а не через сутки.
    """
    if setting("shaper.enabled", "1") != "1":
        return 0                              # общий выключатель шейпера
    if setting("billing.enabled", "1") != "1":
        return 0                              # без биллинга плана нет
    if not shaper_enabled(dev):
        return 0                              # голова выключена галочкой — тихо ничего не делаем
    plan = build_plan(quiet=True)
    state = state_all(dev)
    if not state_initialized(dev):            # первый раз: снять, что уже стоит, чтобы не переписывать всё
        state = state_from_head(dev)
        state_save(dev, state)
        log(f"состояние снято с головы {dev}: {len(state)} ONU")
    todo = {onu: pid for onu, pid in plan.items() if state.get(onu) != pid}
    extra = sorted(onu for onu in state if onu not in plan)
    # Магистраль с лимитом: снять и убрать из состояния. Где движок не умеет (11xx, BDCOM,
    # ZTE) — одна строка в час, без сессии головы.
    marked = [onu for onu in extra if onu in uplink_onus(dev)]
    if marked:
        if is_epon11(dev) or is_bdcom(dev) or is_zte(dev):
            log_repeat(f"ups-{dev}-{len(marked)}",
                       f"голова {dev}: у {len(marked)} терминалов-магистралей лимит остался "
                       f"с прошлых проходов — на этом семействе снять его движок не умеет")
        else:
            cleared = clear_limits(dev, marked)
            state_forget(dev, cleared)
            extra = [onu for onu in extra if onu not in cleared]
    if not todo:
        return 0                              # ничего не изменилось — в журнал не пишем
    if is_epon11(dev) or is_bdcom(dev):
        # Эти движки сами пишут и результат, и причину пропуска (офлайн, отсечка), поэтому
        # вторую строку «меняется N ONU» не печатаем: в журнале на каждую голову остаётся
        # одна понятная строка вместо двух, а информации не теряется.
        applied = apply_plan(todo)
        return 0 if len(applied) == len(todo) else 1
    log(f"проверка головы {dev}: меняется {len(todo)} ONU из {len(plan)}"
        + (f", лишних в состоянии {len(extra)} (на голове не трогаю)" if extra else ""))
    applied = apply_plan(todo)
    return 0 if len(applied) == len(todo) else 1


def check_all() -> int:
    """Проверка всех голов с галочкой — режим для крона.

    Список услуг биллинга берётся один раз на все головы (кэш в services()).
    """
    global OLT_ID
    heads = enabled_heads()
    if not heads:
        log("проверка: голов с включённым шейпером нет")
        return 0
    rc = 0
    for dev in heads:
        OLT_ID = dev
        try:
            rc |= check_head(dev)
        except Exception as exc:              # noqa: BLE001 — одна голова не должна ронять остальные
            log(f"проверка головы {dev}: сбой — {exc}")
            rc |= 1
    return rc


def main() -> int:
    global OLT_ID
    if "-h" in sys.argv or "--help" in sys.argv:
        print(__doc__)
        return 0
    if "--olt" in sys.argv:
        try:
            OLT_ID = int(sys.argv[sys.argv.index("--olt") + 1])
        except (IndexError, ValueError):
            print("нужен номер устройства: --olt 132")
            return 2
    dry = "--dry-run" in sys.argv
    if "--check" in sys.argv:                 # частая дешёвая проверка (для крона)
        return check_head(OLT_ID) if "--olt" in sys.argv else check_all()
    if setting("shaper.enabled", "1") != "1":
        log("шейпер выключен в настройках (shaper.enabled=0)")
        return 0
    if setting("billing.enabled", "1") != "1":
        log("биллинг выключен в настройках (billing.enabled=0) — плана нет")
        return 0
    log(f"--- запуск ({'план' if dry else 'применение'}) для головы {OLT_ID} ---")
    if not dry and not shaper_enabled(OLT_ID):
        log(f"шейпер у головы {OLT_ID} выключен (флаг в карточке оборудования) — ничего не меняю")
        return 1
    plan = build_plan(verbose=dry)
    if dry:
        counts: dict[int, int] = {}
        for pid in plan.values():
            counts[pid] = counts.get(pid, 0) + 1
        print("\n   итог по профилям:", ", ".join(f"{p}: {c}" for p, c in sorted(counts.items())))
        print("   (ничего не меняли — режим --dry-run)")
        return 0
    apply_plan(plan)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
