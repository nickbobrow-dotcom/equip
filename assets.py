#!/usr/bin/env python3
"""Справочник наших устройств: камеры, видеорегистраторы, коммутаторы и прочее.

Зачем отдельно от таблицы `devices`: там оборудование сети, которое мы опрашиваем по SNMP.
Здесь — то, что мы просто держим на учёте: IP, MAC, тип, модель, название, адрес установки.
Записи заводит человек (или импорт из списка), SNMP тут не нужен.

Связка с остальной базой: если MAC устройства видно в таблице MAC, справочник показывает, за каким
портом оно подключено — можно сразу открыть порт и посмотреть адреса. Адреса установки берём из
справочника адресов биллинга (`addr_address`) — те же населённые пункты, улицы и дома, что у
устройств сети, поэтому и фильтр по адресу работает одинаково.
"""
from __future__ import annotations

import re
import sqlite3
import urllib.parse
import time

import equip_core as core  # noqa: E402  (статус «видно ли устройство сейчас»)

# Типы, которые предлагаем по умолчанию. В форме это выпадающий список, а свой тип вписывается
# тоже можно — в поле «свой тип».
KINDS = ["камера", "видеорегистратор", "коммутатор", "точка доступа", "домофон",
         "терминал", "сервер", "прочее"]

MAC_RE = re.compile(r"^([0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}$")
IP_RE = re.compile(r"^\d{1,3}(\.\d{1,3}){3}$")
PER_PAGE = [50, 100, 200, 500]


def now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def ensure_assets(conn: sqlite3.Connection) -> None:
    """Таблица справочника. Создаётся при первом обращении, отдельных миграций не надо."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS assets (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            ip         TEXT,
            mac        TEXT,
            kind       TEXT NOT NULL DEFAULT 'камера',
            model      TEXT,
            name       TEXT,
            comment    TEXT,
            source     TEXT,
            created_at TEXT,
            updated_at TEXT
        )""")
    have = {r[1] for r in conn.execute("PRAGMA table_info(assets)")}
    for col in ("nasp", "street", "house", "place", "addr_source", "sensor", "name_key", "mac_key"):
        if col not in have:
            conn.execute(f"ALTER TABLE assets ADD COLUMN {col} TEXT")
    for col in ("ping_ok",):
        if col not in have:
            conn.execute(f"ALTER TABLE assets ADD COLUMN {col} INTEGER")
    for col in ("ping_at",):
        if col not in have:
            conn.execute(f"ALTER TABLE assets ADD COLUMN {col} TEXT")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_assets_ip  ON assets(ip)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_assets_mac ON assets(UPPER(mac))")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_assets_addr ON assets(nasp, street, house)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_assets_mac_key ON assets(mac_key)")
    conn.commit()


# --------------------------------------------------------------------- нормализация

def norm_mac(value: str | None) -> str:
    """MAC к виду AA:BB:CC:DD:EE:FF. Пустое/мусор — пустая строка."""
    text = re.sub(r"[^0-9A-Fa-f]", "", str(value or ""))
    if len(text) != 12:
        return ""
    return ":".join(text[i:i + 2] for i in range(0, 12, 2)).upper()


def norm_ip(value: str | None) -> str:
    """IP без пробелов; проверяем формат и что числа не больше 255."""
    text = str(value or "").strip()
    if not IP_RE.match(text):
        return ""
    if not all(0 <= int(p) <= 255 for p in text.split(".")):
        return ""
    return text


def kind_guess(name: str | None, fallback: str = "камера") -> str:
    """Тип по названию: в списках он виден в имени («..._Reg», «..._switch», «...nvr...»)."""
    low = str(name or "").lower()
    if any(w in low for w in ("_reg", "reg_", ".nvr", "nvr.", "videoreg", "видеорег", "_nvr")):
        return "видеорегистратор"
    if "switch" in low or "kommut" in low or "коммутатор" in low:
        return "коммутатор"
    return fallback


def ip_sort_key(ip: str | None) -> tuple:
    """Сортировка по IP как по числам, а не как по тексту (10.100.100.9 < 10.100.100.17)."""
    parts = str(ip or "").split(".")
    if len(parts) == 4 and all(p.isdigit() for p in parts):
        return (0, [int(p) for p in parts])
    return (1, str(ip or ""))


def kind_sort(kind: str | None) -> int:
    k = kind or "прочее"
    return KINDS.index(k) if k in KINDS else len(KINDS)


# --------------------------------------------------------------------- справочник адресов

def addr_nasps(conn) -> list:
    rows = conn.execute("SELECT DISTINCT nasp FROM addr_address WHERE COALESCE(nasp,'')<>''"
                        " ORDER BY nasp")
    return [r["nasp"] for r in rows]


def addr_streets(conn, nasp: str | None = None) -> list:
    q = "SELECT DISTINCT street FROM addr_address WHERE COALESCE(street,'')<>''"
    params: list = []
    if nasp:
        q += " AND nasp=?"
        params.append(nasp)
    return [r["street"] for r in conn.execute(q + " ORDER BY street", params)]


def addr_houses(conn, nasp: str | None = None, street: str | None = None) -> list:
    q = "SELECT DISTINCT house FROM addr_address WHERE COALESCE(house,'')<>''"
    params: list = []
    if nasp:
        q += " AND nasp=?"
        params.append(nasp)
    if street:
        q += " AND street=?"
        params.append(street)
    rows = [r["house"] for r in conn.execute(q, params)]
    # дома бывают «5», «5А», «12/2» — сортируем по числу, а не по строке
    return sorted(rows, key=lambda h: (int(re.sub(r"\D", "", h) or 0), h))


def _addr_match(value: str | None, want: str) -> bool:
    """Сравнение адреса по вхождению без учёта регистра: «Лопухинка» найдёт «д. Лопухинка»."""
    have = (value or "").strip().lower()
    need = (want or "").strip().lower()
    if not need:
        return True
    return need in have or have in need


def _back(**params) -> str:
    """Ссылка на список с текущими фильтрами (пустые значения не пишем)."""
    pairs = [(k, v) for k, v in params.items() if v not in ("", None, 0)]
    return "assets" + ("?" + "&".join(f"{k}={quote(v)}" for k, v in pairs) if pairs else "")


# --------------------------------------------------------------------- страница списка

def _stamp(ts) -> str:
    """«30.09 14:32» из метки времени базы (или как есть, если формат неожиданный)."""
    if not ts:
        return ""
    try:
        return time.strftime("%d.%m %H:%M", time.strptime(str(ts)[:19], "%Y-%m-%d %H:%M:%S"))
    except ValueError:
        return str(ts)[:16]


def asset_state(asset, last_seen) -> tuple:
    """(текст, css-класс, подсказка) — состояние устройства справочника.

    Состояние — это ТОЛЬКО ответ на ping: доступно — зелёное, нет ответа — красное.
    Таблица MAC на состояние не влияет (владелец: «mac онлайн не показывает, что устройство
    в сети»), она нужна для другого — найти место подключения. Поэтому наблюдение по MAC
    остаётся лишь в подсказке, цвет от него не зависит.
    """
    mac = (asset["mac"] or "").strip()
    if not core.has_sensor(asset, core.SENSOR_PING):
        return ("проверка выключена", "small",
                "проверка пингом выключена в карточке устройства — состояние не собирается")
    if not asset["ping_at"]:
        return ("ещё не проверялось", "small", "проверка пингом идёт раз в 5 минут")
    when = _stamp(asset["ping_at"])
    mac_note = (f"; в таблице MAC последний раз {_stamp(last_seen)}" if last_seen else
                "; в таблице MAC не видно")
    # В ячейке должно стоять то, что оператор прочитает: «ping» не отвечает на вопрос
    # «работает ли камера» — это название проверки, а не её результат.
    if asset["ping_ok"]:
        return "отвечает", "chip ok", f"на ping отвечает, проверка {when}{mac_note}"
    return "нет ответа", "chip bad", f"на ping {when} ответа нет{mac_note}"

def _addr_real(v: str | None) -> str:
    """Служебные заглушки биллинга («Без улицы», «Без дома») в форме не адрес."""
    text = (v or "").strip()
    low = text.lower()
    return "" if low.startswith("без ") or low == "номер дома" else text


def form_select(name: str, label: str, values, current: str, el_id: str = "") -> str:
    """Выпадающий список для формы: варианты из справочника, текущее — выбранным.

    Значение, которого нет в справочнике, не теряем: оно могло быть вписано раньше
    руками, и при сохранении формы должно остаться как есть.
    """
    current = _addr_real(current)
    vals = [v for v in (values or []) if _addr_real(v)]
    if current and current not in vals:
        vals = [current] + vals
    opts = ['<option value=""></option>']
    for val in vals:
        opts.append(f'<option value="{escape(val)}"'
                    f'{" selected" if val == current else ""}>{escape(val)}</option>')
    id_attr = f' id="{escape(el_id)}"' if el_id else ""
    return f'<label>{escape(label)}<select name="{name}"{id_attr}>' + "".join(opts) + '</select></label>'


def addr_cascade_js(mount: str = "") -> str:
    """Улицы и дома в форме устройства — по выбранному н.п. и улице.

    Форма живёт и отдельной страницей, и в модальном окне (`?frag=1`), поэтому script
    ставим в конец формы: окно пересоздаёт его при вставке (см. page()).
    """
    return f"""<script>
(function() {{
  var n = document.getElementById('f_nasp'), s = document.getElementById('f_street'),
      h = document.getElementById('f_house');
  if (!n || !s || !h) return;
  function e(v) {{
    return String(v).replace(/[&<>"]/g, function(c) {{
      return {{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}}[c];
    }});
  }}
  function fill(el, list) {{
    if (!el) return;
    var keep = el.value || '';
    list = list || [];
    var opts = ['<option value=""></option>'];
    if (keep && list.indexOf(keep) < 0) {{
      opts.push('<option value="' + e(keep) + '" selected>' + e(keep) + '</option>');
    }}
    list.forEach(function(v) {{
      opts.push('<option value="' + e(v) + '"' + (v === keep ? ' selected' : '') + '>' + e(v) + '</option>');
    }});
    el.innerHTML = opts.join('');
    el.value = keep;
    if (el.value !== keep) el.value = '';
  }}
  function load() {{
    if (!n.value) {{ fill(s, []); fill(h, []); return; }}
    fetch('{mount}/addr/options?nasp=' + encodeURIComponent(n.value || '') +
          '&street=' + encodeURIComponent(s.value || ''))
      .then(function(r) {{ return r.json(); }})
      .then(function(j) {{ fill(s, j.streets); fill(h, j.houses); }})
      .catch(function() {{}});
  }}
  n.addEventListener('change', function() {{ s.value = ''; h.value = ''; load(); }});
  s.addEventListener('change', function() {{ h.value = ''; load(); }});
  load();
}})();
</script>"""


def assets_html(conn: sqlite3.Connection, q: str = "", kind: str = "", nasp: str = "",
                street: str = "", house: str = "", page: int = 1, per: int = 50,
                ok: str = "", mount: str = "", state: str = "", sort: str = "",
                dr: str = "") -> str:
    ensure_assets(conn)
    out: list[str] = ['<div class="phead"><div>'
                      '<h2>Устройства сети</h2>'
                      '<div class="small">Камеры, регистраторы и прочее</div></div>'
                      '<div class="row"><a class="btn2 editasset" href="asset/edit">'
                      '+ устройство</a></div></div>']
    if ok:
        out.append(f'<div class="card ok">{escape(ok)}</div>')

    rows = conn.execute("SELECT * FROM assets").fetchall()
    rows = sorted(rows, key=lambda r: (kind_sort(r["kind"]), ip_sort_key(r["ip"]), r["name"] or ""))

    counts: dict[str, int] = {}
    for r in rows:
        counts[r["kind"] or "прочее"] = counts.get(r["kind"] or "прочее", 0) + 1
    kinds = KINDS + sorted(k for k in counts if k not in KINDS)
    dup_ip = {r["ip"] for r in rows if r["ip"] and sum(1 for x in rows if x["ip"] == r["ip"]) > 1}
    dup_mac = {r["mac"] for r in rows if r["mac"] and sum(1 for x in rows if x["mac"] == r["mac"]) > 1}

    needle = (q or "").strip().lower()

    def match(r) -> bool:
        if kind and (r["kind"] or "прочее") != kind:
            return False
        if nasp and not _addr_match(r["nasp"], nasp):
            return False
        if street and not _addr_match(r["street"], street):
            return False
        if house and (r["house"] or "").strip().lower() != house.strip().lower():
            return False
        if needle:
            hay = " ".join(str(r[k] or "") for k in
                           ("ip", "mac", "model", "name", "comment", "nasp", "street", "house",
                            "place")).lower()
            if needle not in hay:
                return False
        return True

    # Состояние считаем для всех строк: из него же строим метки-фильтры и сортировку,
    # иначе число в метке «не отвечают» не совпало бы со списком под ней.
    seen_all = core.mac_last_seen(conn, [r["mac"] for r in rows if r["mac"]])
    st_of: dict[int, tuple] = {}
    for r in rows:
        mac = (r["mac"] or "").upper()
        st_of[id(r)] = asset_state(r, seen_all.get(mac) if mac else None)

    def state_code(r) -> str:
        cls = st_of[id(r)][1]
        if cls.endswith("ok"):
            return "ok"
        if cls.endswith("bad"):
            return "bad"
        return "off" if "выключена" in st_of[id(r)][0] else "none"

    # Сортировка по столбцу: оператор ищет глазами по IP, названию или состоянию,
    # а не по внутреннему порядку (тип → IP), который был жёстко зашит.
    sorts = {
        "ip": lambda r: ip_sort_key(r["ip"]),
        "mac": lambda r: (r["mac"] or "").upper(),
        "kind": lambda r: (kind_sort(r["kind"]), ip_sort_key(r["ip"])),
        "model": lambda r: (r["model"] or "").lower(),
        "name": lambda r: (r["name"] or "").lower(),
        "addr": lambda r: (r["nasp"] or "", r["street"] or "", r["house"] or ""),
        "state": lambda r: (state_code(r), ip_sort_key(r["ip"])),
    }
    if sort in sorts:
        shown_sorted = sorted(rows, key=sorts[sort], reverse=(dr == "desc"))
    else:
        sort, shown_sorted = "", rows

    if state and state in ("ok", "bad", "off", "none"):
        shown_sorted = [r for r in shown_sorted if state_code(r) == state]

    shown = [r for r in shown_sorted if match(r)]
    # Порядок как в списке оборудования: сначала те, кто не отвечает, потом остальные.
    # Группировку показывает только порядок по умолчанию — если выбрана сортировка по
    # столбцу, оператор сам решает, что смотреть первым.
    grouped = not sort
    if grouped:
        shown = ([x for x in shown if state_code(x) == "bad"]
                 + [x for x in shown if state_code(x) != "bad"])
    n_bad = sum(1 for x in shown if state_code(x) == "bad")
    per = per if per in PER_PAGE else PER_PAGE[0]
    pages = max(1, (len(shown) + per - 1) // per)
    page = min(max(1, int(page or 1)), pages)
    window = shown[(page - 1) * per: page * per]

    # Сводка сверху — как в списке оборудования: те же числа, но крупно и ссылками,
    # а не двумя рядами мелких меток под фильтрами. Клик по числу = отбор.
    st_counts = {c: 0 for c in ("ok", "bad", "off", "none")}
    for r in rows:
        st_counts[state_code(r)] += 1

    def stat_item(lab, val, cls, href, active: bool = False) -> str:
        # Рамка только у счётчика, которым список уже сужен. «Устройства» — весь список.
        on = " on" if active else ""
        inner = f'<span class="lab">{escape(lab)}</span><span class="val">{val}</span>'
        return f'<a class="item {cls}{on}" href="{href}">{inner}</a>'

    def kind_label(k: str) -> str:
        k = k or "прочее"
        return k[:1].upper() + k[1:]

    out.append('<div class="infostrip">')
    # «Отвечают» не показываем: это почти весь справочник, как раньше «отвечают по SNMP»
    # в списке оборудования. Полезное — сколько молчит и из чего состоит список.
    out.append(stat_item("Устройства", len(rows), "",
                         _back(q=q, nasp=nasp, street=street, house=house)))
    if st_counts["bad"]:
        out.append(stat_item("Не отвечают", st_counts["bad"], "alarm",
                             _back(q=q, state="bad", kind=kind, nasp=nasp,
                                   street=street, house=house),
                             active=(state == "bad")))
    if st_counts["off"]:
        out.append(stat_item("Проверка выключена", st_counts["off"], "",
                             _back(q=q, state="off", kind=kind, nasp=nasp,
                                   street=street, house=house),
                             active=(state == "off")))
    for k in kinds:
        if not counts.get(k, 0) and kind != k:
            continue
        out.append(stat_item(kind_label(k), counts.get(k, 0), "",
                             _back(q=q, kind="" if kind == k else k, nasp=nasp,
                                   street=street, house=house, state=state),
                             active=(kind == k)))
    out.append('</div>')

    # Фильтры. Адрес — поля с подсказками из справочника биллинга: можно набирать текст руками,
    # а можно выбрать из списка. Улица и дом подтягиваются после населённого пункта.
    # Фильтры — выпадающими списками, как в списке оборудования. Значения берём из самих
    # данных справочника (а не из адресного справочника биллинга): любой вариант в списке
    # гарантированно даёт непустой результат, и оператор не гадает, почему стало пусто.
    by_nasp: dict[str, int] = {}
    by_street: dict[str, int] = {}
    by_house: dict[str, int] = {}
    for r in rows:
        np_, st_, hs_ = (r["nasp"] or ""), (r["street"] or ""), (r["house"] or "")
        if np_:
            by_nasp[np_] = by_nasp.get(np_, 0) + 1
        if st_ and (not nasp or _addr_match(r["nasp"], nasp)):
            by_street[st_] = by_street.get(st_, 0) + 1
        if hs_ and (not nasp or _addr_match(r["nasp"], nasp)) and (not street or _addr_match(st_, street)):
            by_house[hs_] = by_house.get(hs_, 0) + 1

    def select(name: str, label: str, values: list, current: str,
               all_label: str = "все", cascade: bool = False) -> str:
        """Выпадающий список отбора. `values` — строки или пары (значение, подпись)."""
        opts = ['<option value=""' + ("" if current else " selected") + ">" + escape(all_label)
                + "</option>"]
        for it in values:
            val, text = it if isinstance(it, tuple) else (it, it)
            opts.append('<option value="' + escape(val) + '"'
                        + (" selected" if val == current else "") + ">" + escape(text) + "</option>")
        onch = ' onchange="this.form.submit()"' if cascade else ""
        return ('<label>' + escape(label) + '<br><select name="' + name + '"' + onch + ">"
                + "".join(opts) + "</select></label>")

    def with_count(items: dict) -> list:
        return [(v, f"{v} · {n}") for v, n in sorted(items.items())]

    # Тот же ряд, что у сетевого оборудования: поиск короткий, н.п. рядом,
    # списки меняют отбор сразу. «Сбросить» — только когда отбор уже что-то сузил.
    nasp_opts = ['<option value="">все населённые пункты</option>']
    for name, cnt in sorted(by_nasp.items(), key=lambda kv: (-kv[1], kv[0].lower())):
        nasp_opts.append(
            f'<option value="{escape(name)}"'
            f'{" selected" if name == nasp else ""} style="font-weight:700">'
            f'{escape(name)} · {cnt}</option>')
    nasp_ch = (' onchange="var f=this.form;if(f.street)f.street.value=\'\';'
               'if(f.house)f.house.value=\'\';f.submit();"')
    out.append('<form class="filters devices" method="get" action="assets">')
    out.append(f'<label class="q">Поиск<br><input type="search" name="q" value="{escape(q)}" '
               f'placeholder="IP, MAC, название" autocomplete="off"></label>')
    out.append(f'<label class="fnasp">Населённый пункт<br>'
               f'<select name="nasp"{nasp_ch}>{"".join(nasp_opts)}</select></label>')
    out.append(select("kind", "Тип",
                      [(k, f"{kind_label(k)} · {counts[k]}") for k in kinds if counts.get(k)],
                      kind, cascade=True))
    out.append(select("state", "Состояние",
                      [("bad", "не отвечают"), ("ok", "отвечают"),
                       ("off", "проверка выключена"), ("none", "ещё не проверялись")],
                      state, "любое", cascade=True))
    if sort:
        out.append(f'<input type="hidden" name="sort" value="{escape(sort)}">')
    if dr:
        out.append(f'<input type="hidden" name="dr" value="{escape(dr)}">')
    _reset = '<a class="link" href="assets">Сбросить</a>' if (q or kind or state or nasp or street or house) else ""
    out.append('<div class="fbtns"><button class="btn">Найти</button>' + _reset + '</div>')
    if nasp:
        out.append('<div class="faddr">')
        out.append(select("street", "Улица", with_count(by_street), street,
                          "все улицы", cascade=True))
        out.append(select("house", "Дом", with_count(by_house), house, "все дома", cascade=True))
        out.append('</div>')
    out.append('</form>')

    if not shown:
        out.append('<div class="card">Ничего не нашлось. '
                   '<a class="editasset" href="asset/edit">Добавить устройство</a>.</div>')
        # Обратная подсказка: возможно, это оборудование сети (коммутатор, OLT) — ведём туда,
        # чтобы один и тот же адрес не искали в двух списках.
        if q:
            needle = f"%{q.strip()}%"
            for d in conn.execute(
                    """SELECT ip, model, name, sysname FROM devices
                        WHERE ip LIKE ? OR COALESCE(model,'') LIKE ? OR COALESCE(name,'') LIKE ?
                           OR COALESCE(sysname,'') LIKE ? ORDER BY ip LIMIT 3""",
                    (needle, needle, needle, needle)).fetchall():
                title = d["model"] or d["sysname"] or d["name"] or d["ip"]
                out.append(f'<div class="card small">В оборудовании сети: '
                           f'<a href="devices?q={urllib.parse.quote(d["ip"] or "")}">{escape(title)}</a>'
                           f' ({escape(d["ip"] or "")})</div>')
        return "\n".join(out)

    # Постранично: фильтры сохраняем, чтобы переход по страницам их не сбрасывал.
    def link_to(**extra) -> str:
        """Ссылка на список с теми же фильтрами плюс переданное (страница, размер страницы)."""
        args = dict(q=q, kind=kind, nasp=nasp, street=street, house=house,
                    state=state, sort=sort, dr=dr,
                    page=extra.get("page", page if page > 1 else ""),
                    per=extra.get("per", per if per != PER_PAGE[0] else ""))
        return _back(**args)

    def pg(target: int, label: str) -> str:
        return f'<a class="btn2" href="{link_to(page=target if target > 1 else "", per=per if per != PER_PAGE[0] else "")}">{label}</a>'

    places = _places_by_mac(conn, [r["mac"] for r in window if r["mac"]])
    seen = core.mac_last_seen(conn, [r["mac"] for r in window if r["mac"]])
    # Заголовки столбцов — ссылки: повторный клик по тому же столбцу меняет порядок.
    def th(key: str, label: str, tip: str = "") -> str:
        # Те же стрелки, что в списке оборудования: ↑↓, не треугольники ▲▼.
        cur = bool(sort) and sort == key
        nxt = "desc" if (cur and dr != "desc") else "asc"
        url = _back(q=q, kind=kind, nasp=nasp, street=street, house=house, state=state,
                    sort=key, dr=nxt if nxt != "asc" else "")
        mark = (" ↓" if dr == "desc" else " ↑") if cur else ""
        t = f' title="{escape(tip)}"' if tip else ""
        return (f'<th class="th-sort">'
                f'<a href="{url}"{t}>{escape(label)}{mark}</a></th>')

    out.append('<table><tr>'
               + th("ip", "IP", "сортировать по IP")
               + th("mac", "MAC", "сортировать по MAC")
               # Столбца «Модель» нет: у 334 записей из 341 это прочерк (модель ведут
               # только на карточке), а место нужно адресу и состоянию.
               + th("name", "Название", "сортировать по названию")
               + th("addr", "Адрес установки", "сортировать по адресу установки")
               + th("state", "Состояние", "отвечает ли устройство на ping: зелёное — да, "
                    "красное — нет. Место подключения ищется отдельно — по таблице MAC")
               + '<th title="порт коммутатора или терминал, за которым видно адрес">Где подключено</th></tr>')
    group_seen = None
    for r in window:
        # Разделитель групп: сверху те, кто не отвечает (порядок задан выше). Подписи
        # ставим только когда в выдаче есть обе группы и порядок не переопределён
        # сортировкой — иначе состояния перемешаны и подпись повторялась бы в каждой строке.
        if (grouped and n_bad and n_bad != len(shown)
                and state_code(r) == "bad" and group_seen != "bad"):
            group_seen = "bad"
            out.append(f'<tr class="rowlab"><td colspan="6">Не отвечают — {n_bad}</td></tr>')
        if (grouped and n_bad and n_bad != len(shown)
                and state_code(r) == "ok" and group_seen != "ok"):
            group_seen = "ok"
            out.append(f'<tr class="rowlab"><td colspan="6">Отвечают — {len(shown) - n_bad}</td></tr>')
        mac = r["mac"] or ""
        seen_at = seen.get(mac.upper()) if mac else None
        # Состояние берём из общего расчёта по строкам — того же, что даёт метки-фильтры.
        state_text, state_cls, state_tip = st_of[id(r)]
        state_html = (f'<span class="{state_cls}" title="{escape(state_tip)}">{escape(state_text)}</span>'
                      if state_text else "")
        flags = []
        if r["ip"] in dup_ip:
            flags.append('<span class="warn" title="такой же IP есть ещё у одной записи">дубль IP</span>')
        if mac in dup_mac:
            flags.append('<span class="warn" title="такой же MAC есть ещё у одной записи">дубль MAC</span>')
        addr = ", ".join(x for x in (r["nasp"] or "", r["street"] or "", r["house"] or "") if x)
        _name = (r["name"] or "").strip()
        if _name.lower() in ("none", "null", "n/a"):
            _name = ""
        if r["place"]:
            addr = (addr + f' · {r["place"]}') if addr else r["place"]
        # Степень уверенности импорта — в подсказке адреса, не в строке.
        hint = ""
        place = places.get(mac.upper()) if mac else None
        if place:
            action = ('<a class="portlink" href="{href}" title="{tip}">'
                      '{text}</a>'.format(href=place["href"], tip=escape(place["title"]),
                                          text=escape(place["text"])))
        else:
            action = ('<span class="small" title="MAC устройства не найден в таблице MAC: место '
                      'подключения неизвестно">не найдено</span>')
        out.append(
            f'<tr><td class="mono">{escape(r["ip"] or "—")}</td>'
            f'<td class="mono">{escape(mac or "—")}'
            + (f' {" ".join(flags)}' if flags else "") + '</td>'
            f'<td class="assets-name">{escape(_name or "—")}'
            + (f'<div class="small">{escape(r["comment"])}</div>' if r["comment"] else "")
            + f' <a class="editasset" href="asset/edit?id={r["id"]}" '
            f'title="изменить запись справочника">✎</a>'
            f'<form method="post" action="asset/delete" style="display:inline" '
            f'onsubmit="return confirm(\'Удалить устройство {escape(r["ip"] or "")} '
            f'{escape(r["name"] or "")} из справочника?\')">'
            f'<input type="hidden" name="id" value="{r["id"]}">'
            f'<input type="hidden" name="back" value="{escape(link_to())}">'
            f'<button class="link" title="удалить устройство из справочника">✕</button>'
            f'</form></td>'
            f'<td class="small addr">{escape(addr) or "—"}{hint}</td>'
            f'<td class="small">{state_html}</td>'
            f'<td class="small place">{action}</td></tr>')
    out.append('</table>')

    out.append('<div class="row" style="margin:4px 0 14px">')
    if page > 1:
        out.append(pg(1, "⟵ в начало") + pg(page - 1, "назад"))
    out.append(f'<span class="small">страница <b>{page}</b> из {pages} · '
               f'показано {len(window)} из {len(shown)}</span>')
    if page < pages:
        out.append(pg(page + 1, "вперёд") + pg(pages, "в конец ⟶"))
    out.append('<span class="sp"></span>')
    for n in PER_PAGE:
        cls = "btn2 on" if n == per else "btn2"
        url = link_to(page="", per=n if n != PER_PAGE[0] else "")
        out.append(f'<a class="{cls}" title="сколько устройств на странице" href="{url}">{n}</a>')
    out.append('</div>')
    return "\n".join(out)


def _places_by_mac(conn: sqlite3.Connection, macs: list[str]) -> dict:
    """Где видно MAC: одно лучшее место на адрес.

    Порт доступа важнее терминала, терминал важнее аплинка. Ссылка ведёт на порт
    коммутатора или на карточку терминала, если камера сидит за ONU.
    Возвращает {MAC: {href, text, title}}.
    """
    wanted = sorted({m.upper() for m in macs if m})
    if not wanted:
        return {}
    raw = []
    chunk = 400
    for i in range(0, len(wanted), chunk):
        part = wanted[i:i + chunk]
        marks = ",".join("?" * len(part))
        raw.extend(conn.execute(
            f"""SELECT m.mac, m.if_index,
                       d.id AS device_id, d.name AS dname, d.model AS dmodel, d.ip AS dip,
                       pr.code AS pcode,
                       p.if_name, p.usage,
                       o.onu_index AS onu_index, o.onu_no AS onu_no,
                       o.pon_port AS pon_port, o.serial AS serial
                  FROM mac_seen m JOIN devices d ON d.id = m.device_id
                  LEFT JOIN profiles pr ON pr.id = d.profile_id
                  LEFT JOIN ports p ON p.device_id = m.device_id AND p.if_index = m.if_index
                  LEFT JOIN onus o ON o.device_id = m.device_id AND o.onu_index = m.if_index
                 WHERE UPPER(m.mac) IN ({marks})""", part).fetchall())
    # ZTE пишет адрес за терминалом на индекс с единицей в младшем байте, а карточка
    # терминала лежит на ключе без неё. Добираем такие ONU одним запросом.
    onu_by: dict[tuple, sqlite3.Row] = {}
    zte_keys = []
    for row in raw:
        if row["onu_index"] is not None or (row["pcode"] or "") != "zte_c320":
            continue
        decoded = core.zte_onu_from_mac_index(int(row["if_index"]))
        if decoded:
            zte_keys.append((row["device_id"], core.zte_onu_key(*decoded)))
    if zte_keys:
        uniq = sorted(set(zte_keys))
        marks = ",".join(["(?,?)"] * len(uniq))
        flat = [v for pair in uniq for v in pair]
        for rec in conn.execute(
                f"""SELECT device_id, onu_index, onu_no, pon_port, serial FROM onus
                     WHERE (device_id, onu_index) IN ({marks})""", flat):
            onu_by[(rec["device_id"], rec["onu_index"])] = rec
    found: dict[str, tuple] = {}
    for row in raw:
        onu = row if row["onu_index"] is not None else None
        if onu is None and (row["pcode"] or "") == "zte_c320":
            decoded = core.zte_onu_from_mac_index(int(row["if_index"]))
            if decoded:
                onu = onu_by.get((row["device_id"], core.zte_onu_key(*decoded)))
        usage = (row["usage"] or "").lower()
        if usage == "access":
            rank = 0
        elif onu is not None:
            rank = 1
        else:
            rank = {"pon": 2, "terminal": 2, "many": 3, "uplink": 4}.get(usage, 5)
        model = core.device_label(row["dmodel"], None, None,
                                  fallback=row["dname"] or row["dip"] or "устройство")
        if onu is not None:
            extra = f'ONU {onu["onu_no"]}' if onu["onu_no"] else (onu["pon_port"] or "")
            text = model + (f" · {extra}" if extra else "")
            href = f'port?device={row["device_id"]}&onu={onu["onu_index"]}'
            tip = " · ".join(x for x in ((onu["pon_port"] or "").strip(),
                                         (onu["serial"] or "").strip()) if x) or "открыть терминал"
        else:
            port = (row["if_name"] or "").strip()
            text = model + (f" · {port}" if port else "")
            href = f'port?device={row["device_id"]}&if={row["if_index"]}'
            tip = "открыть порт"
        mac = row["mac"].upper()
        old = found.get(mac)
        if old is None or rank < old[0]:
            found[mac] = (rank, {"href": href, "text": text, "title": tip})
    return {k: v[1] for k, v in found.items()}


# --------------------------------------------------------------------- форма

def asset_form_html(conn: sqlite3.Connection, asset_id: int = 0, error: str = "",
                    frag: bool = False, mount: str = "") -> str:
    """Форма устройства. `frag=True` — только форма, без заголовка страницы (для модального окна)."""
    ensure_assets(conn)
    row = conn.execute("SELECT * FROM assets WHERE id=?", (asset_id,)).fetchone() if asset_id else None
    out: list[str] = []
    if not frag:
        title = "Изменить устройство" if row else "Новое устройство"
        out.append(f'<div class="phead"><div><div class="big">{title}</div>'
                   '<div class="small">Адрес установки — из справочника биллинга</div></div>'
                   '<div class="row"><a class="btn2" href="assets">← к списку</a></div></div>')
    if error:
        out.append(f'<div class="card bad">{escape(error)}</div>')
    v = {k: (row[k] if row else "") for k in
         ("ip", "mac", "kind", "model", "name", "comment", "nasp", "street", "house", "place")}
    if row is None:
        v["kind"] = "камера"

    out.append('<form method="post" action="asset/save" class="frm">')
    if row:
        out.append(f'<input type="hidden" name="id" value="{row["id"]}">')
    if frag:
        out.append('<input type="hidden" name="back" value="assets">')

    out.append('<div class="frow"><div class="fk">IP-адрес <span class="req">*</span></div>'
               f'<div class="fv"><input name="ip" value="{escape(v["ip"] or "")}" '
               f'placeholder="10.100.100.1" autocomplete="off" autofocus></div></div>')

    out.append('<div class="frow"><div class="fk">MAC-адрес</div>'
               f'<div class="fv"><input name="mac" value="{escape(v["mac"] or "")}" '
               f'placeholder="00:12:16:6D:E9:2D" title="можно оставить пустым" '
               f'autocomplete="off"></div></div>')

    # Тип — обычным выпадающим списком. Кнопки-метки подсвечивали выбор только при отрисовке
    # страницы, и после нажатия было не видно, что выбрано (владелец: «не работает выбор типа»).
    # Свой тип, вписанный раньше, показываем первой строкой списка, чтобы не потерять его.
    cur_kind = (v["kind"] or "").strip()
    kinds = list(KINDS)
    if cur_kind and cur_kind not in kinds:
        kinds.insert(0, cur_kind)
    sel = "".join(f'<option value="{escape(k)}"{" selected" if k == (cur_kind or "камера") else ""}>'
                  f'{escape(k)}</option>' for k in kinds)
    out.append('<div class="frow"><div class="fk">Тип устройства</div><div class="fv">'
               f'<select name="kind" style="max-width:240px">{sel}</select>'
               '<div style="margin-top:8px">'
               f'<input name="kind_custom" value="{escape("" if cur_kind in KINDS else cur_kind)}" '
               'autocomplete="off" placeholder="свой тип, если нет в списке" '
               'title="если заполнить — возьмётся он, а не список" '
               'style="max-width:340px"></div>'
               '</div></div>')


    out.append('<div class="frow"><div class="fk">Модель</div>'
               f'<div class="fv"><input name="model" value="{escape(v["model"] or "")}" '
               f'placeholder="например DS-2CD2043G0-I" autocomplete="off" style="max-width:340px">'
               '</div></div>')

    out.append('<div class="frow"><div class="fk">Название</div>'
               f'<div class="fv"><input name="name" value="{escape(v["name"] or "")}" '
               f'placeholder="как называем у себя, например Lop_DK1" autocomplete="off" '
               f'style="max-width:340px"></div></div>')

    # Доступность: у справочника нет SNMP, и состояние здесь — это ответ на ping (проверяет воркер
    # раз в 5 минут). Таблица MAC на состояние не влияет: по ней ищется только место подключения.
    ping_on = row is None or bool(row["sensor"] and "ping" in (row["sensor"] or ""))
    ping_hint = ""
    if row is not None and row["ping_at"]:
        ping_hint = ('<div class="fhint">последняя проверка '
                     f'{escape(_stamp(row["ping_at"]))} — '
                     f'{"отвечает" if row["ping_ok"] else "нет ответа"}</div>')
    out.append('<div class="frow"><div class="fk">Доступность</div><div class="fv">'
               f'<label><input type="checkbox" name="sensor_ping" value="1"'
               f'{" checked" if ping_on else ""}> проверять пингом</label>'
               + ping_hint + '</div></div>')

    out.append('<div class="frow"><div class="fk">Адрес установки</div><div class="fv">'
               '<div class="addr3">'
               + form_select("nasp", "Населённый пункт", addr_nasps(conn), v["nasp"] or "",
                             el_id="f_nasp")
               + form_select("street", "Улица",
                             addr_streets(conn, v["nasp"] or None), v["street"] or "",
                             el_id="f_street")
               + form_select("house", "Дом",
                             addr_houses(conn, v["nasp"] or None, v["street"] or None),
                             v["house"] or "", el_id="f_house")
               + '</div></div>' + addr_cascade_js(mount) + '</div>')

    out.append('<div class="frow"><div class="fk">Место установки</div>'
               f'<div class="fv"><input name="place" value="{escape(v["place"] or "")}" '
               f'placeholder="подвал, чердак, шкаф, столб" autocomplete="off" style="max-width:340px">'
               '</div></div>')

    out.append('<div class="frow"><div class="fk">Примечание</div>'
               f'<div class="fv"><input name="comment" value="{escape(v["comment"] or "")}" '
               f'autocomplete="off" style="max-width:520px"></div></div>')

    out.append('<div class="frow"><div class="fk"></div><div class="fv"><div class="row">'
               '<button class="btn">Сохранить</button>'
               + ('<button type="button" class="btn2" onclick="closeAppModal()">Отмена</button>'
                  if frag else '<a class="btn2" href="assets">Отмена</a>')
               + '</div></div></div>')
    out.append('</form>')
    if row and not frag:
        out.append(f'<div class="small" style="margin-top:10px">Заведено: '
                   f'{escape(row["created_at"] or "—")}'
                   + (f' · изменено: {escape(row["updated_at"])}' if row["updated_at"] else "")
                   + '</div>')
    return "\n".join(out)


def save_asset(conn: sqlite3.Connection, form: dict) -> tuple[bool, str, int]:
    """Добавление или правка записи. Возвращает (получилось, текст ошибки, id)."""
    ensure_assets(conn)

    def one(key, default=""):
        v = form.get(key)
        return (v[0] if isinstance(v, list) else v) if v is not None else default

    aid = int(one("id", "0") or 0)
    ip = norm_ip(one("ip"))
    mac = norm_mac(one("mac"))
    # «свой тип» перебивает кнопки, если в него что-то вписали
    kind = (one("kind_custom").strip() or one("kind").strip() or "прочее")
    if not ip:
        return False, "IP адрес выглядит неправильно (пример: 10.100.100.1)", aid
    raw_mac = one("mac").strip()
    if raw_mac and not mac:
        return False, "MAC адрес выглядит неправильно (пример: 00:12:16:6D:E9:2D)", aid
    twin = conn.execute("SELECT id, ip, name FROM assets WHERE ip=? AND id<>?", (ip, aid)).fetchone()
    if twin:
        return False, (f'Такой IP уже есть в справочнике: {twin["name"] or "без названия"} '
                       f'(запись №{twin["id"]}). Сначала поправьте её или удалите.'), aid
    if mac:
        twin = conn.execute("SELECT id, ip, name FROM assets WHERE UPPER(mac)=? AND id<>?",
                            (mac, aid)).fetchone()
        if twin:
            return False, (f'Такой MAC уже есть в справочнике: {twin["ip"] or ""} '
                           f'{twin["name"] or ""} (запись №{twin["id"]}).'), aid
    fields = dict(ip=ip, mac=mac, kind=kind, model=one("model").strip(),
                  name=one("name").strip(), comment=one("comment").strip(),
                  nasp=one("nasp").strip(), street=one("street").strip(),
                  house=one("house").strip(), place=one("place").strip(),
                  # Галочка «проверять пингом»: снятая — состояние считается только по таблице
                  # MAC, как было раньше.
                  sensor=core.SENSOR_PING if one("sensor_ping") else core.SENSOR_SNMP)
    if aid:
        conn.execute("""UPDATE assets SET ip=:ip, mac=:mac, kind=:kind, model=:model, name=:name,
                                             comment=:comment, nasp=:nasp, street=:street,
                                             house=:house, place=:place, sensor=:sensor,
                                             addr_source='manual',
                                             updated_at=:ts
                         WHERE id=:id""", {**fields, "ts": now(), "id": aid})
    else:
        cur = conn.execute("""INSERT INTO assets (ip, mac, kind, model, name, comment, nasp, street,
                                                  house, place, sensor, addr_source, source,
                                                  created_at, updated_at)
                              VALUES (:ip, :mac, :kind, :model, :name, :comment, :nasp, :street,
                                      :house, :place, :sensor, 'manual', 'вручную', :ts, :ts)""",
                           {**fields, "ts": now()})
        aid = cur.lastrowid
    conn.commit()
    return True, "", aid


def delete_asset(conn: sqlite3.Connection, asset_id: int) -> str:
    """Удаление. Возвращает текст для сообщения на странице (что именно удалили)."""
    ensure_assets(conn)
    row = conn.execute("SELECT ip, name, kind FROM assets WHERE id=?", (asset_id,)).fetchone()
    conn.execute("DELETE FROM assets WHERE id=?", (asset_id,))
    conn.commit()
    if not row:
        return "Запись уже удалена."
    return f'Удалено: {row["ip"] or ""} {row["name"] or ""} ({row["kind"] or ""})'.strip()


# --------------------------------------------------------------------- импорт списка

def import_rows(conn: sqlite3.Connection, rows: list[dict], source: str,
                default_kind: str = "камера", dry_run: bool = False) -> dict:
    """Заливка списка устройств. Уже известный MAC/IP не дублируем — про них пишем в отчёт.

    `rows` — словари с ключами ip, mac, name, model, kind, comment, nasp, street, house, place.
    """
    ensure_assets(conn)
    report = {"added": [], "skipped": [], "conflicts": [], "bad": []}
    for r in rows:
        ip = norm_ip(r.get("ip"))
        mac = norm_mac(r.get("mac"))
        name = (r.get("name") or "").strip()
        if not ip:
            report["bad"].append({**r, "why": "нет разбираемого IP"})
            continue
        by_mac = (conn.execute("SELECT id, ip, name FROM assets WHERE UPPER(mac)=?",
                               (mac,)).fetchone() if mac else None)
        by_ip = conn.execute("SELECT id, ip, name, mac FROM assets WHERE ip=?", (ip,)).fetchone()
        if by_mac or by_ip:
            where = "MAC" if by_mac else "IP"
            seen = by_mac or by_ip
            report["skipped"].append({**r, "why": f"{where} уже в справочнике",
                                      "what": f'{seen["ip"] or ""} {seen["name"] or ""}'.strip()})
            continue
        kind = (r.get("kind") or "").strip() or default_kind
        if not dry_run:
            conn.execute("""INSERT INTO assets (ip, mac, kind, model, name, comment, nasp, street,
                                                house, place, addr_source, source,
                                                created_at, updated_at)
                            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                         (ip, mac, kind, (r.get("model") or "").strip(), name,
                          (r.get("comment") or "").strip(), (r.get("nasp") or "").strip(),
                          (r.get("street") or "").strip(), (r.get("house") or "").strip(),
                          (r.get("place") or "").strip(), (r.get("addr_source") or ""),
                          source, now(), now()))
        report["added"].append({**r, "ip": ip, "mac": mac, "kind": kind, "name": name})
    if not dry_run:
        conn.commit()
    return report


def escape(value) -> str:
    """Экранирование для HTML (импортировать из app не хочется — модуль самодостаточный)."""
    text = "" if value is None else str(value)
    return (text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
                .replace('"', "&quot;"))


def quote(value) -> str:
    from urllib.parse import quote as _q
    return _q(str(value or ""))


def find_by_mac(conn, mac: str):
    """Запись справочника по MAC: нужно, чтобы в карточке по MAC показать устройство."""
    key = (mac or "").strip().upper()
    if not key:
        return None
    ensure_assets(conn)
    for row in conn.execute("SELECT * FROM assets WHERE UPPER(COALESCE(mac,''))=?", (key,)):
        return row
    return None
