#!/usr/bin/env python3
"""Веб-сервис «Справочник оборудования + диагностика абонента».

Запуск: /var/www/equip/.venv/bin/python /var/www/equip/web/app.py
Слушает 127.0.0.1:9200, наружу отдаётся nginx (equip.vn-tel.ru) с логином.
Никаких внешних зависимостей: только стандартная библиотека + sqlite3.

Страницы:
  /                              — поиск и сводка
  /search?q=...                  — поиск по MAC / IP / ЛС / ФИО / адресу
  /client?params_id=...          — карточка абонента (диагностика)
  /online_user.php?accoun_id=..&accound_param_id=..   — совместимо с текущей JS-обвязкой
  /session.php?accound_id=..&accound_param_id=..      — страница «сессия» (совместимая)
  /devices, /device?id=...       — справочник устройств
  /monitor                       — мониторинг: устройства, порты, события
  /api/v1/lookup?...             — JSON для нового биллинга и скриптов
  /api/v1/device/<id>, /api/v1/monitor
  /healthz
"""
from __future__ import annotations

import html
import hmac
import base64
import datetime
import hashlib
import json
import os
import re
import secrets
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import config  # noqa: E402  (bootstrap-настройки и секреты из .env)
config.load_env()
import equip_core as core  # noqa: E402  (справочники профилей, расшифровка значений OID)
import settings_schema as st  # noqa: E402  (реестр настроек и хранение)
import modules.registry as modreg  # noqa: E402  (реестр дополнительных модулей)

# Сборщики, которые запускает кнопка «опросить сейчас». Опрос идёт прямо в запросе кнопки —
# очередь задач и отдельный воркер больше не нужны (решение владельца: «ничего, что с ожиданием»).
COLLECT = config.project_file("collect.py")
OLT = config.project_file("olt.py")
POLL_TIMEOUT = 300                 # потолок на один сборщик, секунды
import access  # noqa: E402  (доступ к устройству: логин/пароль/протокол и проверка входа)
import assets as reg  # noqa: E402  (справочник наших устройств: камеры, регистраторы)
import searchq  # noqa: E402  (разбор поискового запроса: телефон, MAC, адрес словами)
import client_card  # noqa: E402  (кого открывает карточка абонента: услуга, справочник, MAC)

DB_PATH = config.db_path()
HOST = os.environ.get("EQUIP_HOST", "127.0.0.1")
PORT = int(os.environ.get("EQUIP_PORT", "9200"))
PREFIX = os.environ.get("EQUIP_PREFIX", "").rstrip("/")  # когда отдаём под /equip/


def mount_of(path: str, hdr: str | None = None) -> str:
    """Под каким префиксом пришёл запрос: '' или '/equip' — нужен для редиректов и <base href>.

    Источник правды — сам прокси: webhook.vn-tel.ru отдаёт панель как `/equip/` и передаёт
    заголовок `X-Forwarded-Prefix: /equip`, а equip.vash-net.ru отдаёт её в корень и заголовка
    не даёт. Путь проверяем вторым — это прямой доступ вида `http://127.0.0.1:9200/equip/…`
    (дымовой обход, отладка). Если не сказало ни то, ни другое — панель считается корневой.

    Так сделано потому, что откат на переменную окружения EQUIP_PREFIX ломает корневой адрес:
    страницы на equip.vash-net.ru получали `<base href="/equip/">` и редиректы с лишним префиксом,
    хотя отдаются они в корень.
    """
    hdr = (hdr or "").strip().rstrip("/")
    if hdr:
        return hdr
    for pre in ("/equip", PREFIX):
        if pre and (path == pre or path.startswith(pre + "/")):
            return pre
    return ""


def strip_prefix(path: str) -> str:
    """Снимает префикс /equip, под которым сервис отдаётся на webhook.vn-tel.ru.

    Проверяем и /equip, и EQUIP_PREFIX: приложение запускается и из крона @reboot
    (без переменной), и сторожем (с переменной), поэтому ориентироваться только
    на переменную нельзя — иначе половина страниц под /equip/ отдаёт 404.
    """
    for pre in ("/equip", PREFIX):
        if pre and (path == pre or path.startswith(pre + "/")):
            return path[len(pre):] or "/"
    return path

CSS = """
:root {
  --bg:#f5f5f5; --panel:#ffffff; --panel2:#fafafa; --line:#ddd; --line2:#ccc;
  --text:#1e1e1e; --muted:#777; --muted2:#999;
  --accent:#006dcf; --accent-h:#04559e; --accent-bg:#eaf2fb;
  --green:#8ecf03; --green-bg:#bae88d; --orange:#ff7744;
  --ok:#4a8f00; --bad:#c93c2c; --warn:#b9791f; --radius:3px;
  --shadow:0 1px 2px rgba(0,0,0,.06);
}
* { box-sizing:border-box; }
body {
  margin:0; background:var(--bg); color:var(--text);
  font:13.5px/1.5 "Helvetica Neue", Helvetica, Arial, "DejaVu Sans", sans-serif;
}
a { color:var(--accent); text-decoration:none; cursor:pointer; }
a:hover { color:var(--accent-h); text-decoration:underline; }
/* Шапка как .navbar в биллинге: белая, с тонкой тенью снизу */
header {
  position:sticky; top:0; z-index:30; display:flex; align-items:center; gap:10px; flex-wrap:wrap;
  min-height:44px; padding:8px 16px; background:#fff; border-bottom:1px solid var(--line);
  box-shadow:0 2px 2px 0 #eee;
}
header .brand { font-weight:600; color:#1e1e1e; margin-right:8px; white-space:nowrap; }
header .brand span { color:var(--muted2); font-weight:400; }
/* Название сервиса — ссылка на главную: отдельного пункта «Поиск абонентов» в меню нет,
   он дублировал глобальный поиск в шапке и сбивал с толку. */
header a.brand { text-decoration:none; }
header a.brand:hover { text-decoration:none; color:var(--accent-h); }
header nav { display:flex; gap:2px; flex-wrap:wrap; }
header nav a { padding:7px 12px; color:#333; font-size:13.5px; border-radius:var(--radius); }
header nav a:hover { background:#f0f0f0; color:#000; text-decoration:none; }
header nav a.on { background:var(--accent-bg); color:var(--accent); font-weight:600; }
/* Пункт меню, который не раздел, а действие: цветом показываем, что это кнопка */
header nav a.nav-add { color:var(--accent); font-weight:600; }
header nav a.nav-add:hover { background:var(--accent-bg); color:var(--accent); }
header .sp { flex:1 1 auto; }
header form.inline { display:flex; gap:6px; align-items:center; }
header form.inline input { min-width:230px; }
main { max-width:1340px; margin:0 auto; padding:16px 16px 60px; }
/* Карточки: белые панели на сером фоне, как блоки в биллинге */
.card {
  background:var(--panel); border:1px solid var(--line); border-radius:var(--radius);
  padding:14px 16px; margin:12px 0; box-shadow:var(--shadow);
}
.card.bad { border-color:#e4b9b3; background:#fdf6f5; }
.card.warn { border-color:#efd7a8; background:#fdfaf3; }
.card.ok { border-color:#bfe0bf; background:#f6fbf6; }
/* Цвет текста задаём явно: классы-метки .ok/.bad/.warn включают белый текст для плашек,
   и на карточке («card bad») белый текст ложился на светло-розовый фон — надпись пропадала. */
.card.bad, .card.warn, .card.ok { color:var(--text); }
.card .big { font-size:18px; font-weight:600; margin:0 0 10px; }
.card > div { margin:3px 0; }
h2 {
  font-size:13px; font-weight:600; color:#555; text-transform:uppercase; letter-spacing:.04em;
  margin:22px 0 8px;
}
/* Хлебные крошки: на вложенных страницах видно, откуда пришёл и куда вернуться. */
.crumbs { font-size:12.5px; color:var(--muted2); margin:0 0 12px; }
.crumbs a { color:var(--accent); }
.crumbs .sep { color:var(--muted2); }
/* Таблицы как .table в бутстрапе: белые, рамка снизу 2px, подсветка строки #f5f5f5 */
table {
  width:100%; border-collapse:collapse; font-size:13px; margin:10px 0 20px;
  background:var(--panel); border:1px solid var(--line); border-radius:var(--radius); overflow:hidden;
}
th {
  text-align:left; font-weight:600; color:#333; background:var(--panel2);
  padding:8px 10px; border-bottom:2px solid var(--line); white-space:nowrap; font-size:12.5px;
}
td { padding:8px 10px; border-bottom:1px solid #e8e8e8; vertical-align:top; }
tr:last-child td { border-bottom:0; }
table tr:hover td { background:#f5f5f5; }
tr:nth-child(even) td { background:#fcfcfc; }
.mono { font-family:Menlo, Consolas, "Liberation Mono", monospace; font-size:12.5px; }
.k { color:var(--muted); display:inline-block; min-width:175px; }
.small { color:var(--muted2); font-size:12px; }
.nowrap { white-space:nowrap; }
/* «Объект» и «Имя» в списках идут построчно друг напротив друга: у обеих колонок должна быть
   ОДНА высота строки, иначе подписи уезжают от своих устройств (шрифт у «Объекта» мельче,
   поэтому «normal» даёт разный шаг — высоту задаём числом в пикселях). */
.nml { line-height:19px; }
.objk { font-size:11.5px; line-height:19px; }
/* Каждое устройство в строке порта — своя строка 19px: MAC, объект, имя и «Видели» должны
   стоять напротив своего устройства. Плашка уровня внутри строки тоже 19px, иначе она
   растягивает строку и подписи съезжают (владелец это уже ловил). */
.ln { line-height:19px; }
.ln .lvl { padding:0 6px; line-height:19px; }
.hint { color:var(--muted2); font-size:11.5px; margin-top:2px; }
.auto { color:var(--ok); font-size:13px; font-weight:600; }
/* Метки состояния — как .label в бутстрапе */
.ok, .bad, .warn, .wait {
  display:inline-block; padding:2px 7px; border-radius:2px; font-size:11.5px; font-weight:600; line-height:1.6;
  white-space:nowrap; /* метка — единое слово: «в работе» не должно рваться на две строки */
}
.ok { color:#fff; background:#5cb85c; }
.bad { color:#fff; background:#d9534f; }
.warn { color:#fff; background:#f0ad4e; }
.wait { color:#fff; background:#5bc0de; }
/* Уровни оптики — светлая подложка и тёмный текст того же тона. Так уровень читается
   как справка, а не как тревога, и не спорит с плашкой состояния: та залита полностью
   и остаётся первым, что видно в строке. Цвет текста подобран с контрастом ≥ 4.5:1
   к своей подложке, иначе мелкий текст перестаёт читаться на проекторе и в браузере. */
.lvl { display:inline-block; padding:2px 7px; border-radius:3px; font-size:11.5px;
       font-weight:600; line-height:1.6; white-space:nowrap; }
.lvl.ok { background:#e7f2e7; color:#3d7a3d; }
.lvl.warn { background:#fbf0da; color:#8a5f14; }
.lvl.bad { background:#f9e6e3; color:#a83226; }
/* Поля и кнопки — как .form-control и .btn в биллинге */
input, select, textarea, button {
  font:inherit; color:var(--text); background:#fff; border:1px solid var(--line2);
  border-radius:var(--radius); padding:5px 10px; height:32px;
}
textarea { height:auto; }
input::placeholder { color:#aaa; }
/* Выпадающие списки в сервисе встречаются десятки раз, а выглядели системно: убираем родную
   стрелку и рисуем свою — так select одного роста с полями ввода и читается как поле выбора. */
select {
  appearance:none; -webkit-appearance:none; -moz-appearance:none;
  background-image:url("data:image/svg+xml;charset=utf8,%3Csvg xmlns='http://www.w3.org/2000/svg' width='9' height='6'%3E%3Cpath d='M0 0l4.5 6L9 0z' fill='%23777'/%3E%3C/svg%3E");
  background-repeat:no-repeat; background-position:right 9px center; padding-right:26px;
  max-width:100%;
}
select:hover { border-color:#b5b5b5; }

select:disabled { background-color:#f7f7f7; color:#999; }
input:focus, select:focus, textarea:focus {
  outline:none; border-color:#66afe9; box-shadow:inset 0 1px 1px rgba(102,175,233,.2);
}
button { background:var(--accent); border-color:var(--accent); color:#fff; font-weight:500; cursor:pointer; }
button:hover { background:var(--accent-h); border-color:var(--accent-h); }
.btn2 {
  display:inline-block; background:#fff; border:1px solid var(--line2); color:var(--accent);
  padding:5px 10px; border-radius:var(--radius); height:32px; line-height:20px; font-weight:500;
}
.btn2:hover { background:#f5f5f5; color:var(--accent-h); text-decoration:none; }
.btn2.on { background:var(--accent-bg); border-color:var(--accent); color:var(--accent); font-weight:600; }

/* Форма справочника: строки «подпись — поле» вместо таблицы, чтобы не вчитываться в колонки */
.frm { background:var(--panel); border:1px solid var(--line); border-radius:var(--radius);
       padding:14px 18px; max-width:960px; }
.frow { display:flex; gap:16px; padding:9px 0; border-bottom:1px solid #f2f2f2; }
.frow:last-child { border-bottom:0; }
.fk { width:170px; flex:0 0 170px; color:#333; font-weight:600; font-size:13px; padding-top:7px; }
.fv { flex:1 1 auto; min-width:0; }
.fv input[type=text], .fv input:not([type]) { max-width:520px; width:100%; }
.fhint { color:var(--muted2); font-size:12px; margin-top:4px; }
.req { color:#c0392b; }
.kindpick { display:flex; flex-wrap:wrap; gap:6px; }
.kp { display:inline-flex; align-items:center; border:1px solid var(--line2); border-radius:14px;
      padding:5px 12px; cursor:pointer; font-size:13px; background:#fff; }
.kp:hover { border-color:var(--accent); }
.kp.on { background:var(--accent-bg); border-color:var(--accent); color:var(--accent); font-weight:600; }
.kp input { position:absolute; opacity:0; width:0; height:0; padding:0; border:0; }
.addr3 { display:flex; gap:10px; flex-wrap:wrap; }
.addr3 label { flex:1 1 190px; font-size:12px; color:var(--muted); }
.addr3 input { width:100%; }
/* Полоса фильтров списка: подписи сверху, поля в ряд */
.filt { display:flex; gap:10px; flex-wrap:wrap; align-items:flex-end; background:var(--panel);
        border:1px solid var(--line); border-radius:var(--radius); padding:10px 12px; margin:6px 0 12px; }
.filt label { font-size:12px; color:var(--muted); display:block; }
.filt input, .filt select { min-width:150px; }
.filt form, .filt a { margin:0; }
.row { display:flex; gap:8px; align-items:center; flex-wrap:wrap; }
.grid2 { display:grid; grid-template-columns:repeat(auto-fit, minmax(240px, 1fr)); gap:12px 16px; }
.infostrip { display:grid; grid-template-columns:repeat(auto-fit, minmax(140px, 1fr)); gap:6px 18px;
             align-items:baseline; background:#fff; border:1px solid #ddd; border-radius:2px;
             padding:11px 20px; margin:0 0 16px; box-shadow:0 1px 1px #eee; }
.infostrip .item { display:flex; align-items:baseline; gap:8px; min-width:0; }
.infostrip .lab { color:#777; font-size:12px; white-space:nowrap; }
.infostrip .val { font-size:17px; font-weight:600; color:#1e1e1e; }
.infostrip .item.good .val { color:#3d8b00; }
.infostrip .item.alarm .val { color:#c0392b; }
/* Кнопка-действие (как .btn-primary в биллинге) */
.btn {
  display:inline-block; background:var(--accent); border:1px solid var(--accent); color:#fff;
  padding:5px 12px; border-radius:var(--radius); height:32px; line-height:20px; font-weight:500;
}
.btn:hover { background:var(--accent-h); border-color:var(--accent-h); color:#fff; text-decoration:none; }
/* Шапка страницы: заголовок слева, действие справа */
.phead { display:flex; align-items:center; justify-content:space-between; gap:14px; flex-wrap:wrap; }
/* h2 — это подпись раздела (13px, серый, ЗАГЛАВНЫМИ). Для имени устройства нужен настоящий
   заголовок: иначе название модели читалось как служебная строка. */
.phead h2 { margin:0; font-size:20px; font-weight:600; color:#1e1e1e; text-transform:none; letter-spacing:0; }
.phead .sub { color:var(--muted2); font-size:13px; font-weight:400; margin-left:6px; }
/* Плашки фактов в шапке карточки: коротко «подпись: значение» вместо колонок с переносами */
.chips { display:flex; flex-wrap:wrap; gap:6px 8px; }
.chip { background:#f4f4f4; border:1px solid #e3e3e3; border-radius:3px; padding:2px 9px;
        font-size:13px; color:#1e1e1e; }
.chip .k { min-width:0; margin-right:5px; font-size:12px; }
.chip.ok { background:#f4fbeb; border-color:#b6e07f; }
.chip.bad { background:#fff5f1; border-color:#ffc4b0; }
.chip.warn { background:#fff8f2; border-color:#ffd0b0; }
/* Строка диагностики: поля ввода рядом с кнопками, а не отдельной сеткой во всю ширину */
.diagrow { align-items:center; flex-wrap:wrap; gap:8px; }
.diagrow label { display:inline-flex; align-items:center; gap:6px; margin:0; font-size:12.5px; }
.diagrow label input { width:auto; min-width:160px; margin:0; }
.chip a { color:inherit; }
/* Метка фильтра в выбранном состоянии и кнопка-ссылка (удалить) — как ссылки в биллинге */
.chip.on { background:var(--accent-bg); border-color:var(--accent); color:var(--accent);
           font-weight:600; }
.link { background:none; border:0; padding:0; color:var(--accent); cursor:pointer;
        font:inherit; font-size:12.5px; }
.link:hover { color:var(--accent-hover, #04559e); text-decoration:underline; }
table.form th { width:170px; white-space:normal; }
/* Панель фильтров: подписанные поля ровной сеткой */
.filters {
  display:grid; grid-template-columns:repeat(auto-fit, minmax(165px, 1fr)); gap:10px 14px;
  align-items:end; background:var(--panel); border:1px solid var(--line); border-radius:var(--radius);
  padding:12px 16px; margin:12px 0 8px; box-shadow:var(--shadow);
}
.filters label { margin:0; }
.filters .fbtns { display:flex; gap:8px; }
/* Панель страниц под списками: диапазон, номера, назад/вперёд и размер страницы */
.pager { display:flex; align-items:center; gap:6px; flex-wrap:wrap; margin:8px 0 2px; }
.pager .btn2 { padding:4px 9px; }
.pager .small { margin-right:4px; }
/* Кнопки в таблицах не переносим: иначе строка таблицы вырастает вдвое */
td .btn2 { white-space:nowrap; }
/* Подпись внутри ячейки таблицы — компактная: 175px (как в формах) растягивают столбец,
   и значение уезжает на вторую строку. */
td .k { min-width:0; margin-right:7px; }
/* Плашка состояния в таблице не должна разрываться по «на связи · 29.09» / «16:00» */
td .chip { white-space:nowrap; }
/* Диагностика: строки «подпись — значение» без рамок — компактно и читаемо */
/* Диагностика: подпись — значение. Подпись фиксированной ширины, иначе значения «уезжают»
   вправо и строки читаются как попало. */
table.kv { width:100%; border-collapse:collapse; table-layout:fixed; }
table.kv td { border:0; padding:3px 12px 3px 0; vertical-align:top; line-height:1.5; }
/* min-width:0 обязателен: общее правило .k задаёт 175px, а для ячейки таблицы min-width
   сильнее width — подпись иначе растягивалась на 175px и отжимала значение. */
table.kv td.k { color:#777; white-space:nowrap; width:132px; min-width:0; }
table.kv tr+tr td { border-top:0; }
table.kv .legend { color:#777; font-size:12px; margin-top:2px; }
details.more { margin-top:14px; }
/* Диагностика: слева состояние, справа живые проверки — как настоящие пинги */
.diagcols { display:grid; grid-template-columns:minmax(300px, 1fr) minmax(330px, 1.1fr);
            gap:18px; align-items:start; }
@media (max-width: 900px) { .diagcols { grid-template-columns:1fr; } }
.pane { border:1px solid #eee; border-radius:3px; background:#fafafa; }
.pane > .phead2 { display:flex; justify-content:space-between; gap:8px; padding:5px 8px;
                  border-bottom:1px solid #eee; font-size:12px; color:#777; }
.pane > .pout { height:150px; overflow-y:auto; padding:6px 8px; font-size:12px; line-height:1.55;
                white-space:pre-wrap; word-break:break-word; }
.pane + .pane { margin-top:10px; }
/* строки пинга: таймаут — красным текстом, а не плашкой */
.pout > div.bad { background:none; color:#c0392b; padding:0; border:0; }
/* порт остаётся читаемым в таблице, но видно, что он открывается */
a.portlink { color:#006dcf; text-decoration:none; border-bottom:1px dotted #a9cbe8; }
a.portlink:hover { color:#04559e; border-bottom-color:#04559e; }
details.more summary { cursor:pointer; color:var(--accent); }
/* Ссылка-кнопка в поле фильтра: подпись сверху, кнопка той же высоты, что и поля */
.filters .fadd { display:block; margin-top:4px; text-align:center; white-space:nowrap; }
.num { text-align:right; white-space:nowrap; }
th.num { text-align:right; }
label { display:block; color:#555; font-size:12.5px; }
label input, label select { width:100%; margin-top:4px; }
/* Флажок не должен растягиваться на всю ширину поля: подпись уезжала под квадрат */
label input[type=checkbox], label input[type=radio] { width:auto; height:auto; margin:0 7px 0 0; vertical-align:-1px; }
.row label { display:inline-flex; align-items:center; }
/* Значок «подробнее»: начертание «i» есть в любом шрифте, в отличие от символа ⓘ */
.info { display:inline-block; width:15px; height:15px; line-height:15px; text-align:center;
        border-radius:50%; background:#e8e8e8; color:#555; font-size:11px; font-style:italic;
        cursor:help; vertical-align:-2px; margin-left:3px; }
.info:hover { background:#ddd; }
.uplbox {
  max-height:300px; overflow:auto; border:1px solid var(--line); border-radius:var(--radius);
  padding:6px 10px; margin:8px 0 10px; background:var(--panel2);
}
.upl { display:block; padding:4px 2px; font-size:13px; }
.upl input { width:auto; margin-right:7px; height:auto; }
/* Модальное окно порта: порт открывается поверх страницы, уходить с неё не нужно. */
.modal { position:fixed; inset:0; background:rgba(30,30,30,.45); display:flex; align-items:flex-start;
         justify-content:center; padding:28px 14px; z-index:50; overflow:auto; }
.modal[hidden] { display:none; }
.modal-box { background:#fff; border:1px solid #ccc; border-radius:3px; width:100%; max-width:1080px;
             box-shadow:0 6px 24px rgba(0,0,0,.25); }
.modal-head { display:flex; align-items:center; gap:10px; padding:8px 12px; border-bottom:1px solid #ddd;
              background:#fafafa; position:sticky; top:0; }
.modal-head b { font-size:14px; }
.modal-head .sp { flex:1; }
.modal-body { padding:12px; }
.modal-body .phead { margin-top:0; }
a.portlink, a.portlink:visited { color:#006dcf; }
a.portlink .small { color:#555; }
@media (max-width:760px) {
  main { padding:12px; }
  .k { min-width:0; display:block; }
  .modal { padding:8px; }
  /* Шапка на узком экране: меню прокручивается вбок одной строкой, а не встаёт «лестницей»
     из шести строк; глобальный поиск уходит на свою строку во всю ширину. */
  header { padding:8px 10px; gap:6px; }
  header nav { flex-wrap:nowrap; overflow-x:auto; max-width:100%; }
  header nav a { white-space:nowrap; padding:7px 10px; }
  header .brand span { display:none; }
  header .sp { display:none; }
  header > .small { font-size:11px; }
  header #clk { white-space:nowrap; }
  header form.inline { order:9; flex:1 1 100%; }
  header form.inline input { min-width:0; width:100%; }
}
"""



# --------------------------------------- оформление: Pico CSS как база под нашим слоем темы
# Файл лежит рядом (web/static/pico.min.css, Pico v2.1.1, MIT) и читается один раз при старте:
# панель оператора не должна зависеть от внешней сети, CDN — лишняя точка отказа.
# Это основной вид страниц. Прежняя вёрстка остаётся в константе CSS и отдаётся по ?old=1.
def _load_pico() -> str:
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "pico.min.css")
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.read()
    except OSError:
        return ""


PICO_CSS = _load_pico()


def _load_static(name: str) -> str:
    """Прочитать файл из web/static (лежит рядом с кодом, читается один раз при старте)."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", name)
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.read()
    except OSError:
        return ""


# Наш слой темы поверх Pico: токены панели и предметные компоненты.
THEME_CSS = _load_static("theme.css")

# Собранный CSS основного вида. Отдаётся отдельным адресом (/static/app.css) с кешем, а не
# вставляется в каждую страницу: 100 КБ стилей в ответе на каждую страницу — это лишний трафик
# и медленное открытие. Версия в адресе считается по содержимому: правка theme.css меняет
# адрес, поэтому браузер оператора не держит старую копию.
APP_CSS = (PICO_CSS + "\n" + THEME_CSS) if (PICO_CSS and THEME_CSS) else ""
APP_CSS_VER = hashlib.md5(APP_CSS.encode("utf-8")).hexdigest()[:10] if APP_CSS else ""
# Что можно взять из /static: имя файла → содержимое в памяти (диск читается один раз при старте).
STATIC_CACHE = {"app.css": APP_CSS, "pico.min.css": PICO_CSS, "theme.css": THEME_CSS}


# Быстрый отбор в списке ONU на карточке OLT. Список длинный (у крупных OLT сотни строк),
# и после жалобы абонента нужны не все терминалы, а «не в работе», «оптика хуже −25» или
# «без владельца». Отбор клиентский: страница не перезагружается, адрес не меняется,
# поиск по серийнику/ЛС продолжает работать вместе с ним.
# Таблицы шире окна прокручиваются вбок внутри своей рамки: страница целиком не уезжает,
# а строки при этом растягиваются на всю ширину (иначе справа оставалась пустая полоса).
TABLE_WRAP_JS = r"""<script>
(function () {
  var main = document.querySelector('main');
  if (!main) return;
  var tables = main.querySelectorAll('table');
  for (var i = 0; i < tables.length; i++) {
    var t = tables[i];
    if (t.className.indexOf('kv') >= 0 || t.className.indexOf('form') >= 0) continue;
    var par = t.parentNode;
    if (par && par.className && par.className.indexOf('tw') >= 0) continue;
    var box = document.createElement('div');
    box.className = 'tw';
    par.insertBefore(box, t);
    box.appendChild(t);
  }
})();
</script>"""

ONU_FILTER_JS = r"""<script>
(function () {
  function bindOnuFilter(root) {
    if (!root) return;
    var bar = root.querySelector('.onufilter');
    var table = root.querySelector('#onutable');
    if (!bar || !table) return;
    if (bar.getAttribute('data-bound')) return;
    bar.setAttribute('data-bound', '1');
    var cnt = root.querySelector('#onucount');
    var rows = table.querySelectorAll('tr[data-up]');
    function apply(mode) {
      var shown = 0;
      Array.prototype.forEach.call(rows, function (r) {
        var rx = parseFloat(r.getAttribute('data-rx'));
        var show = mode === 'all' ||
                   (mode === 'down' && r.getAttribute('data-up') === '0') ||
                   (mode === 'weak' && !isNaN(rx) && rx < -25) ||
                   (mode === 'free' && r.getAttribute('data-sub') === '0') ||
                   (mode === 'ups' && r.getAttribute('data-upl') === '1');
        r.hidden = !show;
        if (show) shown++;
      });
      if (cnt) cnt.textContent = 'показано ' + shown + ' из ' + rows.length;
      Array.prototype.forEach.call(bar.querySelectorAll('button[data-of]'), function (b) {
        b.classList.toggle('on', b.getAttribute('data-of') === mode);
      });
    }
    bar.addEventListener('click', function (e) {
      var b = e.target.closest ? e.target.closest('button[data-of]') : null;
      if (b) apply(b.getAttribute('data-of'));
    });
    apply('all');
  }
  window.bindOnuFilter = bindOnuFilter;
  bindOnuFilter(document.querySelector('main') || document);
})();
</script>"""


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    return conn


DEFAULT_SITE_NAME = "ВН-Телеком"


def site_brand(conn=None) -> str:
    """Название сервиса из настроек; при ошибке — значение по умолчанию."""
    own = conn is None
    try:
        if own:
            conn = connect()
        return (st.effective(conn, "site.name") or "").strip() or DEFAULT_SITE_NAME
    except Exception:
        return DEFAULT_SITE_NAME
    finally:
        if own and conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def esc(x) -> str:
    return html.escape("" if x is None else str(x))


# ------------------------------------------------------------------ вход в сервис
# Логин/пароль свои у приложения (nginx-авторизация убрана). Пароли — pbkdf2, не в открытом виде.
COOKIE = "equip_session"
SESSION_TTL = 12 * 3600
_tls = threading.local()


def now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def hash_pw(pw: str, salt: str | None = None) -> str:
    salt = salt or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt), 120_000).hex()
    return f"pbkdf2${salt}${digest}"


def check_pw(pw: str, stored: str) -> bool:
    try:
        _, salt, _ = stored.split("$")
    except ValueError:
        return False
    return hmac.compare_digest(hash_pw(pw, salt), stored)


def set_user_password(conn, username: str, pw: str) -> None:
    conn.execute(
        """INSERT INTO users(username, pw_hash, created_at) VALUES(?,?,?)
           ON CONFLICT(username) DO UPDATE SET pw_hash=excluded.pw_hash""",
        (username, hash_pw(pw), now()),
    )
    conn.commit()


def ensure_users(conn) -> None:
    conn.execute("""CREATE TABLE IF NOT EXISTS users(
                      username TEXT PRIMARY KEY, pw_hash TEXT NOT NULL, created_at TEXT NOT NULL)""")
    conn.commit()


def session_secret() -> bytes:
    path = config.session_key()
    try:
        with open(path, "rb") as fh:
            data = fh.read().strip()
            if data:
                return data
    except FileNotFoundError:
        pass
    data = secrets.token_hex(32).encode()
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(data)
    os.chmod(path, 0o600)
    return data


def make_token(username: str) -> str:
    payload = f"{username}|{int(time.time()) + SESSION_TTL}"
    sig = hmac.new(session_secret(), payload.encode(), hashlib.sha256).hexdigest()[:32]
    return base64.urlsafe_b64encode(f"{payload}|{sig}".encode()).decode()


def parse_token(token: str) -> str | None:
    try:
        raw = base64.urlsafe_b64decode(token.encode()).decode()
        username, exp, sig = raw.rsplit("|", 2)
    except Exception:
        return None
    payload = f"{username}|{exp}"
    good = hmac.new(session_secret(), payload.encode(), hashlib.sha256).hexdigest()[:32]
    if not hmac.compare_digest(sig, good) or int(exp) < time.time():
        return None
    return username


def _nav_of(path: str) -> tuple[str, list[tuple[str, str]]]:
    """Активный пункт меню и путь предков для хлебных крошек — по адресу запроса.

    Раньше подсветка меню угадывалась по началу заголовка страницы: любая новая страница
    с «неудобным» названием молча теряла подсветку. Адрес — надёжнее.
    """
    if path in ("/device", "/device/edit", "/device/new", "/port"):
        return "devices", [("Сетевое оборудование", "devices")]
    if path == "/asset/edit":
        return "assets", [("Устройства сети", "assets")]
    if path == "/profile":
        return "profiles", [("Профили SNMP", "profiles")]
    if path in ("/bras/diag", "/bras/api"):
        return "bras", [("BRAS", "bras")]
    if path in ("/", "/search"):
        return "clients", []
    if path == "/client":
        # Крошка ведёт к поиску абонентов: с карточки не было ни одного перехода к списку.
        return "clients", [("Абоненты", ".")]
    if path == "/devices":
        return "devices", []
    if path == "/assets":
        return "assets", []
    if path == "/monitor":
        return "monitor", []
    if path == "/journal":
        return "journal", []
    if path == "/profiles":
        return "profiles", []
    if path == "/bras":
        return "bras", []
    if path == "/service":
        return "service", []
    if path in ("/settings", "/bootstrap"):
        return "service", [("Обслуживание", "service")]
    if path == "/modules":
        return "service", [("Обслуживание", "service")]
    if path.startswith("/module/"):
        return "service", [("Обслуживание", "service"), ("Модули", "modules")]
    if path == "/help":
        return "help", []
    return "", []


def page(title: str, body: str, refresh: int = 0, user: str | None = None) -> bytes:
    meta = f'<meta http-equiv="refresh" content="{refresh}">' if refresh else ""
    # Вид страницы: Pico CSS + слой темы (web/static/theme.css) вместо прежней константы CSS.
    # Прежняя вёрстка остаётся рабочей и отдаётся по ?old=1 — откат без правки кода.
    if getattr(_tls, "pico", False) and APP_CSS:
        styles = f'<link rel="stylesheet" href="static/app.css?v={APP_CSS_VER}">'
    elif getattr(_tls, "pico", False) and PICO_CSS and THEME_CSS:
        # Запасной путь, если файлы стилей не прочитались при старте: тогда вставляем как было.
        styles = f"<style>{PICO_CSS}</style><style>{THEME_CSS}</style>"
    else:
        styles = f"<style>{CSS}</style>"
    if user is None:
        user = getattr(_tls, "user", None)
    brand = esc(site_brand())
    # Ссылки внутри страниц — относительные: сервис отдаётся и в корне (equip.vash-net.ru),
    # и по пути /equip/ на webhook.vn-tel.ru, при относительных ссылках работает и там, и там.
    # Но на странице из двух сегментов (/device/edit) относительная ссылка «devices» уезжает
    # в /device/devices → «страница не найдена». Поэтому задаём базу: <base href="/equip/">,
    # и все относительные ссылки считаются от корня сервиса, а не от текущего каталога.
    mount = getattr(_tls, "mount", "") or ""
    body = (body.replace('href="/', 'href="')
                .replace("href='/", "href='")
                .replace('action="/', 'action="'))
    # Кто вошёл — коротко: «вы вошли как» отжимало меню и подпись вылезала за край.
    who = f'<span class="small nowrap"><b>{esc(user)}</b> · <a href="logout">выход</a></span>' if user else ""
    bare = getattr(_tls, "bare", False)
    # Поле поиска в шапке — переход к поиску абонентов с любой страницы. На главной и на самой
    # выдаче его не рисуем: там эта же форма стоит целиком, и получалось два поля с именем q.
    # Подпись в поле короткая: на узкой шапке длинный текст обрезался многоточием
    # («поиск абоне»), а что именно принимает поиск — в подсказке поля.
    hdr_search = ('<form class="inline" method="get" action="search">'
                  '<input type="search" name="q" placeholder="абонент" '
                  'title="лицевой счёт, ФИО, телефон, MAC или IP — Enter, чтобы найти" '
                  'autocomplete="off"></form>'
                  if getattr(_tls, "hdr_search", True) else "")
    # Активный раздел берём из адреса запроса (_tls.nav ставит do_GET): раньше он угадывался
    # по началу заголовка, и страница с «неудобным» заголовком молча теряла подсветку
    # (владелец это ловил). Эвристика по заголовку оставлена только запасным путём —
    # для страниц, которые рисуются вне do_GET.
    active = getattr(_tls, "nav", None)
    if active is None:
        if title.startswith(("Камеры", "Устройства сети", "Карточка устройства")):
            active = "assets"
        elif title.startswith(("Устройство", "Новое", "Оборудование", "Сетевое", "Карточка",
                               "Изменение", "Терминал", "Оптический", "Порт")):
            active = "devices"
        elif title.startswith("Мониторинг"):
            active = "monitor"
        elif title.startswith("Журнал"):
            active = "journal"
        elif title.startswith(("Профили", "Профиль")):
            active = "profiles"
        elif title.startswith("BRAS"):
            active = "bras"
        else:
            active = ""
    module_nav = "".join(
        f'<a href="module/{esc(m.code)}" title="{esc(m.description)}">{esc(m.nav_label)}</a>'
        for m in modreg.all_modules() if m.nav_label)
    # Хлебные крошки: do_GET кладёт в _tls.crumbs путь предков [(подпись, ссылка), …],
    # последним звеном всегда идёт заголовок самой страницы. На корневых страницах путь пуст
    # и крошки не рисуются.
    trail = list(getattr(_tls, "crumbs", None) or []) + [(title, "")]
    crumbs = ""
    if len(trail) > 1:
        crumbs = '<div class="crumbs">' + ' <span class="sep">›</span> '.join(
            f'<a href="{href}">{esc(lab)}</a>' if href else f'<span>{esc(lab)}</span>'
            for lab, href in trail) + '</div>'
    return f"""<!doctype html><html lang="ru" data-theme="light"><head><meta charset="utf-8">
<base href="{mount}/">
<meta name="viewport" content="width=device-width,initial-scale=1">{meta}
<title>{esc(title)} — оборудование {brand}</title>{styles}</head><body>
<header>
  <a class="brand" href="./" title="Поиск абонентов">{brand}</a>
  {"" if bare else f'''<nav>
    <a href="./" class="{'on' if active == 'clients' else ''}">Абоненты</a>
    <a href="devices" class="{'on' if active == 'devices' else ''}">Сетевое оборудование</a>
    <a href="assets" class="{'on' if active == 'assets' else ''}">Устройства сети</a>
    <a href="monitor" class="{'on' if active == 'monitor' else ''}">Мониторинг</a>
    <a href="journal" class="{'on' if active == 'journal' else ''}">Журнал</a>
  </nav>
  <span class="sp"></span>
  {hdr_search}
  <nav class="nav-tools">
    <a href="profiles" class="{'on' if active == 'profiles' else ''}" title="Профили SNMP">Профили</a>
    <a href="bras" class="{'on' if active == 'bras' else ''}">BRAS</a>
    <a href="service" class="{'on' if active == 'service' else ''}" title="Обслуживание: срок хранения MAC, размер базы">Обслуживание</a>
    {module_nav}
    <a href="help" class="{'on' if active == 'help' else ''}">Справка</a>
  </nav>
  {who}
  <span class="small" id="clk">{time.strftime('%d.%m %H:%M:%S')}</span>'''}
</header><main>{crumbs}{body}</main>
{TABLE_WRAP_JS}
{ONU_FILTER_JS}
<div class="modal" id="appmodal" hidden role="dialog" aria-modal="true" aria-labelledby="appmodal-title">
  <div class="modal-box">
    <div class="modal-head"><b id="appmodal-title">Карточка</b><span class="sp"></span>
      <button class="btn2" type="button" id="appmodal-x">Закрыть</button></div>
    <div class="modal-body" id="appmodal-body"></div>
  </div>
</div>
<script>
// Одно окно на порт, терминал и формы правки. Страница не меняется; Ctrl-клик — как обычная ссылка.
(function () {{
  var box = document.getElementById('appmodal');
  var body = document.getElementById('appmodal-body');
  var titleEl = document.getElementById('appmodal-title');
  if (!box || !body) return;
  var lastFocus = null;
  function close() {{
    box.hidden = true;
    body.innerHTML = '';
    document.body.style.overflow = '';
    if (lastFocus && lastFocus.focus) lastFocus.focus();
  }}
  window.closeAppModal = close;
  window.closeAssetForm = close;
  function cleanHref(href) {{
    href = (href || '').replace(/&amp;/g, '&');
    href = href.replace(/([?&])frag=1(&|$)/g, function (_, a, b) {{ return b === '&' ? a : ''; }});
    href = href.replace(/[?&]$/, '');
    return href;
  }}
  function titleOf(href) {{
    if (href.indexOf('onu=') >= 0) return 'Терминал';
    if (href.indexOf('port?') >= 0) return 'Порт';
    if (href.indexOf('device/new') >= 0) return 'Новое оборудование';
    if (href.indexOf('device/edit') >= 0) return 'Изменить оборудование';
    if (href.indexOf('asset/edit') >= 0) {{
      return /[?&]id=[1-9]/.test(href) ? 'Изменить устройство' : 'Новое устройство';
    }}
    return 'Карточка';
  }}
  function isModalHref(href) {{
    href = cleanHref(href);
    if (href.indexOf('port?') >= 0) return true;
    if (href.indexOf('asset/edit') >= 0) return true;
    if (href.indexOf('device/edit') >= 0 || href.indexOf('device/new') >= 0) return true;
    return false;
  }}
  function open(href) {{
    href = cleanHref(href);
    lastFocus = document.activeElement;
    box.hidden = false;
    document.body.style.overflow = 'hidden';
    if (titleEl) titleEl.textContent = titleOf(href);
    body.innerHTML = '<div class="small">загружаю…</div>';
    var url = href + (href.indexOf('?') >= 0 ? '&' : '?') + 'frag=1';
    fetch(url, {{credentials: 'same-origin'}}).then(function (r) {{ return r.text(); }})
      .then(function (t) {{
        body.innerHTML = t;
        // innerHTML не выполняет <script> из фрагмента, а формам правки нужен каскад адреса.
        body.querySelectorAll('script').forEach(function (old) {{
          var sc = document.createElement('script');
          if (old.src) sc.src = old.src; else sc.text = old.textContent;
          old.parentNode.replaceChild(sc, old);
        }});
        var cap = body.querySelector('[data-modal-title]');
        if (cap && titleEl && cap.getAttribute('data-modal-title'))
          titleEl.textContent = cap.getAttribute('data-modal-title');
        box.scrollTop = 0;
        if (window.bindOnuFilter) window.bindOnuFilter(body);
        var focus = body.querySelector('input:not([type=hidden]), select, textarea, button, a');
        if (focus) try {{ focus.focus(); }} catch (e) {{}}
      }})
      .catch(function (e) {{
        body.innerHTML = '<div class="card bad">Не удалось открыть: ' + e + '</div>';
      }});
  }}
  document.addEventListener('click', function (e) {{
    var a = e.target.closest ? e.target.closest('a') : null;
    if (!a) return;
    var href = a.getAttribute('href') || '';
    if (!isModalHref(href) && !a.classList.contains('editasset') && !a.classList.contains('editdevice')
        && !a.classList.contains('portlink')) return;
    if (!isModalHref(href)) return;
    if (e.metaKey || e.ctrlKey || e.shiftKey || e.altKey || e.button !== 0) return;
    e.preventDefault();
    open(href);
  }});
  box.addEventListener('click', function (e) {{ if (e.target === box) close(); }});
  var x = document.getElementById('appmodal-x');
  if (x) x.addEventListener('click', close);
  document.addEventListener('keydown', function (e) {{
    if (e.key === 'Escape' && !box.hidden) close();
  }});
}})();
</script>
<script>
// Часы в шапке: серверное время «замерзало» до перезагрузки страницы и выглядело как
// «панель повисла». Тикаем от времени браузера, чтобы часы шли на любой странице.
(function () {{
  var e = document.getElementById('clk');
  if (!e) return;
  function p(n) {{ return (n < 10 ? '0' : '') + n; }}
  function tick() {{
    var d = new Date();
    e.textContent = p(d.getDate()) + '.' + p(d.getMonth() + 1) + ' ' +
                    p(d.getHours()) + ':' + p(d.getMinutes()) + ':' + p(d.getSeconds());
  }}
  tick();
  setInterval(tick, 1000);
}})();
</script>
</body></html>""".encode("utf-8")


def ping(ip: str, count: int = 2, timeout_s: int = 1) -> tuple[bool, str]:
    """Ответ на ICMP здесь и сейчас, для разовой диагностики (в базу не пишется).

    Реализация одна на проект — в ядре (`core.ping_host_sync`): держать второй вызов
    системного ping в веб-слое незачем, а расходиться две копии со временем начнут.
    """
    ok = core.ping_host_sync(ip, timeout=float(timeout_s), count=count)
    return ok, "" if ok else "нет ответа на ping"

def mac_variants(mac: str) -> list[str]:
    m = re.sub(r"[^0-9a-fA-F]", "", mac or "").upper()
    if len(m) != 12:
        return [mac.upper()] if mac else []
    out = [":".join(m[i:i + 2] for i in range(0, 12, 2)), "-".join(m[i:i + 2] for i in range(0, 12, 2))]
    return out


# --------------------------------------------------------------- запросы к базе

def find_clients(conn, q: str = "", mac: str = "", params_id: int | None = None, limit: int = 40):
    if params_id:
        return conn.execute("SELECT * FROM clients WHERE params_id=?", (params_id,)).fetchall()
    if mac:
        rows = []
        for v in mac_variants(mac):
            rows += conn.execute("SELECT * FROM clients WHERE UPPER(mac) LIKE ? LIMIT ?",
                                 (f"%{v.upper()}%", limit)).fetchall()
        return rows
    if q:
        like = f"%{q.strip()}%"
        return conn.execute(
            """SELECT * FROM clients WHERE ls LIKE ? OR name LIKE ? OR address LIKE ? OR phone LIKE ?
               OR UPPER(mac) LIKE ? OR ip LIKE ? LIMIT ?""",
            (like, like, like, like, like.upper(), like, limit)).fetchall()
    return []


def addr_nasps(conn) -> list:
    """Населённые пункты из справочника адресов нового биллинга."""
    return [r["nasp"] for r in conn.execute(
        "SELECT nasp, COUNT(*) n FROM addr_address WHERE COALESCE(nasp,'')<>'' "
        "GROUP BY nasp ORDER BY nasp")]


def addr_streets(conn, nasp: str | None = None) -> list:
    q = "SELECT DISTINCT street FROM addr_address WHERE COALESCE(street,'')<>''"
    params: list = []
    if nasp:
        q += " AND nasp=?"
        params.append(nasp)
    return [r["street"] for r in conn.execute(q + " ORDER BY street", params)]


def addr_houses(conn, nasp: str | None = None, street: str | None = None) -> list:
    q = ("SELECT DISTINCT house FROM addr_address WHERE COALESCE(house,'')<>''")
    params: list = []
    if nasp:
        q += " AND nasp=?"
        params.append(nasp)
    if street:
        q += " AND street=?"
        params.append(street)
    # дома бывают «5», «5А», «12/2» — сортируем по числу, а не по строке
    key = lambda h: (int(re.sub(r"\D", "", h) or 0), h)
    return sorted((r["house"] for r in conn.execute(q, params)), key=key)


def addr_select_js(all_label: str = "все") -> str:
    """Фильтры адреса в списке устройств: улица и дом заполняются только после выбора
    населённого пункта — иначе в списке сразу оказываются все улицы из справочника."""
    base = getattr(_tls, "mount", "") or ""
    return f"""<script>
(function() {{
  var n = document.getElementById('f_nasp'), s = document.getElementById('f_street'),
      h = document.getElementById('f_house');
  if (!n || !s || !h) return;
  function fill(el, list, label) {{
    var keep = el.value;
    el.innerHTML = '<option value="">' + label + '</option>' +
      (list || []).map(function(v) {{ return '<option value="' + v + '">' + v + '</option>'; }}).join('');
    el.value = keep;
    if (el.value !== keep) el.value = '';
    // список вариантов пересобран — поле выбора должно показать новое значение
    el.dispatchEvent(new Event('change', {{bubbles: true}}));
  }}
  function off() {{
    s.disabled = true; h.disabled = true;
    fill(s, [], 'сначала н.п.');
    fill(h, [], 'сначала н.п.');
  }}
  function load() {{
    if (!n.value) {{ off(); return; }}
    s.disabled = false; h.disabled = false;
    fetch('{base}/addr/options?nasp=' + encodeURIComponent(n.value || '') +
          '&street=' + encodeURIComponent(s.value || ''))
      .then(function(r) {{ return r.json(); }})
      .then(function(j) {{
        fill(s, j.streets, 'улица: {all_label}');
        fill(h, j.houses, 'дом: {all_label}');
      }})
      .catch(function() {{}});
  }}
  n.addEventListener('change', function() {{ s.value = ''; h.value = ''; load(); }});
  s.addEventListener('change', function() {{ h.value = ''; load(); }});
  load();
}})();
</script>"""


def addr_cascade_js() -> str:
    """Подгрузка улиц и домов из справочника биллинга при выборе н.п.

    Поля формы — <select> (`f_street`, `f_house`), а не datalist: список пересобирается
    после ответа /addr/options. Без этого улица и дом оставались пустыми при смене н.п.
    """
    base = getattr(_tls, "mount", "") or ""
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
    fetch('{base}/addr/options?nasp=' + encodeURIComponent(n.value || '') +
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


def dlabel(row, ip: bool = True) -> str:
    """Одно представление устройства во всём интерфейсе: модель · собственное имя · адрес.

    Раньше в одном месте показывалось имя (обрезанный sysDescr), в другом модель (sysDescr
    вместе с версией прошивки) — по ним нельзя было понять, что это за устройство.
    """
    def pick(*keys):
        for k in keys:
            try:
                v = row[k]
            except (IndexError, KeyError):
                continue
            if v not in (None, ""):
                return str(v)
        return None

    return core.device_label(pick("model", "device_model"), pick("sysname", "device_sysname"),
                             pick("ip", "device_ip") if ip else None,
                             fallback=pick("name", "device_name"))


STATUS_SHORT = {"ok": "отвечает", "auth": "нет доступа", "timeout": "не отвечает",
                "no_ping": "нет ответа",
                "unreachable": "недоступен", "bad_oid": "нет нужных таблиц",
                "other": "ошибка опроса", "unknown": "не опрашивалось"}


def device_page_title(conn, device_id: int) -> str:
    """Заголовок карточки: модель и IP."""
    row = conn.execute("SELECT model, sysname, name, ip FROM devices WHERE id=?",
                       (device_id,)).fetchone()
    if not row:
        return "Оборудование"
    base = row["model"] or row["sysname"] or row["name"] or "Оборудование"
    return f'{base} · {row["ip"]}' if row["ip"] else base


def port_page_title(conn, device_id: int, if_index: int, onu_index: int) -> str:
    """Заголовок порта или терминала."""
    row = conn.execute("SELECT model, sysname, name FROM devices WHERE id=?",
                       (device_id,)).fetchone()
    dev = ((row["model"] or row["sysname"] or row["name"]) if row else "") or "Оборудование"
    if onu_index:
        o = conn.execute("SELECT onu_no FROM onus WHERE device_id=? AND onu_index=?",
                         (device_id, onu_index)).fetchone()
        return (f'Терминал {o["onu_no"]} — {dev}' if o and o["onu_no"] is not None
                else f'Терминал — {dev}')
    p = conn.execute("SELECT if_name, if_descr, if_index FROM ports WHERE device_id=? AND if_index=?",
                     (device_id, if_index)).fetchone()
    name = core.port_title(p["if_name"], p["if_descr"], p["if_index"]) if p else str(if_index)
    return f'Порт {name} — {dev}'


def status_short(code: str | None, err: str | None = None) -> str:
    """Короткое состояние для таблиц: полный текст — в подсказке."""
    key = (code or "").strip() or core.status_code(err)
    return STATUS_SHORT.get(key, STATUS_SHORT["unknown"])


def mac_locations(conn, mac: str):
    rows = []
    for v in mac_variants(mac):
        rows += conn.execute(
            f"""SELECT m.mac, m.vlan, m.if_index, m.first_seen, m.last_seen, m.seen_count,
                      COALESCE(m.behind_trunk, 0) AS behind_trunk,
                      d.id AS device_id, d.name AS device_name, d.ip AS device_ip,
                      d.model AS device_model, d.sysname AS device_sysname,
                      d.nasp, d.street, d.house, d.place, {ADDR_SUBQUERY},
                      p.if_name, p.if_descr, p.if_alias, p.usage, p.oper_status, p.speed_mbps,
                      p.in_errors, p.out_errors,
                      -- тип порта и оптика модуля: по ним карточка пишет «оптика/медь» и уровни
                      p.media, p.tx_dbm, p.rx_dbm, p.optic,
                      -- Сколько MAC на порту: fdb_macs — число из последнего опроса (на
                      -- магистралях адреса не храним, только это число), иначе реальные строки.
                      COALESCE(NULLIF(p.fdb_macs, 0),
                               (SELECT COUNT(*) FROM mac_seen x WHERE x.device_id = m.device_id
                                AND x.if_index = m.if_index)) AS port_macs,
                      o.onu_mac, o.serial AS onu_serial, o.status AS onu_status,
                      o.pon_port AS onu_port, o.onu_no AS onu_no, o.onu_index AS onu_index,
                      o.distance_m, o.uptime_s AS onu_uptime, o.copper_status, o.copper_speed,
                      o.rx_power, o.tx_power, o.last_down, o.last_down_at,
                      (SELECT pr.code FROM profiles pr WHERE pr.id = d.profile_id) AS pcode
               FROM mac_seen m JOIN devices d ON d.id = m.device_id
               LEFT JOIN ports p ON p.device_id = m.device_id AND p.if_index = m.if_index
               LEFT JOIN onus o ON o.device_id = m.device_id AND o.onu_index = m.if_index
                    AND EXISTS (SELECT 1 FROM profiles pr WHERE pr.id = d.profile_id
                                 AND (pr.code = 'olt' OR pr.kind = 'pon'))
               WHERE UPPER(m.mac) = ? AND COALESCE(m.behind_trunk,0) = 0""",
               (v.upper(),)).fetchall()
        if rows:
            break
    return rows


def mac_last_known(conn, mac: str):
    """Последнее известное место MAC — из истории (mac_history), а не из текущего снимка.

    Нужна, когда MAC сейчас нигде не виден: порт погашен, абонент выключил оборудование,
    переехал. mac_seen такие адреса забывает, mac_history — нет (владелец, 13.10.2026:
    «порт офф, но абонент там должен был раньше найтись»). Возвращаем одну самую свежую
    запись; если адрес виден и сейчас, история не нужна.
    """
    if not mac:
        return None
    for v in mac_variants(mac):
        row = conn.execute(
            f"""SELECT h.mac, h.vlan, h.if_index, h.first_seen, h.last_seen, h.seen_count,
                      0 AS behind_trunk,
                      d.id AS device_id, d.name AS device_name, d.ip AS device_ip,
                      d.model AS device_model, d.sysname AS device_sysname,
                      d.nasp, d.street, d.house, d.place, {ADDR_SUBQUERY},
                      p.if_name, p.if_descr, p.if_alias, p.usage, p.oper_status, p.speed_mbps,
                      p.in_errors, p.out_errors,
                      p.media, p.tx_dbm, p.rx_dbm, p.optic,
                      COALESCE(NULLIF(p.fdb_macs, 0), 0) AS port_macs,
                      o.onu_mac, o.serial AS onu_serial, o.status AS onu_status,
                      o.pon_port AS onu_port, o.onu_no AS onu_no, o.onu_index AS onu_index,
                      o.distance_m, o.uptime_s AS onu_uptime, o.copper_status, o.copper_speed,
                      o.rx_power, o.tx_power, o.last_down, o.last_down_at,
                      (SELECT pr.code FROM profiles pr WHERE pr.id = d.profile_id) AS pcode
               FROM mac_history h JOIN devices d ON d.id = h.device_id
               LEFT JOIN ports p ON p.device_id = h.device_id AND p.if_index = h.if_index
               LEFT JOIN onus o ON o.device_id = h.device_id AND o.onu_index = h.if_index
                    AND EXISTS (SELECT 1 FROM profiles pr WHERE pr.id = d.profile_id
                                 AND (pr.code = 'olt' OR pr.kind = 'pon'))
               WHERE UPPER(h.mac) = ?
               ORDER BY h.last_seen DESC LIMIT 1""", (v.upper(),)).fetchone()
        if row:
            return row
    return None


def mac_best_places(conn, macs: list[str]) -> dict:
    """Одно место подключения на MAC для списка абонентов.

    Берём только абонентский порт или терминал OLT. Магистраль в список не ставим:
    через неё виден весь сегмент, это не точка подключения. Если MAC есть и там,
    и там — оставляем терминал: это точнее, чем порт коммутатора перед OLT.
    """
    keys = []
    for mac in macs:
        m = re.sub(r"[^0-9a-fA-F]", "", mac or "").upper()
        if len(m) == 12:
            keys.append(m)
    keys = list(dict.fromkeys(keys))
    if not keys:
        return {}
    ph = ",".join("?" * len(keys))
    rows = conn.execute(
        f"""SELECT m.mac, m.if_index, COALESCE(m.behind_trunk, 0) AS behind_trunk, 0 AS from_history,
                   d.id AS device_id, d.name AS device_name, d.ip AS device_ip,
                   d.model AS device_model, d.sysname AS device_sysname,
                   p.if_name, p.if_descr, p.if_alias, p.usage,
                   COALESCE(NULLIF(p.fdb_macs, 0),
                            (SELECT COUNT(*) FROM mac_seen x WHERE x.device_id = m.device_id
                             AND x.if_index = m.if_index)) AS port_macs,
                   o.onu_mac, o.serial AS onu_serial, o.onu_no AS onu_no,
                   o.pon_port AS onu_port, o.onu_index AS onu_index
            FROM mac_seen m JOIN devices d ON d.id = m.device_id
            LEFT JOIN ports p ON p.device_id = m.device_id AND p.if_index = m.if_index
            LEFT JOIN onus o ON o.device_id = m.device_id AND o.onu_index = m.if_index
                 AND EXISTS (SELECT 1 FROM profiles pr WHERE pr.id = d.profile_id
                              AND (pr.code = 'olt' OR pr.kind = 'pon'))
            WHERE REPLACE(REPLACE(UPPER(m.mac), ':', ''), '-', '') IN ({ph})
              AND COALESCE(m.behind_trunk, 0) = 0""",
        keys).fetchall()
    by: dict[str, list] = {}
    for r in rows:
        key = re.sub(r"[^0-9A-F]", "", (r["mac"] or "").upper())
        by.setdefault(key, []).append(r)
    out = {}
    for key, locs in by.items():
        good = [r for r in locs if access_kind(r) in ("access", "pon")]
        pon = [r for r in good if access_kind(r) == "pon"]
        pool = pon or good
        if not pool:
            continue
        out[key] = min(pool, key=lambda r: (r["port_macs"] or 0))
    # Адреса, которых сейчас не видно ни на одном порту, ищем в истории наблюдений. Владелец
    # (13.10.2026): «Почему 8060 не найден? Мы же по истории теперь знаем, что он на 45 порту» —
    # в поиске должно стоять это место с пометкой «не в сети», а не «не найден». Флаг from_history
    # отличает последнее известное место от того, где адрес виден сейчас.
    rest = [k for k in keys if k not in out]
    if rest:
        marks = ",".join("?" * len(rest))
        for r in conn.execute(
                f"""SELECT h.mac, h.if_index, 0 AS behind_trunk, 1 AS from_history,
                           d.id AS device_id, d.name AS device_name, d.ip AS device_ip,
                           d.model AS device_model, d.sysname AS device_sysname,
                           p.if_name, p.if_descr, p.if_alias, p.usage,
                           COALESCE(NULLIF(p.fdb_macs, 0), 0) AS port_macs,
                           o.onu_mac, o.serial AS onu_serial, o.onu_no AS onu_no,
                           o.pon_port AS onu_port, o.onu_index AS onu_index,
                           h.last_seen AS hist_last_seen
                    FROM mac_history h JOIN devices d ON d.id = h.device_id
                    LEFT JOIN ports p ON p.device_id = h.device_id AND p.if_index = h.if_index
                    LEFT JOIN onus o ON o.device_id = h.device_id AND o.onu_index = h.if_index
                         AND EXISTS (SELECT 1 FROM profiles pr WHERE pr.id = d.profile_id
                                      AND (pr.code = 'olt' OR pr.kind = 'pon'))
                    WHERE REPLACE(REPLACE(UPPER(h.mac), ':', ''), '-', '') IN ({marks})
                    ORDER BY h.last_seen DESC""", rest):
            key = re.sub(r"[^0-9A-F]", "", (r["mac"] or "").upper())
            if key in out:
                continue          # нашли в текущем снимке позже — он главнее
            if access_kind(r) not in ("access", "pon"):
                continue          # магистраль и терминальные адреса точкой подключения не считаем
            out[key] = r          # первая строка на MAC — самая свежая (ORDER BY last_seen DESC)
    return out


# Расшифровка состояния терминала ONU живёт в core (onu_status_text): у каждого вендора
# свои коды. Раньше здесь был общий словарь «1 — в работе, остальное — нет», из-за него
# состояние терминалов ZTE (3 — в работе, 6 — выключен) показывалось неверно.


ADDR_JUNK_PARTS = ("без улицы", "без дома", "без адреса", "номер дома", "б/д", "б/н", "нет", "-", "—")
# Заглушка может прийти с приставкой: «д. Без дома», «д. Б/н»
ADDR_JUNK_RE = re.compile(r"^(?:д\.?\s*)?(" + "|".join(re.escape(x) for x in ADDR_JUNK_PARTS) + r")$",
                          re.IGNORECASE)


def addr_clean_text(text: str | None, limit: int = 5) -> str:
    """Адрес сплошной строкой -> без служебных значений («Без улицы», «д. Без дома», «Б/н»)."""
    parts = [p.strip() for p in str(text or "").split(",") if p.strip()]
    return ", ".join(p for p in parts if not ADDR_JUNK_RE.match(p))[:200]


def addr_line(*parts, sep: str = ", ") -> str:
    """Адрес из полей карточки (н.п., улица, дом, место) без служебных значений справочника.

    «номер дома», «Без улицы», «Без дома» — это заглушки справочника биллинга, а не адрес: в
    списках и в диагностике абонента они читались как часть адреса («Адрес установки: номер
    дома в замке»).
    """
    return sep.join(p.strip() for p in (str(x or "") for x in parts)
                    if p.strip() and p.strip().lower() not in ADDR_JUNK_PARTS)


def addr_short(name: str | None) -> str:
    """«д. Гостилицы, Центральная, д. 5, кв. 12» -> «д. Гостилицы, Центральная, д. 5».

    Квартира (кв.) для оборудования не нужна, а подъезд/этаж/узел/чердак — полезны:
    по ним понятно, куда идти с коммутатором. Населённый пункт сам начинается с «д.»
    (деревня), поэтому раньше адрес ошибочно обрезался до одного населённого пункта.
    """
    if not name:
        return ""
    parts = [p.strip() for p in name.split(",") if p.strip()]
    out = [p for p in parts if not re.match(r"^(кв\.|квартира)", p.lower())]
    # «Без улицы», «Без дома», «номер дома» — служебные значения справочника биллинга,
    # а не адрес: в списках они читались как часть адреса («д. Копорье, Без улицы, д. 9»).
    out = [p for p in out if not ADDR_JUNK_RE.match(p)]
    return ", ".join(out[:5])


ADDR_SUBQUERY = """(SELECT a.name FROM device_address da JOIN addr_address a ON a.id = da.address_id
                    WHERE da.device_id = d.id AND da.confidence IN ('high','medium')
                    ORDER BY (da.source = 'карточка устройства') DESC, (a.mountpoint = 0), a.id
                    LIMIT 1) AS addr_name"""

# Порядок выбора адреса устройства: сначала привязка из карточки (её поставил человек),
# затем дом/монтажная точка, затем уверенность. Без CASE строки 'medium'/'low'/'high'
# сортировались бы по алфавиту, и «низкая» уверенность выигрывала у «высокой».
CAT_ADDR_ORDER = ("da.source = 'карточка устройства' DESC, (a.mountpoint = 0), "
                  "(a.flat IS NOT NULL), "
                  "CASE da.confidence WHEN 'high' THEN 0 WHEN 'medium' THEN 1 ELSE 2 END, a.id")


PORT_USAGES = [("abonent", "абонент"), ("uplink", "аплинк/магистраль"), ("pon", "PON"),
               ("service", "служебный"), ("pruned", "отключён (обрезан)"),
               ("broken", "неисправен"), ("unknown", "не определён")]


def usage_title(code: str | None) -> str:
    for c, t in PORT_USAGES:
        if c == (code or ""):
            return t
    return code or "—"


def find_subscribers(conn, q: str, limit: int = 40):
    """Поиск абонента по лицевому счёту, ФИО, адресу, телефону.

    Лицевой счёт и ФИО лежат в справочнике абонентов (в выгрузке услуг их нет),
    поэтому ищем там, а услугу (params_id) подтягиваем из кэша по id абонента.
    """
    q = (q or "").strip()
    if not q:
        return []
    digits = re.sub(r"\D", "", q)
    rows = []
    if digits:
        d = int(digits)
        rows = conn.execute(
            """SELECT s.*, c.params_id, c.mac, c.ip, c.account_id
               FROM subscribers s LEFT JOIN clients c ON c.customer_id = s.customer_id
               WHERE s.ls = :d OR s.customer_id = :d OR c.params_id = :d OR c.account_id = :d
               ORDER BY (s.ls = :d) DESC, s.ls
               LIMIT :lim""", {"d": d, "lim": limit}).fetchall()
    if not rows:
        like = f"%{q}%"
        rows = conn.execute(
            """SELECT s.*, c.params_id, c.mac, c.ip, c.account_id
               FROM subscribers s LEFT JOIN clients c ON c.customer_id = s.customer_id
               WHERE s.name LIKE ? OR s.address LIKE ? OR s.phone LIKE ?
                     OR s.ls LIKE ? OR c.mac LIKE ? OR c.ip LIKE ?
               LIMIT ?""", (like, like, like, like, like.upper(), like, limit)).fetchall()
    return rows


def port_connections(conn, device_id: int):
    """Кто виден на каждом порту устройства: абонент, ONU или «тут забыт аплинк».

    Один MAC виден на нескольких устройствах сегмента — за портом-магистралью стоит целый дом.
    Поэтому места, где MAC виден через магистраль (помеченный аплинк или порт с десятками MAC),
    считаются не подключением, а признаком потерянной пометки: см. access_kind().
    """
    return conn.execute(
        """SELECT m.if_index, m.mac, m.vlan, m.first_seen, m.last_seen, m.seen_count,
                  (SELECT COUNT(*) FROM mac_seen x WHERE UPPER(x.mac) = UPPER(m.mac)
                     AND COALESCE(x.behind_trunk,0)=0) AS places,
                  COALESCE(NULLIF(p.fdb_macs, 0),
                           (SELECT COUNT(*) FROM mac_seen x2 WHERE x2.device_id = m.device_id
                              AND x2.if_index = m.if_index)) AS macs_on_port,
                  c.params_id, c.account_id, c.customer_id, c.mac AS client_mac,
                  s.name AS sub_name, s.ls AS sub_ls, s.address AS sub_address,
                  COALESCE(s.name, c.name) AS who_name, COALESCE(s.ls, c.ls) AS who_ls,
                  COALESCE(s.address, c.address) AS who_address,
                  o.onu_mac, o.serial AS onu_serial, o.status AS onu_status,
                  o.pon_port AS onu_port, o.onu_no AS onu_no, o.onu_index AS onu_index,
                  o.distance_m, o.uptime_s AS onu_uptime, o.copper_status, o.copper_speed,
                  o.rx_power, o.tx_power, o.last_down, o.last_down_at,
                  p.usage, p.if_name, p.if_descr, p.if_alias, p.in_errors, p.out_errors
           FROM mac_seen m
           LEFT JOIN clients c ON UPPER(c.mac) = UPPER(m.mac)
           LEFT JOIN subscribers s ON s.customer_id = c.customer_id
           LEFT JOIN onus o ON (o.device_id = m.device_id AND o.onu_index = m.if_index)
                               OR UPPER(o.onu_mac) = UPPER(m.mac)
           LEFT JOIN ports p ON p.device_id = m.device_id AND p.if_index = m.if_index
           WHERE m.device_id = ?
           ORDER BY m.if_index, COALESCE(s.name, c.name, m.mac)""",
        (device_id,)).fetchall()


# Про доступ к устройству в интерфейсе ничего не показываем: владелец просил убрать это
# с карточки («ничего про доступ и проверку доступа выводить не нужно») — значения живут
# в форме настроек, там же их и правят.


def device_form_html(conn, device_id: int = 0, error: str = "", frag: bool = False) -> str:
    d = None
    if device_id:
        d = conn.execute("SELECT * FROM devices WHERE id=?", (device_id,)).fetchone()
        if not d:
            return '<div class="card bad">Устройство не найдено</div>'
    profiles = conn.execute("SELECT code, title, kind FROM profiles ORDER BY kind DESC, code").fetchall()

    def val(field, default=""):
        if d is None:
            return default
        v = d[field]
        return "" if v is None else v

    def checked(field, default=1):
        if d is None:
            return " checked" if default else ""
        return " checked" if (d[field] or 0) else ""

    def sensor_checked() -> str:
        """Сенсор «ping» включён? У нового устройства — да: состояние проверяем пингом.

        Нет ответа на ping — устройство считается офлайн и обход SNMP не запускается, поэтому
        на пинге и стоит весь парк (см. migrate_sensor_ping.py — он включал его по факту проверки).
        Снятая галочка — проверка только по SNMP, как было раньше.
        """
        if d is None or "sensor" not in d.keys():
            return " checked"
        return " checked" if core.has_sensor(d, core.SENSOR_PING) else ""

    cur_profile = ""
    if d is not None and d["profile_id"]:
        row = conn.execute("SELECT code FROM profiles WHERE id=?", (d["profile_id"],)).fetchone()
        cur_profile = row["code"] if row else ""
    prof_opts = "".join(
        f'<option value="{esc(p["code"])}"{" selected" if p["code"] == cur_profile else ""}>'
        f'{esc(p["code"])} — {esc(p["title"] or "")}</option>' for p in profiles)
    # Выбор аплинков: галочки на реальных портах устройства — как просили, после того как данные уже собраны.
    # Аплинком может быть только физический порт: интерфейсы ONU (pon0/0/1:2) из списка убираем,
    # иначе в форме 180 галочек, среди которых 162 — это терминалы абонентов. Признак — наличие
    # интерфейса в таблице onus (двоеточие в имени не годится: «1:9» у D-Link — обычный порт).
    ports = ([p for p in conn.execute("SELECT if_index, if_name, if_descr, oper_status, if_type "
                                      "FROM ports WHERE device_id=?", (device_id,)).fetchall()
              # только физические порты: bridge/vlan/loopback/туннель аплинком быть не может,
              # а интерфейсы ONU (pon0/0/1:2) — это терминалы абонентов, их тут тоже не место
              if not is_onu_iface(p["if_name"])
              and core.is_physical_iface(p["if_type"], p["if_name"] or p["if_descr"])]
             if device_id else [])
    ports.sort(key=lambda p: p["if_index"])
    up_set, extra = set(), ""
    if d is not None:
        for part in str(d["uplink"] or "").replace(";", ",").split(","):
            if part.strip():
                up_set.add(part.strip())
    idx_set = {str(p["if_index"]) for p in ports}
    extra = ",".join(sorted(x for x in up_set if x not in idx_set))
    if ports:
        boxes = []
        for p in ports:
            # Подписываем порт так, как он назван на устройстве: служебный индекс у MikroTik и
            # D-Link не совпадает с номером порта, и «порт 2» вместо ether1 только путает.
            title = p["if_name"] or p["if_descr"] or f'порт {p["if_index"]}'
            # В списке галочек достаточно короткой части имени («GE-1»): полное «EPON System, GE-1»
            # занимало строку целиком, а разница видна при наведении.
            short = title.rsplit(",", 1)[-1].strip() or title
            up_now = ' <span class="small">(аплинк)</span>' if str(p["if_index"]) in up_set else ""
            boxes.append(f'<label class="upl" title="{esc(title)}">'
                         f'<input type="checkbox" name="uplink" value="{p["if_index"]}"'
                         f'{" checked" if str(p["if_index"]) in up_set else ""}> '
                         f'<span class="mono">{esc(short)}</span>{up_now}</label>')
        uplink_ui = ('<div class="uplbox">' + "".join(boxes) + '</div>'
                     )
    else:
        # У OLT портов нет и не будет (решение владельца, 14.10.2026): терминалы видны в разделе
        # «ONU», там же их PON-порт. Обещать «появятся после первого опроса» здесь нельзя —
        # человек будет ждать список, которого не случится.
        is_pon_dev = bool(conn.execute(
            "SELECT 1 FROM profiles WHERE id=? AND (kind='pon' OR code='olt')",
            (d["profile_id"],)).fetchone()) if d is not None and d["profile_id"] else False
        if is_pon_dev:
            uplink_ui = ('<div class="small">Портов у OLT нет: терминалы и их PON-порты — '
                         'в разделе «ONU» ниже. Магистральные порты можно перечислить через '
                         'запятую.</div>'
                         f'<label>Порты аплинка через запятую<br><input name="uplink" value="'
                         f'{esc(d["uplink"] if d is not None else "")}" placeholder="1,2" '
                         f'style="min-width:160px"></label>'
                         '<label>Терминалы-магистрали через запятую<br>'
                         f'<input name="onu_uplink" value="'
                         f'{esc(d["onu_uplink"] if d is not None else "")}" placeholder="5:41" '
                         'style="min-width:160px"></label>'
                         '<div class="small">За терминалом коммутатор или OLT: лимит скорости '
                         'не ставится, адреса не сохраняются. Формат — 5:41.</div>')
        else:
            uplink_ui = ('<div class="small">Портов пока нет: появятся после первого опроса. '
                         'Пока магистральные порты можно перечислить через запятую.</div>'
                         f'<label>Порты аплинка через запятую<br><input name="uplink" value="'
                         f'{esc(d["uplink"] if d is not None else "")}" placeholder="25,26" '
                         f'style="min-width:160px"></label>')
    err = f'<div class="card bad">{esc(error)}</div>' if error else ""
    # Если у устройства пусто в полях адреса, подставляем адрес из привязки к справочнику:
    # большинство коммутаторов привязано к справочнику автоматически (device_address),
    # но в карточке это ещё не сохранено — при сохранении адрес закрепится.
    cat = None
    if device_id:
        cat = conn.execute(f"""SELECT a.nasp, a.street, a.house FROM device_address da
                              JOIN addr_address a ON a.id=da.address_id
                              WHERE da.device_id=? AND da.confidence IN ('high','medium')
                              ORDER BY {CAT_ADDR_ORDER} LIMIT 1""", (device_id,)).fetchone()
    from_cat = ""
    for fld in ("nasp", "street", "house"):
        if d is not None and not (d[fld] or "") and cat and (cat[fld] or ""):
            from_cat += f'<input type="hidden" name="{fld}_cat" value="1">'
            break
    if from_cat:
        from_cat = ('<div class="small">Поля адреса подставлены из справочника биллинга по привязке '
                    'устройства. Сохрани карточку — адрес закрепится в ней.</div>')
    # списки адресов из справочника биллинга: н.п. целиком, улицы/дома — по текущему выбору
    cur_nasp = _addr_part((d["nasp"] if d is not None else "") or (cat["nasp"] if cat else "") or "")
    cur_street = _addr_part((d["street"] if d is not None else "") or (cat["street"] if cat else "") or "")
    cur_house = _addr_part((d["house"] if d is not None else "") or (cat["house"] if cat else "") or "")
    n_nasp = len(addr_nasps(conn))
    n_addr = conn.execute("SELECT COUNT(*) c FROM addr_address").fetchone()["c"]
    # Улицы и дома подсказываем только при выбранном населённом пункте (см. _datalists
    # в assets.py): иначе весь справочник адресов ехал в каждую страницу формы.
    # Поля адреса — выпадающие списки (см. addr_cascade_js: при смене н.п. список улиц
    # и домов пересобирается запросом к /addr/options).
    addr_js = addr_cascade_js()

    def _sel_opts(values, current: str) -> str:
        """Варианты выпадающего списка адреса: справочник биллинга плюс текущее значение."""
        current = _addr_part(current)
        vals = [v for v in (values or []) if _addr_part(v)]
        if current and current not in vals:
            vals = [current] + vals
        return ('<option value=""></option>' + "".join(
            f'<option value="{esc(v)}"{" selected" if v == current else ""}>{esc(v)}</option>'
            for v in vals))

    nasp_opts = _sel_opts(addr_nasps(conn), cur_nasp)
    street_opts = _sel_opts(addr_streets(conn, cur_nasp) if cur_nasp else [], cur_street)
    house_opts = _sel_opts(addr_houses(conn, cur_nasp, cur_street or None) if cur_nasp else [],
                           cur_house)
    addr_hint = ""
    if d is not None:
        _cat_addr = addr_short(d["addr_name"] if "addr_name" in d.keys() else None)
        _own_addr = " ".join(x for x in [d["nasp"], d["street"], d["house"]] if x)
        # Строку показываем только когда поля и справочник расходятся: если совпадают,
        # она просто повторяла то, что и так видно в полях.
        if _cat_addr and _own_addr and _cat_addr != _own_addr:
            addr_hint = (f'<div class="small">в справочнике биллинга: {esc(_cat_addr)}</div>')
        elif _cat_addr and not _own_addr:
            addr_hint = (f'<div class="small">по привязке к справочнику: {esc(_cat_addr)}</div>')
    title = (f"Устройство: {esc(dlabel(d))}") if d is not None else "Новое оборудование"
    # Профиль один и меняется руками: обычный профиль опроса или профиль PON (он же содержит и
    # стандартные таблицы MIB-II, и вендорские таблицы ONU). Пусто = «подбирать автоматически».
    kind_by_code = {p["code"]: (p["kind"] or "snmp") for p in
                    conn.execute("SELECT code, kind FROM profiles")}
    cur_profile = cur_profile or ""
    opts_snmp, opts_pon = [], []
    for p in profiles:
        code = p["code"]
        # В самом списке — только понятное название: код профиля (cdata_fd1108s) в списке
        # ничего не подсказывает, он уезжает в подсказку к пункту.
        opt = (f'<option value="{esc(code)}"{" selected" if code == cur_profile else ""}'
               f' title="{esc(code)}">{esc(p["title"] or code)}</option>')
        (opts_pon if kind_by_code.get(code) == "pon" else opts_snmp).append(opt)
    pon_opts = (f'<optgroup label="PON (OLT) — стандартные таблицы + таблицы ONU этого вендора">'
                f'{"".join(opts_pon)}</optgroup>') if opts_pon else ""
    prof_opts = ('<option value=""' + (' selected' if not cur_profile else '') +
                 '>подбирать автоматически</option>'
                 f'<optgroup label="Опрос по SNMP (коммутаторы, роутеры)">{"".join(opts_snmp)}</optgroup>'
                 + pon_opts)
    cur_kind = kind_by_code.get(cur_profile, "snmp")
    cur_pon_note = ""
    if cur_profile and cur_kind == "pon":
        hint = PON_FIELDS_HINT.get(cur_profile, "")
        cur_pon_note = (f'<div class="hint">профиль опроса: стандартные таблицы SNMP '
                        f'+ таблицы ONU — {esc(hint)}</div>')
    elif cur_profile:
        cur_pon_note = ('<div class="hint">подставлен автоматически</div>')
    head = (f"{esc(dlabel(d, ip=False))} "
            f'<span class="sub mono">{esc(d["ip"])}</span>') if d is not None else "Новое оборудование"
    back = (f'<a class="btn2" href="device?id={device_id}">Назад к карточке</a>' if d is not None
            else '<a class="btn2" href="devices">Список оборудования</a>')
    # Доступ к устройству (telnet/ssh/web) хранится в базе: протокол, логин, пароль.
    # «нет» в списке протоколов = доступ у устройства не заводим (логин и пароль забываются).
    cur_proto = (d["access_proto"] if d is not None and d["access_proto"] else "")
    proto_opts = ('<option value=""' + (" selected" if not cur_proto else "") +
                  '>нет</option>' + "".join(
                      f'<option value="{esc(code)}"{" selected" if code == cur_proto else ""}>'
                      f'{esc(title)}</option>' for code, title in access.PROTOS))
    has_pw = bool(d is not None and (d["access_password"] or ""))
    pw_field = ('<input type="password" name="access_password" value="" '
                + ('placeholder="задан — оставьте пустым, чтобы не менять"' if has_pw
                   else 'placeholder="если вход без пароля — оставьте пустым"')
                + ' autocomplete="new-password">')
    has_comm = bool(d is not None and (d["community"] or ""))
    comm_field = ('<input type="password" name="community" value="" autocomplete="off" '
                  + ('placeholder="задан — оставьте пустым, чтобы не менять"' if has_comm
                     else 'placeholder="строка, которой панель читает устройство"')
                  + '>')
    extra_up = (f'<label>Другие порты аплинка (если опрос их ещё не видит)<br>'
                f'<input name="uplink_extra" value="{esc(extra)}" placeholder="например Gi0/1" '
                f'style="min-width:220px"></label>' if ports else "")
    cancel = ('<button type="button" class="btn2" onclick="closeAppModal()">Отмена</button>'
              if frag else back.replace("Назад к карточке", "Отмена").replace("Список оборудования", "Отмена"))
    head_html = ("" if frag else
                 f'<div class="phead"><h2>{head}</h2><div class="row">{back}</div></div>')
    # Галочка шейпера — только у голов PON (у коммутаторов лимитов по тарифу не бывает).
    # Показываем и когда флаг уже стоит, чтобы смена профиля опроса его не сбросила.
    shaper_cb = ""
    if cur_kind == "pon" or (d is not None and d["shaper"]):
        shaper_cb = ('<label title="Ставить терминалам этой головы лимит скорости по тарифу '
                     'из биллинга. Снятая галочка — голову не трогаем.">'
                     '<input type="checkbox" name="shaper" value="1"'
                     f'{checked("shaper", default=0)}> ограничивать скорость абонентов</label>')
    return f"""{err}
{head_html}
<form method="post" action="device/save">
  <input type="hidden" name="id" value="{device_id or 0}">
  <div class="card">
    <h3 style="margin-top:0">Опрос</h3>
    <div class="grid2">
      <label>IP адрес<br><input name="ip" value="{esc(val("ip"))}" required placeholder="192.168.88.10"></label>
      <label>Строка доступа SNMP<span class="info" title="Пароль, которым панель читает устройство. На экране не показываем.">i</span><br>{comm_field}</label>
      <label>Версия SNMP<br><select name="snmp_version">
        <option value="1"{" selected" if str(val("snmp_version", 2)) == "1" else ""}>1</option>
        <option value="2"{" selected" if str(val("snmp_version", 2)) != "1" else ""}>2c</option></select></label>
      <label>Профиль опроса<br><select name="profile_code">{prof_opts}</select></label>
    </div>
    {cur_pon_note}
  </div>
  <div class="card">
    <h3 style="margin-top:0">Адрес установки</h3>
    <div class="grid2">
      <label>Населённый пункт<br><select name="nasp" id="f_nasp">{nasp_opts}</select></label>
      <label>Улица<br><select name="street" id="f_street">{street_opts}</select></label>
      <label>Дом<br><select name="house" id="f_house">{house_opts}</select></label>
      <label>Место установки<br><input name="place" value="{esc(val("place"))}" placeholder="подвал, чердак, шкаф"></label>
    </div>
    {addr_js}{from_cat}{addr_hint}
    <label style="margin-top:10px">Примечание<br><input name="note" value="{esc(val("note"))}"
      style="width:100%" placeholder="например, чей это коммутатор"></label>
  </div>
  <div class="card">
    <h3 style="margin-top:0">Магистрали</h3>
    <div class="small">Порты в сторону сети — с них адреса абонентов не храним
    <span class="info" title="За магистралью виден весь сегмент. Число адресов на порту остаётся, сами адреса в «кто подключён» не попадают.">i</span></div>
    {uplink_ui}
    {extra_up}
  </div>
  <details class="fold">
    <summary>Опрос и вход на устройство</summary>
    <div class="fold-b">
      <div class="row">
        <label><input type="checkbox" name="collect_mac" value="1"{checked("collect_mac")}> MAC-адреса</label>
        <label><input type="checkbox" name="monitor" value="1"{checked("monitor")}> следить за доступностью</label>
      </div>
      <div class="row" style="margin-top:8px">{shaper_cb}</div>
      <div class="row" style="margin-top:8px">
        <label title="Нет ответа на ping — устройство считаем офлайн, SNMP не запускаем. Снимите, если ping закрыт, а SNMP отвечает."><input type="checkbox" name="sensor_ping" value="1"{sensor_checked()}> проверять доступность пингом</label>
      </div>
      <h3>Вход на устройство</h3>
      <div class="grid2">
        <label>Протокол<br><select name="access_proto">{proto_opts}</select></label>
        <label>Логин<br><input name="access_login" value="{esc((d["access_login"] if d is not None else "") or "")}" placeholder="admin"></label>
        <label>Пароль<br>{pw_field}</label>
      </div>
      <div class="small" style="margin-top:6px">Пустой пароль — не менять; протокол «нет» — забыть вход.</div>
    </div>
  </details>
  <div class="row" style="margin:12px 0">
    <button>Сохранить</button>
    {cancel}
  </div>
</form>"""


def client_card_html(conn, params_id: int | None = None, account_id: int | None = None,
                     mac: str | None = None, customer_id: int | None = None,
                     ls: str | None = None,
                     show_transit: bool = False, title_out: list | None = None) -> str:
    out = []
    loaded = client_card.load_client_card(
        conn, params_id=params_id, account_id=account_id,
        customer_id=customer_id, ls=ls, mac=mac)
    customer_id = loaded.customer_id
    client = loaded.client
    sub = loaded.subscriber
    use_mac = loaded.mac
    use_ip = loaded.ip

    if not client and sub is None and not use_mac and not use_ip:
        return ('<div class="card bad">Абонент не найден: укажите лицевой счёт, MAC или IP '
                '(или откройте карточку ссылкой из биллинга).</div>')

    out.append('<div class="card ident">')
    if client or sub:
        name = (sub["name"] if sub and sub["name"] else (client["name"] if client else None)) or "—"
        ls_val = (sub["ls"] if sub else None) or (client["ls"] if client else None)
        if title_out is not None:
            title_out.append((name if name != "—" else "Абонент")
                             + (f' · ЛС {ls_val}' if ls_val else ""))
        address = (sub["address"] if sub else None) or (client["address"] if client else None)
        phone = (sub["phone"] if sub else None) or (client["phone"] if client else None)
        tariff = (sub["tariff"] if sub else None) or (client["tariff"] if client else None)
        status = tidy_status((sub["status"] if sub else None) or (client["status"] if client else None) or "")
        # Состояния — короткими метками. Остальное — полями с подписью: чипсы в одну
        # строку смешивали лицевой счёт, MAC и адрес, и шапка читалась как каша.
        chips = []
        if use_mac:
            _key = use_mac.upper()
            seen_map = core.mac_last_seen(conn, [use_mac])
            now_set = core.mac_seen_now(conn, [use_mac])
            st_when = seen_map.get(_key) or ""
            if _key in now_set:
                st_text, st_cls = ("на связи", "chip ok")
            elif st_when:
                st_text, st_cls = (f"MAC не виден · {fmt_dt(st_when)}", "chip bad")
            else:
                st_text, st_cls = ("MAC не виден", "chip bad")
            chips.append(f'<span class="{st_cls}"'
                         + (f' title="последний раз видели {esc(fmt_dt(st_when))}"' if st_when else "")
                         + f'>{esc(st_text)}</span>')
        if status:
            st_cls = "ok" if status.strip().lower().startswith(("актив", "работ", "подключ")) else "warn"
            chips.append(f'<span class="chip {st_cls}">{esc(status)}</span>')
        facts = []

        def _fact(lab: str, val: str, *, wide: bool = False, mono: bool = False) -> None:
            if not val:
                return
            cls = "f" + (" wide" if wide else "")
            val_cls = "val mono" if mono else "val"
            facts.append(f'<div class="{cls}"><div class="lab">{esc(lab)}</div>'
                         f'<div class="{val_cls}">{val}</div></div>')

        _fact("ЛС", esc(ls_val or ""))
        _fact("Тариф", esc(tariff or ""))
        _fact("Телефон", phone_html(phone) if phone else "")
        _fact("MAC", esc(use_mac), mono=True)
        _fact("IP", esc(use_ip), mono=True)
        _addr = addr_clean_text(address) or (address or "")
        facts_html = f'<div class="facts">{"".join(facts)}</div>' if facts else ""
        when = (sub["synced_at"] if sub else None) or (client["synced_at"] if client else None)
        # Свежесть биллинга — в подсказке к имени: отдельной строкой «данные биллинга обновлены»
        # это читалось как предупреждение, хотя это просто расписание синхронизации.
        _name_tip = (f' title="данные биллинга обновлены {esc(fmt_dt(when))}"' if when else "")
        _addr_line = (f'<div class="sub">{esc(_addr)}</div>' if _addr else "")
        out.append('<div class="phead"><div>'
                   f'<div class="big"{_name_tip}>{esc(name)}</div>'
                   f'<div class="chips pri" style="margin-top:8px">{"".join(chips)}</div>'
                   f'{_addr_line}'
                   f'</div>')
        if use_mac:
            cid_field = customer_id or (sub["customer_id"] if sub else "") or ""
            aid_field = account_id or (client["account_id"] if client else "") or ""
            out.append(
                '<form method="post" action="client/refresh" class="row" style="margin:0">'
                f'<input type="hidden" name="mac" value="{esc(use_mac)}">'
                f'<input type="hidden" name="params_id" value="{params_id or ""}">'
                f'<input type="hidden" name="customer_id" value="{cid_field}">'
                f'<input type="hidden" name="account_id" value="{aid_field}">'
                '<button class="btn2" title="Опросить коммутатор и OLT, где виден абонент: '
                'свежие порт, MAC, оптический уровень и состояние ONU">Обновить с оборудования</button></form>')
        out.append('</div>')
        out.append(facts_html)

        if not client:
            out.append('<div class="small">В биллинге нет услуги с этим MAC: возможно, она отключена '
                       'или MAC сменился.</div>')
    else:
        dev = reg.find_by_mac(conn, use_mac or "") if use_mac else None
        if dev:
            # У устройства из справочника адрес известен нам, а не биллингу: без него в блоке
            # диагностики нечего было бы опрашивать (ping, ARP, скорость — всё по адресу).
            use_ip = dev["ip"] or use_ip
            # MAC принадлежит нашему устройству из справочника — показываем само устройство
            addr_parts = [x for x in (dev["nasp"], dev["street"], dev["house"], dev["place"]) if x]
            bits = " · ".join(x for x in (dev["kind"] or "устройство", dev["ip"] or "",
                                          dev["model"] or "", ", ".join(addr_parts)) if x)
            seen = core.mac_last_seen(conn, [dev["mac"]])
            state_text, state_cls = core.device_state(seen.get((dev["mac"] or "").upper()),
                                                     dev["mac"])
            out.append(f'<div class="big">{esc(dev["name"] or dev["model"] or dev["ip"] or "устройство")}</div>')
            out.append(f'<div class="small">{esc(bits)} '
                       f'<a href="asset/edit?id={dev["id"]}">изменить в справочнике</a></div>')
            out.append(f'<div class="row"><span class="{state_cls}">{esc(state_text)}</span>'
                       f'<span class="small mono">{esc(dev["mac"] or "")}</span></div>')
        else:
            out.append(f'<div class="big mono">{esc(use_mac or use_ip)}</div>')
            out.append('<div class="small">абонент с таким MAC/ЛС в биллинге не найден — '
                       'показаны только данные оборудования</div>')

    out.append("</div>")

    # оборудование и порт
    locs = mac_locations(conn, use_mac) if use_mac else []
    from_history = False
    if use_mac and not locs:
        # Сейчас адрес не виден нигде: порт погашен или оборудование абонента выключено. Место
        # всё равно показываем — по истории наблюдений и тем же видом, что и обычное: видно, где
        # абонент был подключён и в каком состоянии порт и терминал сейчас (владелец, 10.12.2026).
        last = mac_last_known(conn, use_mac)
        if last:
            locs = [last]
            from_history = True
    if locs:
        # MAC не может быть подключён сразу в нескольких местах одного сегмента. Если он виден
        # где-то ещё — значит, там не помечен аплинк; такие места показываем отдельно и предлагаем
        # пометить одной кнопкой. «Транзита» в интерфейсе больше нет: либо точка подключения,
        # либо ошибка в пометке портов.
        good, suspect = split_places(locs)
        good_ids = {id(r) for r in good}
        terminal = [r for r in locs if access_kind(r) == "terminal"]
        behind = [r for r in locs if access_kind(r) == "behind"]
        # «Через магистраль» — это не ошибка пометки, а честный ответ «точка подключения не
        # найдена»: такие строки показываются отдельной плашкой ниже. Если считать их ошибкой,
        # абонент, видимый только за магистралями, получал тревогу «MAC виден в 6 местах —
        # так быть не должно» и список портов, которые на самом деле помечены магистралью.
        suspect = [r for r in suspect if access_kind(r) not in ("terminal", "behind")]
        shown = list(good)
        link_q = urllib.parse.urlencode({k: v for k, v in (("params_id", params_id), ("customer_id", customer_id),
                                                           ("account_id", account_id), ("ls", ls or ""),
                                                           ("mac", use_mac or "")) if v})
        out.append("<h2>Где подключён</h2>")
        # Уже помеченный аплинк в таблицу не кладём: это не точка подключения.
        # Непомеченный (много адресов на порту) — одна строка с кнопкой, не вторая строка таблицы.
        forgotten = [r for r in suspect if access_kind(r) == "many"]
        if forgotten:
            rows_html = []
            for r in forgotten[:8]:
                port = core.port_title(r["if_name"], r["if_descr"], r["if_index"])
                if port.startswith("индекс "):
                    port = "порт " + port.split()[-1]
                else:
                    port = "порт " + port
                rows_html.append(
                    f'<div class="fixline"><span>{esc(dlabel(r))} · '
                    f'<span class="mono">{esc(port)}</span> · '
                    f'{r["port_macs"] or 0} адресов</span>'
                    f'<form method="post" action="port/save">'
                    f'<input type="hidden" name="device_id" value="{r["device_id"]}">'
                    f'<input type="hidden" name="if_index" value="{r["if_index"]}">'
                    f'<input type="hidden" name="if_alias" value="{esc(r["if_alias"] or "")}">'
                    f'<input type="hidden" name="usage" value="uplink">'
                    f'<button class="btn2">пометить аплинком</button></form></div>')
            out.append('<div class="card bad">Не помечен аплинк'
                       + "".join(rows_html) + '</div>')
        if behind:  # записи «через магистраль» больше не создаются, ветка на случай старых данных
            out.append('<div class="card warn">Точка подключения не найдена: MAC виден только '
                       'за магистралью — обычно это абонент за неуправляемым устройством.</div>')
        elif not good:
            out.append('<div class="card warn">Точка подключения не найдена: MAC абонента не виден '
                       'ни на одном порту доступа. Адреса с магистральных портов мы не снимаем, '
                       'так что обычно это абонент за неуправляемым устройством (свой роутер, точка '
                       'доступа, коммутатор) — тогда смотрим DHCP и трафик на сервере доступа.</div>')
        # Столбцы появляются по факту, а не всегда. «Терминал» — слово для OLT: у медного порта
        # коммутатора столбцов ONU/RX/TX/Терминал быть не должно, там нужен один ответ —
        # оптический порт или медный. Тип пишем прямо, уровни показываем только у оптики
        # (модуль в порту или ONU на OLT), данные ONU — в строке порта и в подсказке.
        prepared = []
        for r in shown:
            if access_kind(r) == "behind":
                mark = '<span class="small">через магистраль</span>'
            elif id(r) not in good_ids:
                mark = '<span class="warn">не помечен аплинк</span>'
            elif access_kind(r) == "pon":
                # Порт уже называется pon0/0/2:24. Метка «оптический терминал» под ним ничего не добавляет.
                mark = ""
            else:
                # Модель устройства уже говорит, что это коммутатор. Отдельная метка
                # в каждой строке только занимала место под портом.
                mark = ""
            # Место из истории наблюдений — обычная строка: отличие одно, «не в сети» и время
            # последнего наблюдения (владелец, 13.10.2026).
            hist = ""
            if from_history:
                hist = ('<div title="место показано по истории наблюдений: порт выключен либо '
                        'оборудование абонента не работает">' + not_seen_html(r["last_seen"])
                        + "</div>")
            # У ONU-строки порта в ports нет: подпись «индекс 4718593» ничего не говорила.
            # Показываем порт OLT, а индекс и номер терминала — в подсказке.
            is_onu = bool(r["onu_mac"] or r["onu_no"] or r["onu_serial"])
            if is_onu and r["onu_port"]:
                # Номер терминала — в своём столбце. В «Порт» остаётся только порт OLT,
                # иначе «GE-1:2» и «ONU 2» повторяют одно и то же.
                port = str(r["onu_port"])
            else:
                port = core.port_title(r["if_name"], r["if_descr"], r["if_index"])
            if is_onu:
                # Состояние терминала понятнее, чем прочерк: у порта OLT своего oper_status нет
                label = core.onu_status_text(r["onu_status"], r["pcode"])
                if label:
                    cls = "ok" if core.onu_status_ok(r["onu_status"], r["pcode"]) else "warn"
                    state = f'<span class="{cls}">{esc(label)}</span>'
                else:
                    state = "—"
            else:
                state = ('<span class="ok">линк есть</span>' if r["oper_status"] == 1
                         else ('<span class="bad">линка нет</span>' if r["oper_status"] == 2 else "—"))
                # Скорость, VLAN и ошибки — одна строка под линком: это то, что спрашивают
                # после «порт жив?». Отдельные столбцы разъезжали карточку.
                _bits = []
                if r["oper_status"] == 1 and r["speed_mbps"]:
                    _bits.append(f"{r['speed_mbps']} Мбит/с")
                _vlan = _vlan_text(r["vlan"])
                if _vlan:
                    _bits.append(f"VLAN {_vlan}")
                _ein, _eout = r["in_errors"] or 0, r["out_errors"] or 0
                _bits.append(f"ошибки {_ein}/{_eout}" if (_ein or _eout) else "ошибок нет")
                state = (f'<span class="nowrap">{state}'
                         f' <span class="small">{esc(" · ".join(_bits))}</span></span>')
            errs = (r["in_errors"] or 0) + (r["out_errors"] or 0)
            port_tip = f"порт: {port} · индекс {r['if_index']}"
            if is_onu and r["onu_no"]:
                port_tip = f"PON-порт {r['onu_port'] or '?'} · ONU {r['onu_no']} · служебный индекс {r['if_index']}"
            if r["if_alias"]:
                port_tip += f" · подпись: {r['if_alias']}"
            port_tip += f" · MAC на порту: {r['port_macs'] or 0}"
            port_tip += f" · ошибки вх/исх: {r['in_errors'] or 0}/{r['out_errors'] or 0}"
            if r["usage"]:
                port_tip += f" · тип порта: {r['usage']}"
            if r["onu_mac"] or r["onu_no"] or r["onu_serial"]:
                # Место ONU человеческим языком: порт и номер терминала. Служебный индекс —
                # в подсказке: он нужен только в консоли OLT.
                onu_tip = (f"ONU {r['onu_no']}" if r["onu_no"] else "PON")
                if r["onu_port"]:
                    onu_tip += f" на порту {r['onu_port']}"
                onu_tip += f" · служебный индекс {r['if_index']}"
                if r["onu_mac"]:
                    onu_tip += f" · MAC терминала {r['onu_mac']}"
                st = core.onu_status_text(r["onu_status"], r["pcode"])
                if st:
                    onu_tip += f" · состояние: {st}"
            # Тип порта: PON — только там, где абонент найден на терминале OLT. У обычного
            # коммутатора пишем медь или оптика: это то, что спрашивает поддержка.
            media = ""
            levels = ""
            # Номер терминала и измерения — разные вопросы. Номер остаётся в «Терминале»,
            # приём, расстояние и кабель идут своими столбцами: в одной ячейке они слипались.
            term_cell = ""
            rx_cell = dist_cell = cable_cell = up_cell = down_cell = ""
            if is_onu:
                media = '<span title="абонент найден на терминале OLT (ONU)">PON</span>'
                _name = f'ONU {r["onu_no"]}' if r["onu_no"] else "ONU"
                if r["onu_index"]:
                    _name = (f'<a class="portlink" href="port?device={r["device_id"]}'
                             f'&amp;onu={r["onu_index"]}" title="открыть терминал: адреса за ним, '
                             f'состояние, оптика, VLAN">{esc(_name)}</a>')
                else:
                    _name = esc(_name)
                term_cell = f'<div class="term-id">{_name}</div>'
                _ser = r["onu_serial"] or r["onu_mac"] or ""
                if _ser:
                    term_cell += f'<div class="small mono">{esc(_ser)}</div>'
                _term_up = core.onu_status_ok(r["onu_status"], r["pcode"])
                if r["rx_power"]:
                    _tip = "уровень приёма терминала с OLT, дБм"
                    if r["tx_power"]:
                        _tip += f" · передача TX {r['tx_power']} дБм"
                    rx_cell = (f'<span class="mono nowrap" title="{esc(_tip)}">'
                               f'{dbm_html(r["rx_power"])} дБм</span>')
                if r["distance_m"]:
                    dist_cell = f'<span class="nowrap">{r["distance_m"]} м</span>'
                if r["onu_uptime"]:
                    up_cell = esc(fmt_uptime(r["onu_uptime"]))
                if r["copper_status"] is not None:
                    if r["copper_status"] == 1:
                        _cable = "есть" + (f' · {esc(r["copper_speed"])}' if r["copper_speed"] else "")
                        cable_cell = f'<span class="ok nowrap">{_cable}</span>'
                    else:
                        cable_cell = '<span class="warn">нет</span>'
                if not _term_up and r["last_down"]:
                    _when = fmt_dt(r["last_down_at"]) if r["last_down_at"] else ""
                    down_cell = esc(r["last_down"]) + (esc(" · " + _when) if _when else "")
            else:
                media = esc(r["media"] or "") if r["media"] else ""
                lv_txt = optic_levels_html({"tx_dbm": r["tx_dbm"], "rx_dbm": r["rx_dbm"]})
                if lv_txt:
                    note = core.port_media_note({"tx_dbm": r["tx_dbm"], "rx_dbm": r["rx_dbm"],
                                                 "module": r["optic"]},
                                                r["if_name"], r["if_descr"])
                    levels = f'<span class="mono" title="{esc(note)}">{lv_txt}</span>'
            if not media and not is_onu:
                media = '<span class="small" title="тип порта устройство не сообщает">—</span>'
            first = r["first_seen"]
            _media_note = "" if is_onu else (r["media"] or "")
            prepared.append({
                "mark": mark,
                "hist": hist,
                # Название устройства и порт — одной ячейкой, адрес устройства — в подсказке:
                # отдельный столбец «Порт» и строка с IP занимали место, а не помогали.
                "device": (f'<a href="device?id={r["device_id"]}" '
                           f'title="{esc(dlabel(r))} · {esc(r["device_ip"])}">'
                           f'{esc(dlabel(r, ip=False))}</a>'),
                "device_ip": r["device_ip"],
                # Порт открывается тем же модальным окном, что и в остальных местах.
                "port_link": port_link_html(
                    r["device_id"], r["if_index"], port or "", port_tip,
                    r["onu_index"] if "onu_index" in r.keys() else None, r["onu_no"]),
                "media_note": _media_note,
                "media": media,
                "levels": levels,
                "term": term_cell,
                "rx": rx_cell,
                "dist": dist_cell,
                "cable": cable_cell,
                "uptime": up_cell,
                "down": down_cell,
                "state": state,
                "errs": errs,
                "err_in": r["in_errors"] or 0,
                "err_out": r["out_errors"] or 0,
                "seen": (f'<span class="nowrap">'
                         f'{seen_cell(r["last_seen"], "первая запись: " + str(first or "—"))}</span>'),
            })
        # Пустые столбцы не печатаем: у медного сегмента не будет ни «Типа», ни «Уровней».
        # Если точки подключения нет, таблицу не рисуем: выше уже есть плашка.
        if prepared:
            has_levels = any(x["levels"] for x in prepared)
            has_term = any(x["term"] for x in prepared)
            # Измерения терминала — столбцы с подписью в шапке. В ячейке «Состояние»
            # остаётся только «в работе» / «линк есть», иначе цифры слипаются с подписью.
            measure_cols = [
                ("rx", "Приём", "уровень приёма терминала с OLT"),
                ("dist", "Расстояние", "от OLT до терминала"),
                ("cable", "Кабель", "линк медного порта терминала у абонента"),
                ("uptime", "Работает", "сколько терминал не перезагружался"),
                ("down", "Отключение", "причина, по которой терминал не в работе"),
            ]
            measure_cols = [c for c in measure_cols if any(x[c[0]] for x in prepared)]
            head_cells = [("Устройство", ""), ("Порт", "")]
            if has_levels:
                head_cells.append(("Уровни", "оптический уровень порта"))
            if has_term:
                head_cells.append(("Терминал", "номер терминала на порту OLT"))
            head_cells.append(("Состояние", ""))
            head_cells += [(c[1], c[2]) for c in measure_cols]
            out.append("<table><tr>" + "".join(
                f'<th title="{esc(tip)}">{esc(h)}</th>' if tip else f"<th>{esc(h)}</th>"
                for h, tip in head_cells) + "</tr>")
        for x in prepared:
            # Устройство и порт — двумя строками: «HPE V1910 GigabitEthernet1/0/2» слипалось
            # в одно нечитаемое имя.
            _port = x["port_link"]
            if x["media_note"]:
                _port += f' <span class="small">{esc(x["media_note"])}</span>'
            _dev = x["device"]
            if x["mark"]:
                _dev += f'<div class="small">{x["mark"]}</div>'
            if x["hist"]:
                _dev += x["hist"]
            cells = [_dev, f'<span class="mono">{_port}</span>']
            if has_levels:
                cells.append(x["levels"])
            if has_term:
                # «Терминал» — текст в несколько строк: переносим по словам,
                # иначе ячейка растягивает таблицу шире полосы.
                cells.append(f'<div class="freetxt">{x["term"] or "—"}</div>')
            _st = x["state"]
            # У коммутатора ошибки уже в строке под линком. У терминала отдельной строки
            # скорости нет — ошибки порта OLT оставляем под состоянием.
            if x["errs"] and "ошибок нет" not in x["state"] and "ошибки " not in x["state"]:
                _st += (f'<div class="small bad" title="ошибки приёма / передачи">'
                        f'{x["err_in"]} / {x["err_out"]}</div>')
            cells += [_st]
            cells += [x[key] for key, _title, _tip in measure_cols]
            out.append("<tr>" + "".join(f"<td>{c}</td>" for c in cells) + "</tr>")
        if prepared:
            out.append("</table>")
        if terminal:
            who = ", ".join(f'{esc(dlabel(r))}' for r in terminal[:5])
            out.append(f'<div class="small">Ещё этот MAC виден как терминальный адрес (сам мост) '
                       f'на: {who} — это не порт абонента.</div>')

    elif use_mac:
        # Место известно по истории — выше уже «Где подключён» с портом и «не в сети», добавлять
        # нечего. Иначе — честное «не нашли».
        if not mac_last_known(conn, use_mac):
            out.append(f'<div class="card warn">MAC <span class="mono">{esc(use_mac)}</span> '
                       f'на абонентских портах не найден. Проверьте DHCP и ping ниже — точку '
                       f'подключения подскажет сервер доступа.</div>')

    # Диагностика сразу под таблицей: поддержка увидела, где абонент, и тут же проверяет связь.
    # Данные сервера доступа нигде не сохраняются — всё считается в момент нажатия.
    if use_mac or use_ip:
        out.append("<h2>Диагностика</h2>")
        out.append(diag_widget_html(use_mac or "", use_ip or "",
                                    bras_places(conn, use_mac or "", use_ip or ""),
                                    show_head=False))

    # История мест: где MAC видели раньше. Показываем, только если мест больше одного.
    if use_mac:
        _hist = conn.execute(
            """SELECT h.if_index, h.last_seen, h.vlan, d.model, d.name, d.ip,
                      p.if_name, p.if_descr
                 FROM mac_history h
                 LEFT JOIN devices d ON d.id=h.device_id
                 LEFT JOIN ports p ON p.device_id=h.device_id AND p.if_index=h.if_index
                WHERE UPPER(h.mac)=UPPER(?)
                ORDER BY h.last_seen DESC LIMIT 6""", (use_mac,)).fetchall()
        if len(_hist) > 1:
            out.append("<h2>История</h2>")
            out.append("<table><tr><th>Время</th><th>Устройство</th><th>Порт</th>"
                       "<th>VLAN</th></tr>")
            for h in _hist:
                _dev = h["model"] or h["name"] or h["ip"] or "—"
                _port = ((core.port_title(h["if_name"], h["if_descr"], h["if_index"])
                          or f'порт {h["if_index"]}') if h["if_index"] else "—")
                out.append(f'<tr><td class="small nowrap">{esc(fmt_dt(h["last_seen"]))}</td>'
                           f'<td>{esc(_dev)}</td><td class="mono">{esc(_port)}</td>'
                           f'<td class="mono">{esc(_vlan_text(h["vlan"])) or "—"}</td></tr>')
            out.append("</table>")

    return "\n".join(out)


def _addr_part(v: str) -> str:
    """Кусок адреса для шапки: служебные значения справочника — не адрес.

    «Без улицы», «Без дома», «номер дома» Феликс отдаёт вместо пустого поля; в шапке они
    читаются как настоящий адрес («КП Лубенская долина, Без дома»).
    """
    text = (v or "").strip()
    return "" if text.lower().startswith("без ") or text.lower() == "номер дома" else text


def _vlan_text(v) -> str:
    """VLAN для показа: 0 — это «без метки», а не значение ноль."""
    if v is None or str(v).strip() in ("", "0"):
        return ""
    return str(v)


SEEN_FRESH_MIN = 10       # свежее — зелёный: сбор MAC идёт каждые 5 минут
SEEN_OLD_HOURS = 1        # старше часа — жёлтый
SEEN_STALE_HOURS = 12     # старше 12 часов — красный


def seen_age_minutes(value) -> float | None:
    """Сколько минут назад запись обновлялась (в базе — местное время машины)."""
    text = str(value or "")
    if len(text) < 19:
        return None
    try:
        dt = datetime.datetime.strptime(text[:19], "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None
    return (datetime.datetime.now() - dt).total_seconds() / 60.0


def not_seen_html(value) -> str:
    """Время последнего наблюдения для адреса, которого сейчас нет на порту.

    Владелец (14.12.2026): подпись «MAC не виден» убрать, само время выделить
    красной плашкой — по ней и видно, что адрес пропал и когда его видели.
    """
    when = fmt_dt(value)
    title = "MAC абонента сейчас на порту не виден; время — когда его видели в последний раз"
    if not when:
        return f'<span class="bad" title="{title}">—</span>'
    return f'<span class="bad" title="{esc(title)}">{esc(when)}</span>'


def seen_cell(value, note: str = "", fresh_reason: str = "") -> str:
    """Дата «Видели»/«Последний раз» с подсветкой по свежести — тем же приёмом, что уровни.

    Свежая запись (до 10 минут) зелёная, старше часа — жёлтая, старше 12 часов или запись
    отсутствует — красная. Значение остаётся датой, а подсветка отвечает на другой вопрос:
    «можно ли верить, что устройство на связи прямо сейчас».

    `fresh_reason` — почему свежесть не подтверждается (например, терминал не в работе).
    Тогда зелёного не будет: OLT продолжает отдавать MAC выключенного терминала в своей
    таблице, и дата обновляется, хотя связи нет.
    """
    text = str(value or "")
    age = seen_age_minutes(text)
    if age is None:
        return '<span class="lvl bad" title="ни разу не видели">не видели</span>'
    mins = max(0, int(age))
    if mins < 60:
        ago = f"{mins} мин назад"
    elif mins < 1440:
        ago = f"{mins // 60} ч назад"
    else:
        ago = f"{mins // 1440} дн назад"
    if mins <= SEEN_FRESH_MIN and not fresh_reason:
        cls = "ok"
    elif mins < SEEN_STALE_HOURS * 60:
        # Свежесть не подтверждена (терминал не в работе) — зелёного нет, но и красный
        # рано: дата честная, просто связи за ней нет.
        cls = "warn" if (fresh_reason or mins > SEEN_OLD_HOURS * 60) else ""
    else:
        cls = "bad"
    title = " · ".join(x for x in (f"видели {ago}", fresh_reason, note) if x)
    # Дата остаётся датой: свежесть показываем цветом текста, а не плашкой —
    # плашка читается как состояние устройства и красит половину столбца.
    return (f'<span class="seen {cls} nowrap" title="{esc(title)}">'
            f'{esc(fmt_dt(text, with_time=True))}</span>')


def _sect(title: str, chips) -> str:
    """Раздел карточки: подпись раздела и строка плашек.

    Владелец: карточка должна читаться по группам — оборудование, терминал, порт, адреса,
    а не сплошняком плашек вперемешку.
    """
    chips = [c for c in chips if c]
    if not chips:
        return ""
    return (f'<h2>{esc(title)}</h2>'
            f'<div class="chips" style="margin:2px 0 6px">{"".join(chips)}</div>')


def _dev_head_html(d, place: str = "", title: str | None = None) -> str:
    """Шапка полной карточки порта и терминала: само оборудование.

    В окне поверх страницы эту шапку не рисуем: имя и адрес уже в заголовке окна,
    иначе коммутатор повторяется дважды.
    """
    name = title or d["model"] or d["name"] or d["ip"]
    sub = d["name"] if (d["name"] and d["name"] != name) else ""
    _st = (d["status"] or "unknown") if "status" in d.keys() else "unknown"
    st_text = STATUS_SHORT.get(_st, status_short(d["status"], d["last_error"]))
    st_cls = "ok" if _st == "ok" else ("warn" if _st in ("auth", "unknown") else "bad")
    chips = [f'<span class="chip {st_cls}"><span class="k">SNMP</span>{esc(st_text)}</span>',
             f'<span class="chip mono"><span class="k">Адрес</span>{esc(d["ip"])}</span>']
    if d["last_ok"]:
        chips.append(f'<span class="chip" title="{esc("последний удачный опрос: " + str(d["last_ok"]))}">'
                     f'<span class="k">Опрос</span>{esc(fmt_dt(d["last_ok"]))}</span>')
    if place:
        chips.append(f'<span class="chip" title="место установки"><span class="k">Место</span>'
                     f'{esc(place)}</span>')
    return ('<div class="phead"><div>'
            f'<div class="big"><a href="device?id={d["id"]}" style="color:inherit">{esc(name)}</a></div>'
            + (f'<div class="small">{esc(sub)}</div>' if sub else "") +
            '</div>'
            f'<div class="row"><a class="btn2" href="device?id={d["id"]}">к устройству</a></div></div>'
            f'<div class="chips" style="margin:8px 0 2px">{"".join(chips)}</div>')


def _mac_table_html(rows, cl_by_mac, p, term_header: str = "Тип",
                    show_terminal: bool = True, device_id: int | None = None,
                    pcode: str | None = None, show_media: bool = True,
                    seen_reason: str = "", show_first: bool = True,
                    offline_macs: set | None = None) -> str:
    """Таблица адресов на порту: одна и та же для порта коммутатора и для PON-терминала.

    `show_terminal=True` — в столбце показывать терминал (ONU) для строк, попавших
    на индекс ONU; `False` — всегда тип порта (оптика/медь), так открывается сам терминал.
    """
    out = []
    # Столбец «Терминал» назывался так и у медного порта коммутатора — отсюда путаница.
    # Теперь это «Тип»: для обычного порта — оптика или медь, для порта OLT — сам терминал.
    _pmedia = (p["media"] if p and p["media"] else "")
    # Столбец про тип/терминал у самого терминала бессмыслен: все адреса — за ним же.
    # У порта коммутатора тип порта в каждой строке тоже лишний: он один на весь порт и уже
    # написан в чипах сверху (владелец: «не перенасыщать интерфейс лишним текстом»).
    _type_col = show_terminal or (p is not None and show_media)
    _type_th = (f'<th title="оптический порт или медный; на OLT — терминал за этим портом">'
                f'{esc(term_header)}</th>') if _type_col else ""
    # Владелец: «Абонент» -> «Объект» (там не только абоненты: камеры и другие устройства
    # сети), затем «Имя» — номер договора и имя клиента одной строкой. Тип объекта
    # переехал из столбца «Кто это» в «Объект», своего столбца у него больше нет.
    _first_th = ('<th title="когда этот адрес впервые появился на порту">Первый раз</th>'
                 if show_first else "")
    out.append('<table><tr><th>MAC</th>'
               '<th title="что это: абонент, камера, устройство сети">Объект</th>' + _type_th +
               '<th title="номер договора и имя клиента">Имя</th>'
               '<th>VLAN</th><th title="когда устройство видело этот адрес в последний раз">'
               'Видели</th>' + _first_th + '</tr>')
    for r in rows:
        mac = r["mac"] or ""
        cl = cl_by_mac.get(mac.upper())
        addr = ""
        if cl:
            link = (f'client?params_id={cl["params_id"]}' if cl["params_id"]
                    else f'client?mac={urllib.parse.quote(mac)}')
            addr = addr_clean_text(cl["who_address"])
            if _is_asset(cl):
                # У устройства сети договора нет: в «Имени» его название, а IP и место
                # установки — в подсказке к названию.
                info = " · ".join(x for x in (cl["asset_kind"], cl["asset_ip"], addr) if x)
                who = (f'<a href="{link}" title="{esc(info)}">'
                       f'{esc(cl["who_name"] or mac)}</a>')
            else:
                # Номер договора и имя клиента — одной строкой, адрес строкой ниже.
                txt = " ".join(x for x in (cl["who_ls"], cl["who_name"]) if x) or mac
                who = f'<a href="{link}"><b>{esc(txt)}</b></a>'
                if addr:
                    who += f'<div class="small" title="{esc(cl["who_address"])}">{esc(addr)}</div>'
        else:
            who = ('<span class="small" title="адрес не найден ни в биллинге, ни в '
                   'справочнике устройств">без владельца</span>')
        onu_row = show_terminal and bool(r["serial"] or r["onu_no"] or r["onu_index"])
        if onu_row:
            # На OLT в этой строке действительно терминал — это единственное место, где слово уместно.
            label = r["serial"] or r["onu_mac"] or f'#{r["onu_index"]}'
            # Состояние терминала расшифровываем по профилю устройства: без него вместо
            # «выключен» в таблице было «код 2 (как отдаёт OLT)».
            st = core.onu_status_text(r["onu_status"], pcode) if r["onu_status"] is not None else ""
            # Из строки порта можно открыть сам терминал: там видны адреса именно за ним.
            if device_id:
                term = (f'<a class="portlink mono" href="port?device={device_id}&amp;onu={r["onu_index"]}"'
                        f' title="открыть терминал: адреса за ним">{esc(label)}</a>')
            else:
                term = f'<span class="mono">{esc(label)}</span>'
            if st:
                cls = "ok" if core.onu_status_ok(r["onu_status"], pcode) else "warn"
                term += f' <span class="{cls}">{esc(st)}</span>'
        else:
            # У коммутатора пишем тип порта: поддержке нужно знать, оптика это или медь.
            _note = core.port_media_note(
                {"tx_dbm": p["tx_dbm"] if p else None, "rx_dbm": p["rx_dbm"] if p else None,
                 "module": p["optic"] if p else None},
                p["if_name"] if p else None, p["if_descr"] if p else None)
            term = (f'<span title="{esc(_note)}">{esc(_pmedia or "—")}</span>'
                    if _pmedia else '<span class="small">—</span>')
        why = _owner_kind(cl)
        _type_td = f'<td>{term}</td>' if _type_col else ""
        _first_td = (f'<td class="small">{esc(fmt_dt(r["first_seen"]))}</td>' if show_first else "")
        out.append(f'<tr><td class="mono"><a href="client?mac={urllib.parse.quote(mac)}">{esc(mac)}</a></td>'
                   f'<td class="small">{why}</td>' + _type_td + f'<td>{who}</td>' 
                   f'<td class="mono">{esc(_vlan_text(r["vlan"])) or "—"}</td>'
                   f'<td class="small">'
                   + (not_seen_html(r["last_seen"]) if (offline_macs and mac.upper() in offline_macs)
                      else seen_cell(r["last_seen"], fresh_reason=seen_reason))
                   + '</td>' + _first_td + '</tr>')
    out.append("</table>")
    return "\n".join(out)


def device_macs_rows(conn, device_id: int, limit: int = 300):
    """Все адреса, видимые за устройством: одна строка на устройство, а не на порт.

    Возвращает (строки, всего адресов). Владелец попросил такой же разбор, как «ONU на этом
    OLT» у PON-устройств: один перечень «порт → адрес → что это → имя», чтобы по коммутатору
    было видно весь парк за ним, а не только через открытие каждого порта.

    Адрес может быть виден на нескольких портах (успел переехать, или его видно через
    промежуточный коммутатор). В списке он один — на том порту, где его видели последним,
    а число портов уходит в подсказку к строке.
    """
    rows = conn.execute(
        """SELECT mac, if_index, vlan, first_seen, last_seen, ports FROM (
             SELECT m.mac, m.if_index, m.vlan, m.first_seen, m.last_seen,
                    COUNT(*) OVER (PARTITION BY m.mac) AS ports,
                    ROW_NUMBER() OVER (PARTITION BY m.mac ORDER BY m.last_seen DESC) AS rn
               FROM mac_seen m
              WHERE m.device_id=? AND COALESCE(m.behind_trunk, 0)=0 AND m.if_index!=?)
            WHERE rn=1
            ORDER BY if_index, mac
            LIMIT ?""",
        (device_id, core.TERMINAL_PORT, limit)).fetchall()
    total = conn.execute(
        """SELECT COUNT(DISTINCT m.mac) FROM mac_seen m
            WHERE m.device_id=? AND COALESCE(m.behind_trunk, 0)=0 AND m.if_index!=?""",
        (device_id, core.TERMINAL_PORT)).fetchone()[0]
    return rows, total


def _onu_compact_table_html(device_id: int, onus: list, pcode: str) -> str:
    """Терминалы одного PON-порта: то, что нужно после жалобы, без колонки самого порта.

    На карточке OLT порт уже выбран. Здесь — номер, серийник, связь, оптика, кто за ним.
    «Связь» и повтор порта не дублируем: состояние и так в столбце, порт — в шапке окна.
    """
    if not onus:
        return ""
    alive = sum(1 for o in onus if core.onu_status_ok(o["status"], pcode))
    down = len(onus) - alive
    has_sn = any(o["serial"] for o in onus)
    has_rx = any(o["rx_power"] for o in onus)
    weak_btn = ('<button type="button" class="btn2" data-of="weak" '
                'title="оптический уровень приёма ниже −25 дБм">оптика хуже −25</button>'
                if has_rx else "")
    out = [f'<h2>Терминалы — {len(onus)} <span class="small">(в работе {alive}'
           f'{f", нет связи {down}" if down else ""})</span></h2>',
           '<div class="onufilter"><span class="small">Показать:</span>'
           '<button type="button" class="btn2 on" data-of="all">все</button>'
           '<button type="button" class="btn2" data-of="down">не в работе</button>'
           + weak_btn +
           '<button type="button" class="btn2" data-of="free" '
           'title="за терминалом нет ни абонента, ни устройства справочника">'
           'без владельца</button>'
           '<span class="small" id="onucount"></span></div>',
           "<table id='onutable'><tr><th>ONU</th>"
           + ("<th>S/N</th>" if has_sn else "")
           + "<th>Состояние</th>"
           + ("<th title='оптический уровень приёма с OLT, дБм'>RX</th>" if has_rx else "")
           + "<th>Имя</th><th>Адрес</th></tr>"]
    for o in onus:
        _up = core.onu_status_ok(o["status"], pcode)
        if o["status"] is None:
            st = "—"
        else:
            _label = core.onu_status_text(o["status"], pcode)
            _cls = "ok" if _up else "bad"
            st = f'<span class="{_cls}">{esc(_label)}</span>'
        pairs = [("абонент", _who_cell(s, s["mac"] or "")) for s in o["subs"]]
        pairs += [(a.get("asset_kind") or "устройство сети", _who_cell(a, a["mac"] or ""))
                  for a in o["assets"]]
        name_cell = ("<br>".join(n for _, n in pairs)
                     if pairs else '<span class="small">—</span>')
        _lv_tip = ("" if pcode != "cdata_fd1108s"
                   else " title=\"это семейство OLT уровни терминала не отдаёт\"")
        rx = (dbm_html(o["rx_power"]) if o["rx_power"]
              else f'<span{_lv_tip}>—</span>')
        onu_no = o["onu_no"] if o["onu_no"] else "—"
        onu_tip = f"служебный индекс ONU {o['onu_index']}"
        if o["serial"]:
            onu_tip += f" · серийник {o['serial']}"
        if o["distance_m"]:
            onu_tip += f" · расстояние до OLT {o['distance_m']} м"
        if o["uptime_s"]:
            onu_tip += f" · работает {fmt_uptime(o['uptime_s'])}"
        onu_no_cell = (f"<a class='portlink' href='port?device={device_id}&amp;onu={o['onu_index']}'"
                       f" title='открыть терминал: адреса за ним, состояние, оптика'>"
                       f"{onu_no}</a>")
        out.append(f"<tr data-up='{1 if _up else 0}'"
                   f" data-rx='{esc(o['rx_power'] if o['rx_power'] is not None else '')}'"
                   f" data-sub='{1 if (o['subs'] or o['assets']) else 0}'>"
                   f"<td class='mono' title='{esc(onu_tip)}'>{onu_no_cell}</td>"
                   + (f"<td class='mono'>{esc(o['serial'] or '—')}</td>" if has_sn else "")
                   + f"<td>{st}</td>"
                   + (f"<td class='mono'>{rx}</td>" if has_rx else "")
                   + f"<td class='nml'>{name_cell}</td>"
                   f"<td class='small free'>{esc(addr_clean_text(o['who_address']) or '—')}</td>"
                   "</tr>")
    out.append("</table>")
    return "\n".join(out)


def _modal_caption(html_title: str) -> str:
    """Подпись окна: страница её не показывает, скрипт окна читает data-modal-title."""
    return f'<span data-modal-title="{esc(html_title)}" hidden></span>'


def _device_caption(d, place: str = "") -> str:
    """Заголовок окна: коммутатор и где он стоит. Порт в заголовок не кладём — он строкой ниже."""
    sysname = d["sysname"] if "sysname" in d.keys() else None
    head = core.device_label(d["model"], sysname, None, fallback=d["name"] or d["ip"])
    bits = [head]
    ip = (d["ip"] or "").strip()
    if ip and ip not in head:
        bits.append(ip)
    if place:
        bits.append(place)
    return " · ".join(bits)


def _port_fact_html(p, port_title_txt: str) -> str:
    """Одна строка состояния порта для окна: линк, скорость, ошибки.

    В таблице под окном этой строки не видно, а плашки карточки устройства сюда
    не копируем: VLAN и число адресов и так в таблице ниже.
    """
    if p["admin_status"] == 2:
        state = '<span class="bad">отключен</span>'
    elif p["oper_status"] == 1:
        state = '<span class="ok">линк есть</span>'
    elif p["oper_status"] == 2:
        state = '<span class="bad">линка нет</span>'
    else:
        state = "состояние неизвестно"
    bits = [f'<b>{esc(port_title_txt)}</b>', state]
    if p["oper_status"] == 1 and p["speed_mbps"]:
        bits.append(f'{p["speed_mbps"]} Мбит/с')
    err_in, err_out = p["in_errors"] or 0, p["out_errors"] or 0
    if err_in or err_out:
        bits.append(f'<span class="bad" title="ошибки приёма / передачи">'
                    f'ошибки {err_in} / {err_out}</span>')
    elif p["oper_status"] == 1:
        bits.append("ошибок нет")
    levels = optic_levels_html(
        {"tx_dbm": p["tx_dbm"], "rx_dbm": p["rx_dbm"], "module": p["optic"]})
    if levels:
        bits.append(levels)
    return '<div class="portfact">' + ' <span class="sep">·</span> '.join(bits) + '</div>'


def _onu_index_for_if(conn, device_id: int, if_index: int) -> int | None:
    """Индекс терминала, если этот if_index — сам ONU, а не порт коммутатора.

    У ZTE адрес за терминалом иногда записан на индекс с единицей в младшем байте
    (порт UNI), а карточка терминала лежит на ключе без этой единицы. Прямое
    сравнение их не сводит, и окно порта открывается пустым.
    """
    row = conn.execute(
        "SELECT onu_index FROM onus WHERE device_id=? AND onu_index=?",
        (device_id, if_index)).fetchone()
    if row:
        return int(row["onu_index"])
    prof = conn.execute(
        "SELECT p.code FROM devices d JOIN profiles p ON p.id=d.profile_id WHERE d.id=?",
        (device_id,)).fetchone()
    if not prof or (prof["code"] or "") != "zte_c320":
        return None
    place = core.zte_onu_from_mac_index(int(if_index))
    if not place:
        return None
    key = core.zte_onu_key(*place)
    row = conn.execute(
        "SELECT onu_index FROM onus WHERE device_id=? AND onu_index=?",
        (device_id, key)).fetchone()
    return int(row["onu_index"]) if row else None


def mac_history_rows(conn, device_id: int, if_index: int | None = None, skip_macs=(), limit: int = 300):
    """Кого на порту (или на всём устройстве) видели РАНЬШЕ — по истории наблюдений.

    Владелец (13.10.2026): «открыв коммутатор и ища клиента 8060, должен увидеть его на 45 порту,
    а его там нет». Порт погашен, текущих адресов нет — историю и показываем: один MAC одной
    строкой (самое свежее наблюдение), текущие адреса пропускаем, они и так выше.
    """
    sql = ("SELECT h.mac, h.if_index, h.vlan, h.first_seen, h.last_seen, h.seen_count "
           "FROM mac_history h WHERE h.device_id=?")
    args: list = [device_id]
    if if_index is not None:
        sql += " AND h.if_index=?"
        args.append(if_index)
    sql += " ORDER BY h.last_seen DESC LIMIT ?"
    args.append(limit)
    skip = {str(m).upper() for m in skip_macs if m}
    seen, out = set(), []
    for r in conn.execute(sql, tuple(args)):
        key = (r["mac"] or "").upper()
        if key in skip or key in seen:
            continue
        seen.add(key)
        out.append(r)
    return out


def history_row_view(r) -> dict:
    """Строка истории в виде, который понимает общая таблица адресов (`_mac_table_html`).

    У истории нет терминала: поля пустые, и таблица покажет прочерк, а не чужой терминал.
    """
    return {"mac": r["mac"], "vlan": r["vlan"], "first_seen": r["first_seen"],
            "last_seen": r["last_seen"], "seen_count": r["seen_count"], "serial": None,
            "onu_no": None, "onu_index": None, "onu_mac": None, "onu_status": None}


def _addr_rows_with_history(rows, hist_rows) -> tuple[list, set]:
    """Адреса порта одной таблицей: сначала те, что видны сейчас, затем те, что видели раньше.

    Возвращает (строки, набор MAC для пометки «не в сети»). Порядок и пометка — решение
    владельца (13.10.2026): «история MAC никуда не должна пропадать, но не вся — текущая»,
    поэтому одна строка на адрес, самая свежая, и слово «не в сети» вместо свежести.
    """
    out = list(rows) + [history_row_view(r) for r in hist_rows]
    offline = {(r["mac"] or "").upper() for r in hist_rows}
    return out, offline


def _port_addrs_caption(n_now: int, n_hist: int) -> str:
    """Заголовок таблицы адресов: сколько видно сейчас и сколько видели раньше."""
    total = n_now + n_hist
    head = f"Адреса на порту ({total})"
    if n_now and n_hist:
        head += (f' <span class="small">— {n_now} видно сейчас, {n_hist} видели раньше '
                 f'(их на порту уже нет)</span>')
    elif n_hist:
        head += (' <span class="small">— сейчас ни одного, строки по последнему наблюдению</span>')
    return head


def port_macs_html(conn, device_id: int, if_index: int, compact: bool = False) -> str:
    """Список MAC-адресов на одном порту: кто из абонентов и что за терминал.

    Нужно, чтобы «MAC на порту 9» в карточке устройства было куда открыть: раньше это было
    просто число, и поддержка искала адреса по одному через поиск.
    """
    d = conn.execute("SELECT * FROM devices WHERE id=?", (device_id,)).fetchone()
    if d is None:
        return '<div class="card bad">Устройство не найдено.</div>'
    p = conn.execute("SELECT * FROM ports WHERE device_id=? AND if_index=?", (device_id, if_index)).fetchone()
    # Камера за терминалом приходит ссылкой на индекс из таблицы MAC. Порта с таким
    # индексом нет — это ONU. Открываем карточку терминала, а не пустое окно порта.
    if p is None:
        _onu_idx = _onu_index_for_if(conn, device_id, if_index)
        if _onu_idx is not None:
            return onu_macs_html(conn, device_id, _onu_idx, compact=compact)
    rows = conn.execute(
        """SELECT m.mac, m.vlan, m.first_seen, m.last_seen, m.seen_count,
                  o.serial, o.onu_no, o.onu_index, o.onu_mac, o.status AS onu_status
             FROM mac_seen m
             LEFT JOIN onus o ON o.device_id = m.device_id AND o.onu_index = m.if_index
            WHERE m.device_id=? AND m.if_index=?
            ORDER BY m.mac""", (device_id, if_index)).fetchall()
    cl_by_mac = clients_by_mac(conn)
    # История порта: кого здесь видели раньше. У погашенного порта это единственный ответ на
    # вопрос «кто тут сидел» (владелец, 13.10.2026: «открыв коммутатор, ища клиента, должен
    # увидеть его на 45 порту»).
    _hist = mac_history_rows(conn, device_id, if_index, skip_macs=[r["mac"] for r in rows])

    port_title_txt = core.port_title(p["if_name"] if p else "", p["if_descr"] if p else "", if_index)
    _dev_name = d["model"] or d["name"] or d["ip"]
    # «Без улицы» из справочника — это не адрес, в шапке оно только мешает (общий `_addr_part`).
    _dev_place = (", ".join(x for x in (_addr_part(d["nasp"]), _addr_part(d["street"]),
                                        _addr_part(d["house"])) if x)
                  if "nasp" in d.keys() else "")
    out = []
    if compact:
        out.append(_modal_caption(_device_caption(d, _dev_place)))
    else:
        out.append(_dev_head_html(d, _dev_place, f'Порт {port_title_txt} — {_dev_name}'))

    # Раздел «Порт»: состояние, скорость, сколько адресов и в каких VLAN — в этом порядке
    # владелец и просил читать. Тип порта, уровни оптики и назначение — после главного.
    chips = []
    if p:
        if p["admin_status"] == 2:
            # Владелец: «выключен администратором» → «отключен» (коротко и одним словом).
            chips.append('<span class="chip bad"><span class="k">Состояние</span>отключен</span>')
        elif p["oper_status"] == 1:
            chips.append('<span class="chip"><span class="k">Состояние</span>'
                         '<span class="ok">линк есть</span></span>')
        elif p["oper_status"] == 2:
            chips.append('<span class="chip"><span class="k">Состояние</span>'
                         '<span class="bad">линка нет</span></span>')
        else:
            chips.append('<span class="chip"><span class="k">Состояние</span>неизвестно</span>')
        if p["speed_mbps"]:
            chips.append(f'<span class="chip"><span class="k">Скорость</span>'
                         f'{p["speed_mbps"]} Мбит/с</span>')
        _err_in, _err_out = p["in_errors"] or 0, p["out_errors"] or 0
        if _err_in or _err_out:
            chips.append(f'<span class="chip bad" title="ошибки приёма / передачи">'
                         f'<span class="k">Ошибки</span>{_err_in} / {_err_out}</span>')
        _mac_n = p["fdb_macs"] if p["fdb_macs"] else len(rows)
        if _mac_n:
            chips.append(f'<span class="chip"><span class="k">MAC на порту</span>'
                         f'<b>{_mac_n}</b></span>')
        # Вланы порта: у одного порта их может быть несколько (у абонентского — один).
        _vlans = sorted({_vlan_text(r["vlan"]) for r in rows} - {""})
        if _vlans:
            chips.append('<span class="chip" title="VLAN, в которых видно адреса этого порта. '
                         'VLAN 0 — трафик без метки">'
                         f'<span class="k">VLAN</span>{esc(", ".join(_vlans))}</span>')
        # Тип порта — факт, а не догадка: у коммутатора это «оптика»/«медь», у OLT — PON.
        # Уровни показываем, только если модуль их отдаёт (старые SFP без DDM молчат).
        _optic_item = {"tx_dbm": p["tx_dbm"], "rx_dbm": p["rx_dbm"], "module": p["optic"]}
        if p["media"] and (p["usage"] or "") != "pon":
            chips.append(f'<span class="chip" title="{esc(core.port_media_note(_optic_item, p["if_name"], p["if_descr"]))}">'
                         f'<span class="k">Тип</span>{esc(p["media"])}</span>')
        _levels = optic_levels_html(_optic_item)
        if _levels:
            chips.append(f'<span class="chip mono" title="уровни оптического модуля в этом порту, '
                         f'дБм: RX — приём, TX — передача">{_levels}</span>')
        _ut = usage_title(p["usage"])
        if _ut not in ("абонент", "не определён", "—", ""):
            chips.append(f'<span class="chip">{esc(_ut)}</span>')
        if (p["usage"] or "") == "uplink":
            chips.append('<span class="chip warn">адреса аплинка не храним</span>')
    # В окне поверх таблицы порта полный набор плашек повторяет строку, из которой пришли.
    # Состояние порта при этом нужно: под окном строку таблицы не видно.
    if compact and p:
        out.append(_port_fact_html(p, port_title_txt))
    elif chips:
        out.append(_sect("Порт", chips))

    # Сводку «За портом: 3 наших устройства, 1 адрес без владельца» владелец не хочет видеть
    # в модальном окне: она повторяет то, что и так построчно в таблице ниже.
    if p and (p["usage"] or "") == "uplink":
        out.append('<div class="card warn">Порт помечен магистралью — адреса с него не снимаются. '
                   f'Число выше — сколько MAC на нём видели в последнем опросе ({p["fdb_macs"] or 0}), '
                   'сами адреса не хранятся.</div>')
        return "\n".join(out)

    _pcode = ""
    if d is not None:
        _prof = conn.execute("SELECT code FROM profiles WHERE id=?", (d["profile_id"],)).fetchone()
        _pcode = (_prof["code"] if _prof else "") or ""
    _if_name = (p["if_name"] or "") if p else ""
    _is_pon_port = bool(p and ((p["usage"] or "") == "pon"
                               or ("pon" in _if_name.lower() and ":" not in _if_name)))
    if _is_pon_port:
        _pon_key = _if_name.strip().lower()
        _all_onus, _ = onu_rows(conn, device_id, "", 800)
        _onus = [o for o in _all_onus if (o.get("pon_port") or "").strip().lower() == _pon_key]
        if _onus:
            out.append(_onu_compact_table_html(device_id, _onus, _pcode))
        elif not rows:
            out.append('<div class="card">На этом PON-порту пока нет терминалов.</div>')
        if rows or _hist:
            _all, _off = _addr_rows_with_history(rows, _hist)
            out.append(f'<h2>{_port_addrs_caption(len(rows), len(_hist))}</h2>')
            out.append(_mac_table_html(
                _all, cl_by_mac, p, "Терминал",
                show_terminal=True, device_id=device_id, pcode=_pcode,
                show_media=True, show_first=not compact, offline_macs=_off))
        return "\n".join(out)

    if not rows and _hist:
        # Порт сейчас пуст, но адреса здесь были. Показываем их обычной таблицей: отличается
        # только слово «не в сети» напротив клиента (владелец, 13.10.2026).
        _all, _off = _addr_rows_with_history([], _hist)
        out.append(f'<h2>{_port_addrs_caption(0, len(_hist))}</h2>')
        out.append(_mac_table_html(
            _all, cl_by_mac, p, "Тип",
            show_terminal=False, device_id=device_id, pcode=_pcode,
            show_media=False, show_first=not compact, offline_macs=_off))
        return "\n".join(out)

    if not rows:
        out.append('<div class="card ok">На этом порту сейчас не видно ни одного MAC.</div>')
        return "\n".join(out)

    _all, _off = _addr_rows_with_history(rows, _hist)
    out.append(f'<h2>{_port_addrs_caption(len(rows), len(_hist))}</h2>')
    # Столбец «Терминал» уместен только на OLT; у порта коммутатора — «Тип». Здесь
    # уже понятно, что открыт порт (карточка устройства или модальное окно), поэтому
    # заголовок столбца зависит от того, что за порт.
    out.append(_mac_table_html(
        _all, cl_by_mac, p, "Тип",
        show_terminal=False, device_id=device_id, pcode=_pcode,
        show_media=False, show_first=not compact, offline_macs=_off))
    return "\n".join(out)


def onu_macs_html(conn, device_id: int, onu_index: int, compact: bool = False) -> str:
    """Адреса на PON-терминале: то же, что порт, только это ONU.

    Терминал — не порт: у него может не быть записи в таблице портов вовсе, поэтому открывать его
    через `port?device=&if=` нельзя. Свой вход — по индексу ONU: `port?device=&onu=<индекс>`.
    """
    d = conn.execute("SELECT * FROM devices WHERE id=?", (device_id,)).fetchone()
    if d is None:
        return '<div class="card bad">Устройство не найдено.</div>'
    o = conn.execute(
        """SELECT o.*, (SELECT code FROM profiles p WHERE p.id=d.profile_id) pcode
             FROM onus o, devices d WHERE d.id=? AND o.device_id=d.id AND o.onu_index=?""",
        (device_id, onu_index)).fetchone()
    if o is None:
        return '<div class="card bad">Такого терминала на этом устройстве нет.</div>'
    pcode = o["pcode"]
    mac_ids = [int(onu_index)]
    if (pcode or "") == "zte_c320" and (int(onu_index) & 0xFF) == 0:
        mac_ids.append(int(onu_index) + 1)
    _marks = ",".join("?" * len(mac_ids))
    rows = conn.execute(
        f"""SELECT m.mac, m.vlan, m.first_seen, m.last_seen, m.seen_count,
                  o.serial, o.onu_no, o.onu_index, o.onu_mac, o.status AS onu_status
             FROM mac_seen m
             LEFT JOIN onus o ON o.device_id = m.device_id AND o.onu_index = m.if_index
            WHERE m.device_id=? AND m.if_index IN ({_marks})
            ORDER BY m.mac""", (device_id, *mac_ids)).fetchall()
    cl_by_mac = clients_by_mac(conn)
    place = (f'{o["pon_port"]}:{o["onu_no"]}' if o["pon_port"] and o["onu_no"]
             else (o["pon_port"] or f'индекс {onu_index}'))
    # Место OLT — как на карточке порта: «Без улицы» из справочника адресом не считается
    # (общий `_addr_part` выше).
    _dev_place = (", ".join(x for x in (_addr_part(d["nasp"]), _addr_part(d["street"]),
                                       _addr_part(d["house"])) if x)
                  if "nasp" in d.keys() else "")
    out = []
    if compact:
        out.append(_modal_caption(_device_caption(d, _dev_place)))
    else:
        _onu_head = (f'Терминал {o["onu_no"]} — {d["model"] or d["name"] or d["ip"]}'
                     if o["onu_no"] is not None else None)
        out.append(_dev_head_html(d, _dev_place, _onu_head))

    # Та же строка, что на карточке абонента: порт, терминал, состояние, приём,
    # расстояние, кабель. Плашки «Порт:ONU» и «Кабель у абонента» складывали это в кучу.
    st_text = core.onu_status_text(o["status"], pcode)
    st_cls = "ok" if core.onu_status_ok(o["status"], pcode) else "warn"
    _onu_up = core.onu_status_ok(o["status"], pcode)
    _port = o["pon_port"] or ""
    _term = f'ONU {o["onu_no"]}' if o["onu_no"] else ""
    _ident = o["serial"] or o["onu_mac"] or ""
    term_html = ""
    if _term:
        term_html = f'<div class="term-id">{esc(_term)}</div>'
    if _ident:
        term_html += f'<div class="small mono">{esc(_ident)}</div>'
    if not term_html:
        term_html = esc(place)
    state_html = (f'<span class="{st_cls}">{esc(st_text)}</span>' if st_text else "")
    rx_html = ""
    if o["rx_power"]:
        _rx_tip = "уровень приёма с OLT, дБм"
        if o["tx_power"]:
            _rx_tip += f" · передача TX {o['tx_power']} дБм"
        rx_html = (f'<span class="mono nowrap" title="{esc(_rx_tip)}">'
                   f'{dbm_html(o["rx_power"])} дБм</span>')
    dist_html = f'<span class="nowrap">{o["distance_m"]} м</span>' if o["distance_m"] else ""
    cable_html = ""
    if o["copper_status"] is not None:
        if o["copper_status"] == 1:
            _cable = "есть" + (f' · {esc(o["copper_speed"])}' if o["copper_speed"] else "")
            cable_html = f'<span class="ok nowrap">{_cable}</span>'
        else:
            cable_html = '<span class="warn">нет</span>'
    up_html = esc(fmt_uptime(o["uptime_s"])) if o["uptime_s"] else ""
    down_html = ""
    if not _onu_up and o["last_down"]:
        _when = fmt_dt(o["last_down_at"]) if o["last_down_at"] else ""
        down_html = esc(o["last_down"]) + (esc(" · " + _when) if _when else "")
    facts = [
        ("Порт", esc(_port) if _port else esc(place), "порт OLT"),
        ("Терминал", term_html, "номер терминала"),
        ("Состояние", state_html, ""),
    ]
    if rx_html:
        facts.append(("Приём", rx_html, "уровень приёма терминала с OLT"))
    if dist_html:
        facts.append(("Расстояние", dist_html, "от OLT до терминала"))
    if cable_html:
        facts.append(("Кабель", cable_html, "линк медного порта терминала у абонента"))
    if up_html:
        facts.append(("Работает", up_html, "сколько терминал не перезагружался"))
    if down_html:
        facts.append(("Отключение", down_html, "причина, по которой терминал не в работе"))
    out.append("<table><tr>" + "".join(
        f'<th title="{esc(tip)}">{esc(h)}</th>' if tip else f"<th>{esc(h)}</th>"
        for h, _v, tip in facts) + "</tr><tr>"
        + "".join(f"<td>{v}</td>" for _h, v, _tip in facts) + "</tr></table>")

    # Магистраль задаётся в карточке оборудования; здесь только пояснение.
    _up_mark = onu_index in onu_uplinks(conn, device_id)
    if _up_mark:
        out.append('<div class="card small"><b>Магистраль</b>: за терминалом коммутатор или OLT '
                   '(указан в настройках). Лимит скорости не ставится, адреса не сохраняются.'
                   '</div>')

    if _up_mark and not rows:
        out.append('<div class="card ok">Адреса за терминалом-магистралью не сохраняются: '
                   'за ним стоит коммутатор или OLT, а не абонент.</div>')
        return "\n".join(out)
    # История терминала: что было здесь раньше.
    _hist: list = []
    _seen_hist: set = set()
    for _idx in mac_ids:
        for _h in mac_history_rows(conn, device_id, _idx, skip_macs=[r["mac"] for r in rows]):
            _key = (_h["mac"] or "").upper()
            if _key in _seen_hist:
                continue
            _seen_hist.add(_key)
            _hist.append(_h)
    if not rows and not _hist:
        out.append('<div class="card ok">На этом терминале сейчас не видно ни одного MAC. '
                   'Адреса за терминалом видны, когда он в работе и передаёт трафик.</div>')
        return "\n".join(out)
    _all, _off = _addr_rows_with_history(rows, _hist)
    if _hist:
        out.append(f'<h2>Адреса на терминале ({len(_all)}) <span class="small">— '
                   f'{len(rows)} видно сейчас, {len(_hist)} видели раньше</span></h2>')
    else:
        out.append(f'<h2>Адреса на терминале ({len(rows)})</h2>')
    # Терминал не в работе — свежим датам верить нельзя: OLT продолжает отдавать адреса
    # выключенного терминала, и сборщик честно обновляет дату. Владелец заметил именно это:
    # «зелёные даже там, где порт терминала не в сети».
    if _onu_up:
        _seen_reason = ""
    elif o["status"] is None:
        _seen_reason = "состояние терминала не собрано — подтвердить связь нечем"
    else:
        _seen_reason = f"терминал: {st_text} — связи нет, дата не подтверждена"
    # Столбец «Терминал» тут не нужен: все адреса и так за этим терминалом.
    out.append(_mac_table_html(_all, cl_by_mac, None, "Терминал", show_terminal=False,
                               device_id=device_id, pcode=pcode, seen_reason=_seen_reason,
                               show_first=not compact, offline_macs=_off))
    return "\n".join(out)


def data_fresh_html(conn, *, extra_counts: str = "") -> str:
    """Когда последний раз собирались данные — одна формулировка на мониторинге и в журнале."""
    _fresh = {}
    for r in conn.execute("SELECT kind, finished_at, started_at FROM runs "
                          "WHERE id IN (SELECT MAX(id) FROM runs GROUP BY kind)"):
        _fresh[r["kind"]] = fmt_dt(r["finished_at"] or r["started_at"])
    _kind_lab = {"mac": "адреса и порты", "olt": "терминалы (PON)"}
    _fresh_bits = [f'{_kind_lab.get(k, k)} — {esc(v)}' for k, v in _fresh.items() if v]
    tail = f'. {extra_counts}' if extra_counts else ""
    return (f'<div class="fresh">Данные: {"; ".join(_fresh_bits) or "ещё не собирались"}'
            f'{tail}'
            f' <span class="info" title="Адреса и порты собираются раз в 10 минут, терминалы (PON) — '
            f'раз в 15 минут; проход по всей сети идёт 7–10 минут, поэтому время выше — когда '
            f'данные собраны, а не когда начался сбор.">i</span>.</div>')


def help_html() -> str:
    return """
<div class="phead"><h2>Справка</h2></div>
<div class="card">
  <p class="small" style="margin-top:0">Коротко о терминах, которые встречаются в панели.</p>
  <table class="form">
    <tr><td class="k">Магистраль, аплинк</td><td>Порт, через который устройство подключено к сети выше.
    С него адреса абонентов не снимаем — иначе в базе окажутся все MAC сегмента.</td></tr>
    <tr><td class="k">ONU, терминал</td><td>Оптический терминал у абонента на PON. На OLT у каждого свой номер и порт.</td></tr>
    <tr><td class="k">Сетевое оборудование</td><td>Коммутаторы, роутеры и OLT, которые опрашиваются по SNMP.</td></tr>
    <tr><td class="k">Устройства сети</td><td>Камеры, регистраторы и прочее на учёте — без обязательного SNMP.</td></tr>
    <tr><td class="k">На связи</td><td>MAC абонента недавно видели на порту доступа (сбор каждые несколько минут).</td></tr>
    <tr><td class="k">В сети / не в сети</td><td>Ответ слоя живости (alive.py): объект проверяется каждые 2 минуты — пингом или коротким запросом SNMP, смотря что стоит в поле «сенсор». Это ответ на вопрос «включено ли, есть ли связь вообще», и от него зависит, пойдёт ли дальше опрос данных.</td></tr>
    <tr><td class="k">Отвечает по SNMP</td><td>Ответ на сам опрос данных: подошёл ли пароль доступа, не вышел ли таймаут. Показывается следом и только у объекта, который в сети — иначе «не отвечает» читалось бы как поломка SNMP у выключенного устройства.</td></tr>
    <tr><td class="k">Диагностика</td><td>Проверка на сервере доступа в момент запроса: DHCP, ping, ARP, скорость — в базу не пишется.</td></tr>
  </table>
</div>"""


def service_html(conn, note: str = "") -> str:
    """Обслуживание: объём истории MAC, база и синхронизация с биллингом."""
    def scalar(sql: str, *args):
        try:
            row = conn.execute(sql, args).fetchone()
        except sqlite3.OperationalError:
            return None
        return row[0] if row else None

    seen_rows = scalar("SELECT COUNT(*) FROM mac_seen") or 0
    seen_macs = scalar("SELECT COUNT(DISTINCT UPPER(mac)) FROM mac_seen") or 0
    seen_at = fmt_dt(scalar("SELECT MAX(last_seen) FROM mac_seen")) if seen_rows else ""
    hist_rows = scalar("SELECT COUNT(*) FROM mac_history") or 0
    hist_macs = scalar("SELECT COUNT(DISTINCT UPPER(mac)) FROM mac_history") or 0
    hist_from = fmt_dt(scalar("SELECT MIN(last_seen) FROM mac_history")) if hist_rows else ""
    hist_to = fmt_dt(scalar("SELECT MAX(last_seen) FROM mac_history")) if hist_rows else ""
    days = core.mac_keep_days(conn)
    try:
        old_rows = conn.execute("SELECT COUNT(*) FROM mac_history WHERE last_seen < date('now', ?)",
                                (f"-{days} day",)).fetchone()[0]
    except sqlite3.OperationalError:
        old_rows = 0
    try:
        db_size = f"{os.path.getsize(DB_PATH) / 1048576:.0f} МБ"
    except OSError:
        db_size = "—"
    pruned_at = core.setting(conn, "mac_pruned_at", "")
    pruned_rows = core.setting(conn, "mac_pruned_rows", "")
    out = []
    if note:
        out.append(f'<div class="card ok">{esc(note)}</div>')
    out.append('<div class="phead"><div><div class="big">Обслуживание</div>'
               '<div class="small">База, история MAC и биллинг</div></div>'
               '<div class="row"><a class="btn2" href="settings">Настройки</a></div></div>')
    out.append('<div class="infostrip">'
               f'<a class="item" href="monitor?unk=1"><span class="lab">Видно сейчас</span>'
               f'<span class="val">{seen_rows}</span></a>'
               f'<span class="item"><span class="lab">Адресов сейчас</span>'
               f'<span class="val">{seen_macs}</span></span>'
               f'<span class="item"><span class="lab">В истории</span>'
               f'<span class="val">{hist_rows}</span></span>'
               f'<span class="item"><span class="lab">Адресов в истории</span>'
               f'<span class="val">{hist_macs}</span></span>'
               f'<span class="item"><span class="lab">База</span>'
               f'<span class="val">{esc(db_size)}</span></span></div>')
    billing_on = st.effective(conn, "billing.enabled") == "1"
    services_total = scalar("SELECT COUNT(*) FROM clients") or 0
    services_free = scalar("SELECT COUNT(*) FROM clients WHERE customer_id IS NULL") or 0
    subscribers_total = scalar("SELECT COUNT(*) FROM subscribers") or 0
    bill_last = max(filter(None, (
        scalar("SELECT MAX(synced_at) FROM clients"),
        scalar("SELECT MAX(synced_at) FROM subscribers"),
    )), default="")
    bill_state = ('<span class="ok">включена</span>' if billing_on
                  else '<span class="bad">выключена</span>')
    out.append('<h2>Синхронизация с биллингом</h2>')
    out.append('<div class="card"><table class="kv">'
               f'<tr><td class="k">Состояние</td><td>{bill_state}</td></tr>'
               f'<tr><td class="k">Обновлено</td>'
               f'<td>{esc(fmt_dt(bill_last) if bill_last else "ещё не было")}</td></tr>'
               f'<tr><td class="k">Услуги</td><td>{services_total}</td></tr>'
               f'<tr><td class="k">Без абонента</td><td>{services_free}</td></tr>'
               f'<tr><td class="k">Абоненты</td><td>{subscribers_total}</td></tr>'
               '</table></div>')
    out.append('<h2>Изученные MAC-адреса</h2>')
    out.append('<div class="card">'
               '<div class="small">Срок хранения MAC один на сеть. Старые места '
               'сворачиваются, переезды — в журнале.'
               f'{" История: " + esc(hist_from) + " — " + esc(hist_to) + "." if hist_from else ""}'
               f'{" Видно сейчас на " + esc(seen_at) + "." if seen_at else ""}'
               f'{" Последняя уборка: " + esc(fmt_dt(pruned_at)) + ", убрано " + esc(pruned_rows) + "." if pruned_at else ""}'
               '</div>'
               f'<div class="small" style="margin-top:8px">Хранить: <b>{days}</b> дней — '
               'меняется в настройках.</div>'
               '<form method="post" action="service/save" class="row" style="margin-top:8px">'
               '<button class="btn2" name="action" value="prune" '
               'onclick="return confirm(\'Удалить записи истории старше срока?\')" '
               'title="удалить записи истории старше указанного срока">Убрать старше срока</button>'
               '</form></div>')
    if old_rows:
        out.append(f'<div class="card bad">Старше срока сейчас: <b>{old_rows}</b> '
                   f'записей — уберутся при ближайшем опросе или по кнопке.</div>')
    return "\n".join(out)


def modules_html(conn) -> str:
    """Список зарегистрированных дополнительных модулей."""
    items = modreg.all_modules()
    out = ['<div class="phead"><div><div class="big">Модули</div>'
           '<div class="small">Дополнительные функции сервиса</div></div></div>']
    if not items:
        out.append('<div class="card small">Дополнительных модулей нет. '
                   'Телефония и другие функции подключаются отдельными модулями.</div>')
    for m in items:
        out.append(f'<div class="card"><div class="big"><a href="module/{esc(m.code)}">'
                   f'{esc(m.title)}</a></div>'
                   f'<div class="small">{esc(m.description)}</div></div>')
    return "\n".join(out)


def module_html(conn, code: str) -> str | None:
    m = modreg.get(code)
    if m is None:
        return None
    return m.render(conn)


def settings_html(conn, note: str = "") -> str:
    """Страница настроек: реестр settings_schema, без ручной разметки полей."""
    st.ensure_table(conn)
    src_label = {"db": "задано", "default": "по умолчанию", "env": "из окружения",
                 ".env": "из .env"}
    has_modules = bool(modreg.all_modules())
    out = ['<div class="phead"><div><div class="big">Настройки</div>'
           '<div class="small">Интеграции и сбор</div></div>'
           '<div class="row"><a class="btn2" href="bootstrap">Пути установки</a>'
           + ('<a class="btn2" href="modules">Модули</a>' if has_modules else '') + '</div></div>']
    if note:
        out.append(f'<div class="card ok">{esc(note)}</div>')
    out.append('<form method="post" action="settings/save" class="frm">')
    for code, label, hint, items in st.grouped():
        if not items:
            continue
        out.append(f'<h2>{esc(label)}</h2>')
        out.append(f'<div class="card"><div class="small">{esc(hint)}</div>')
        for spec in items:
            val = st.effective(conn, spec.key)
            src = src_label.get(st.source(conn, spec.key), "по умолчанию")
            if spec.secret and src == "по умолчанию":
                src = "не задан"
            tip = f' title="{esc(spec.help)}"' if spec.help else ""
            out.append(f'<div class="frow"><div class="fk"{tip}>{esc(spec.label)}</div>'
                       '<div class="fv">')
            if spec.readonly:
                out.append(f'<span class="mono">{esc(val)}</span>'
                           f' <span class="small">({src})</span>')
            elif spec.kind == "bool":
                checked = " checked" if val == "1" else ""
                out.append(f'<label><input type="checkbox" name="s:{esc(spec.key)}" '
                           f'value="1"{checked}> включить</label>')
            elif spec.kind == "choice":
                opts = "".join(f'<option value="{esc(x)}"'
                               f'{" selected" if x == val else ""}>{esc(x)}</option>'
                               for x in spec.choices)
                out.append(f'<select name="s:{esc(spec.key)}">{opts}</select>')
            elif spec.secret:
                present = st.secret_present(spec.key)
                out.append(f'<input type="password" name="secret:{esc(spec.key)}" '
                           f'value="" autocomplete="new-password" '
                           f'placeholder="{"задан — оставьте пустым" if present else "не задан"}">'
                           f' <span class="small">({src})</span>')
            else:
                itype = "number" if spec.kind == "int" else "text"
                extra = ""
                if spec.kind == "int":
                    if spec.min is not None:
                        extra += f' min="{spec.min}"'
                    if spec.max is not None:
                        extra += f' max="{spec.max}"'
                out.append(f'<input type="{itype}" name="s:{esc(spec.key)}" '
                           f'value="{esc(val)}"{extra} autocomplete="off">'
                           f' <span class="small">({src})</span>')
            if spec.help and not spec.secret:
                out.append(f'<div class="small">{esc(spec.help)}</div>')
            out.append('</div></div>')
        out.append('</div>')
    out.append('<div class="row" style="margin:10px 0 20px">'
               '<button class="btn">Сохранить</button></div></form>')
    return "\n".join(out)


def _copy_database(src: str, dst: str) -> str:
    """Копирует базу перед сменой пути; существующий файл не перезаписывает."""
    src_abs, dst_abs = os.path.abspath(src), os.path.abspath(dst)
    if src_abs == dst_abs:
        return ""
    if not os.path.isfile(src_abs):
        return f"Текущая база не найдена: {src_abs}"
    if os.path.exists(dst_abs):
        return f"Файл уже существует: {dst_abs}"
    parent = os.path.dirname(dst_abs)
    try:
        os.makedirs(parent, mode=0o750, exist_ok=True)
        source = sqlite3.connect(src_abs, timeout=30)
        target = sqlite3.connect(dst_abs, timeout=30)
        try:
            source.backup(target)
            check = target.execute("PRAGMA integrity_check").fetchone()
            if not check or check[0] != "ok":
                raise sqlite3.DatabaseError("integrity_check не прошёл")
        finally:
            target.close()
            source.close()
        os.chmod(dst_abs, 0o600)
    except (OSError, sqlite3.Error) as exc:
        try:
            if os.path.exists(dst_abs):
                os.unlink(dst_abs)
        except OSError:
            pass
        return f"Не удалось скопировать базу: {exc}"
    return ""


def _bootstrap_values() -> dict[str, str]:
    """Текущие bootstrap-пути в виде, который видит панель."""
    return {
        "EQUIP_DB": config.db_path(),
        "EQUIP_DATA": config.data_dir(),
        "EQUIP_LOG_DIR": config.log_dir(),
        "EQUIP_SCHEMA": config.env_value("EQUIP_SCHEMA")[0] or config.project_file("schema.sql"),
        "EQUIP_SESSION_KEY": config.session_key(),
        "EQUIP_ADDRESSES_MAP": config.env_value("EQUIP_ADDRESSES_MAP")[0],
        "EQUIP_HOST": config.env_value("EQUIP_HOST")[0] or "127.0.0.1",
        "EQUIP_PORT": config.env_value("EQUIP_PORT")[0] or "9200",
        "EQUIP_PREFIX": (config.env_value("EQUIP_PREFIX")[0] or "").rstrip("/"),
    }


def bootstrap_html(note: str = "", bad: bool = False) -> str:
    """Пути, которые читаются до подключения к базе: правятся только через .env."""
    out = ['<div class="phead"><div><div class="big">Пути установки</div>'
           '<div class="small">Bootstrap: применяются после перезапуска</div></div>'
           '<div class="row"><a class="btn2" href="settings">Настройки</a></div></div>']
    if note:
        out.append(f'<div class="card {"bad" if bad else "ok"}">{esc(note)}</div>')
    out.append('<form method="post" action="bootstrap/save" class="frm">')
    out.append('<h2>Файлы и каталоги</h2><div class="card">'
               '<div class="small">Меняются в .env. База при смене пути копируется; '
               'остальные файлы не переносятся.</div>')
    fields = [
        ("EQUIP_DB", "База SQLite", "Файл базы; при смене создаётся копия."),
        ("EQUIP_DATA", "Каталог данных", "Выгрузки, снимки, служебные файлы."),
        ("EQUIP_LOG_DIR", "Каталог журналов", "Куда пишут крон и шейпер."),
        ("EQUIP_SCHEMA", "Схема", "schema.sql для миграций."),
        ("EQUIP_SESSION_KEY", "Ключ сессии", "Файл подписи входа в панель."),
        ("EQUIP_ADDRESSES_MAP", "Карта адресов", "Необязательная старая выгрузка."),
        ("EQUIP_HOST", "Адрес", "IP прослушивания: 127.0.0.1 или 0.0.0.0."),
        ("EQUIP_PORT", "Порт", "Порт панели; должен быть свободен."),
        ("EQUIP_PREFIX", "Префикс", "Пусто или /equip; должен совпадать с nginx."),
    ]
    values = _bootstrap_values()
    for key, label, help_text in fields:
        out.append(f'<div class="frow"><div class="fk" title="{esc(help_text)}">{esc(label)}</div>'
                   f'<div class="fv"><input type="text" name="b:{key}" '
                   f'value="{esc(values.get(key, ""))}" autocomplete="off">'
                   f'<div class="small">{esc(help_text)}</div></div></div>')
    out.append('</div><div class="small">Смена адреса, порта или префикса меняет точку входа: '
               'nginx должен указывать на новый порт и префикс.</div>'
               '<div class="row" style="margin:10px 0 20px">'
               '<button class="btn">Сохранить и перезапустить</button></div></form>')
    return "\n".join(out)


def _check_listen(host: str, port: int) -> str:
    """Проверяет, что новый адрес можно занять; текущий порт не трогаем."""
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        family, socktype, proto, _, sockaddr = infos[0]
        probe = socket.socket(family, socktype, proto)
        try:
            probe.bind(sockaddr)
        finally:
            probe.close()
    except OSError as exc:
        return f"Адрес {host}:{port} недоступен: {exc}"
    return ""


def _refresh_cron() -> str:
    """Перерисовывает /etc/cron.d/equip под новый адрес; systemd обновляется установщиком."""
    cron = "/etc/cron.d/equip"
    if not os.path.isfile(cron):
        return ""
    try:
        import scheduler  # noqa: PLC0415
        host = config.env_value("EQUIP_HOST")[0] or "127.0.0.1"
        health_host = "127.0.0.1" if host in ("0.0.0.0", "::") else host
        port = int(config.env_value("EQUIP_PORT")[0] or "9200")
        prefix = config.env_value("EQUIP_PREFIX")[0]
        text = scheduler.render_cron(config.project_dir(), sys.executable, config.data_dir(),
                                     prefix, health_host, port, config.log_dir())
        with open(cron, encoding="utf-8") as fh:
            old = fh.read()
        if old == text:
            return ""
        backup = config.data_file("cron.equip.bak")
        os.makedirs(os.path.dirname(backup), exist_ok=True)
        with open(backup, "w", encoding="utf-8") as fh:
            fh.write(old)
        os.chmod(backup, 0o600)
        fd, tmp = tempfile.mkstemp(prefix=".equip-cron-", dir=os.path.dirname(cron), text=True)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(text)
                fh.flush()
                os.fsync(fh.fileno())
            os.chmod(tmp, 0o644)
            os.replace(tmp, cron)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        return ""
    except (OSError, ValueError, ImportError) as exc:
        return f"расписание: {exc}"


def _bootstrap_save(values: dict[str, str]) -> str:
    """Проверяет и применяет bootstrap-пути; возвращает текст ошибки или пустоту."""
    keys = ("EQUIP_DB", "EQUIP_DATA", "EQUIP_LOG_DIR", "EQUIP_SCHEMA",
            "EQUIP_SESSION_KEY", "EQUIP_ADDRESSES_MAP", "EQUIP_HOST",
            "EQUIP_PORT", "EQUIP_PREFIX")
    clean: dict[str, str] = {}
    for key in keys:
        raw = (values.get(key) or "").strip()
        if key in ("EQUIP_HOST", "EQUIP_PORT", "EQUIP_PREFIX"):
            clean[key] = raw if key in values else config.env_value(key)[0]
            continue
        if raw:
            if not os.path.isabs(raw):
                return f"{key}: нужен абсолютный путь"
            clean[key] = os.path.abspath(raw)
        elif key in ("EQUIP_DB", "EQUIP_SCHEMA", "EQUIP_SESSION_KEY"):
            return f"{key}: путь не задан"
        else:
            clean[key] = ""
    host = clean.get("EQUIP_HOST") or "127.0.0.1"
    if not re.fullmatch(r"[A-Za-z0-9._:%-]+", host):
        return "EQUIP_HOST: недопустимый адрес"
    try:
        port = int(clean.get("EQUIP_PORT") or "9200")
    except ValueError:
        return "EQUIP_PORT: нужен номер порта"
    if not 1 <= port <= 65535:
        return "EQUIP_PORT: порт вне диапазона 1..65535"
    prefix = (clean.get("EQUIP_PREFIX") or "").strip().rstrip("/")
    if prefix == "/":
        prefix = ""
    if prefix and (not prefix.startswith("/") or ".." in prefix or "//" in prefix
                   or not re.fullmatch(r"/[A-Za-z0-9._~/-]*", prefix)):
        return "EQUIP_PREFIX: нужен путь вида /equip или пусто"
    clean["EQUIP_HOST"], clean["EQUIP_PORT"], clean["EQUIP_PREFIX"] = host, str(port), prefix
    try:
        socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        return f"EQUIP_HOST: {exc}"
    old_host = config.env_value("EQUIP_HOST")[0] or "127.0.0.1"
    try:
        old_port = int(config.env_value("EQUIP_PORT")[0] or "9200")
    except ValueError:
        old_port = 0
    if (old_host, old_port) != (host, port) and old_port != port:
        err = _check_listen(host, port)
        if err:
            return err
    schema = clean["EQUIP_SCHEMA"]
    if not os.path.isfile(schema):
        return f"Схема не найдена: {schema}"
    if clean.get("EQUIP_ADDRESSES_MAP") and not os.path.isfile(clean["EQUIP_ADDRESSES_MAP"]):
        return f"Карта адресов не найдена: {clean['EQUIP_ADDRESSES_MAP']}"
    current_db = config.db_path()
    err = _copy_database(current_db, clean["EQUIP_DB"])
    if err:
        return err
    for key in ("EQUIP_DATA", "EQUIP_LOG_DIR"):
        path = clean.get(key)
        if path:
            try:
                os.makedirs(path, mode=0o750, exist_ok=True)
            except OSError as exc:
                return f"{key}: {exc}"
    current_key = config.session_key()
    new_key = clean["EQUIP_SESSION_KEY"]
    if os.path.abspath(current_key) != os.path.abspath(new_key):
        try:
            os.makedirs(os.path.dirname(new_key), mode=0o750, exist_ok=True)
            if os.path.isfile(current_key) and not os.path.exists(new_key):
                with open(current_key, "rb") as src, open(new_key, "wb") as dst:
                    dst.write(src.read())
                os.chmod(new_key, 0o600)
        except OSError as exc:
            return f"EQUIP_SESSION_KEY: {exc}"
    old_values = {key: config.env_value(key)[0] for key in keys}
    try:
        config.update_env(clean)
    except OSError as exc:
        return f".env: {exc}"
    err = _refresh_cron()
    if err:
        try:
            config.update_env(old_values)
        except OSError:
            pass
        return err
    return ""


def _restart_soon() -> None:
    """Даёт ответу уйти клиенту и перезапускает процесс с новым .env без простоя."""
    def later():
        time.sleep(2)
        try:
            os.execv(sys.executable, [sys.executable, os.path.abspath(__file__)] + sys.argv[1:])
        except OSError:
            os.kill(os.getpid(), signal.SIGTERM)
    threading.Thread(target=later, daemon=True).start()


def monitor_html(conn, unk_days: int = 1, unk_random: bool = False) -> str:
    offline = conn.execute("""SELECT id, name, model, sysname, ip, nasp, street, house, place,
                                     last_ok, last_try, last_error, status
                              FROM devices d WHERE COALESCE((SELECT alive FROM liveness WHERE kind='device' AND object_id=d.id), d.snmp_ok)=0
                              ORDER BY last_try DESC LIMIT 40""").fetchall()
    ev_total = conn.execute("SELECT COUNT(*) c FROM events").fetchone()["c"]
    ev_day = conn.execute("SELECT COUNT(*) c FROM events WHERE ts >= datetime('now','-1 day','localtime')").fetchone()["c"]
    counts = {k: conn.execute(q).fetchone()["c"] for k, q in {
        "devices": "SELECT COUNT(*) c FROM devices",
        "devices_ok": "SELECT COUNT(*) c FROM devices d WHERE COALESCE((SELECT alive FROM liveness WHERE kind='device' AND object_id=d.id), d.snmp_ok)=1",
        "ports": "SELECT COUNT(*) c FROM ports",
        "macs": "SELECT COUNT(*) c FROM mac_seen",
        "clients": "SELECT COUNT(DISTINCT COALESCE(NULLIF(ls,''), customer_id, name)) c FROM subscribers",
        "events": "SELECT COUNT(*) c FROM events",
    }.items()}

    out = ['<div class="infostrip">']
    offline_n = (counts["devices"] or 0) - (counts["devices_ok"] or 0)
    # Полоса отвечает только на «что сейчас не так», и каждый её элемент ведёт к списку:
    # счётчик, который выглядит нажимаемым и не нажимается, заставляет кликать впустую.
    items = [("Устройства", f'{counts["devices_ok"]} / {counts["devices"]}', "", "devices",
              "в сети / всего: ответ слоя живости"),
             ("Не в сети", offline_n, "alarm" if offline_n else "good", "devices?status=bad",
              "не отвечает на проверку живости: пинг или SNMP, смотря что стоит в поле «сенсор»"),
             ("Событий всего", counts["events"], "", "journal", "все события в журнале")]
    for label, val, cls, href, tip in items:
        inner = f'<span class="lab">{label}</span><span class="val">{val}</span>'
        out.append(f'<a class="item {cls}" href="{href}" title="{esc(tip)}">{inner}</a>')
    out.append("</div>")
    # Свежесть данных — отдельной мелкой строкой: «данные свежие?» — первый вопрос дежурного,
    # а проход сбора идёт дольше пяти минут, поэтому важно время самих данных, а не расписание.
    out.append(data_fresh_html(
        conn,
        extra_counts=(f'В справочнике: портов {counts["ports"]}, адресов {counts["macs"]}, '
                      f'абонентов {counts["clients"]}. Панель с '
                      f'{esc(time.strftime("%d.%m %H:%M", time.localtime(WEB_STARTED)))}.')))

    # Сначала кто молчит: это авария. Пометка магистрали — настройка, она ниже.
    out.append(f"<h2>Не в сети ({len(offline)})</h2>")
    out.append("<table><tr><th>Устройство</th><th>Адрес установки</th><th>Почему не в сети</th>"
               "<th>Последний ответ</th></tr>")
    for d in offline:
        addr = addr_line(d["nasp"], d["street"], d["house"], d["place"])
        st = (d["status"] or "").strip() or core.status_code(d["last_error"])
        cls = "warn" if st in ("auth", "bad_oid") else "bad"
        _try = fmt_dt(d["last_try"]) if d["last_try"] else "—"
        _why = core.status_text(st, d["last_error"])
        out.append(f"<tr><td><a href='device?id={d['id']}'>{esc(dlabel(d, ip=False))}</a>"
                   f"<div class='small mono'>{esc(d['ip'])}</div></td>"
                   f"<td class='small free'>{esc(addr)}</td>"
                   f"<td class='{cls}'><span title=\"{esc(_why)}\">"
                   f"{esc(status_short(st, d['last_error']))}</span></td>"
                   f"<td class='nowrap' title='последняя попытка: {esc(_try)}'>"
                   f"{esc(fmt_dt(d['last_ok']) if d['last_ok'] else 'ни разу')}</td></tr>")
    if not offline:
        out.append('<tr><td colspan="4" class="ok">все опрошенные устройства отвечают</td></tr>')
    out.append("</table>")

    # --- Что требует внимания: непомеченные магистрали и MAC, видимые в разных местах
    # Порты, через которые видно много MAC, но магистралью они не помечены: значит, пометку
    # потеряли, и «кто подключён» на этих устройствах будет врать.
    suspect = conn.execute(
        """SELECT d.id AS device_id, d.ip, d.name, d.model, d.sysname, d.nasp, d.street, d.house,
                  p.if_index, p.if_name,
                  p.if_descr, COALESCE(p.fdb_macs,0) n
             FROM ports p JOIN devices d ON d.id = p.device_id
            WHERE COALESCE(p.usage,'') <> 'uplink' AND COALESCE(p.fdb_macs,0) > ?
            ORDER BY COALESCE(p.fdb_macs,0) DESC LIMIT 60""", (MANY_MACS_WARN,)).fetchall()
    # Дубли MAC: один и тот же адрес виден сразу на нескольких абонентских портах. Так быть
    # не может — значит, где-то не помечен магистральный порт, и адреса с него продолжают
    # сниматься. Пометишь порт магистралью — сбор перестанет брать с него адреса, старые
    # удалит, и дубль пропадёт сам.
    multi = conn.execute(
        """SELECT m.mac, COUNT(*) places,
                  GROUP_CONCAT(DISTINCT d.ip || ':' || COALESCE(p.if_name, p.if_descr, m.if_index)) AS where_,
                  MAX(d.id) AS device_id
             FROM mac_seen m JOIN devices d ON d.id = m.device_id
             JOIN ports p ON p.device_id = m.device_id AND p.if_index = m.if_index
            WHERE COALESCE(m.behind_trunk,0) = 0
              AND COALESCE(p.usage,'') <> 'uplink'
            GROUP BY UPPER(m.mac) HAVING COUNT(*) > 1
            ORDER BY COUNT(*) DESC LIMIT 60""").fetchall()
    out.append('<div class="seclabel">Требует внимания</div>')
    if not suspect and not multi:
        out.append('<div class="card ok">Портов с забытой пометкой магистрали нет, и ни один MAC '
                   'не виден сразу в двух местах — размечено верно.</div>')
    if suspect:
        out.append(f'<h3>Не помечена магистраль — {len(suspect)} портов</h3>')
        # Объяснение — под значок: на странице «что сейчас не так» нужен факт, а не курс
        # (владелец: длинные пояснения держать в ⓘ, как на /bras и в карточке).
        out.append('<div class="small">Нужна пометка «магистраль» '
                   '<span class="info" title="Через эти порты видно много MAC-адресов, но '
                   'магистралью они не помечены: обычно это забытая пометка. Пока её нет, '
                   'абоненты с этих портов показываются как подключённые к устройству, и '
                   'наоборот — на этом устройстве не видно, кто где сидит на самом деле.">i</span>'
                   '</div>')
        out.append('<form method="post" action="monitor/uplinks">')
        out.append("<table><tr><th><input type='checkbox' id='pickall' title='выбрать все'></th>"
                   "<th>Устройство</th><th>IP</th><th>Порт</th><th>MAC на порту</th>"
                   "<th>Адрес</th></tr>")
        for r in suspect:
            addr = addr_line(r["nasp"], r["street"], r["house"])
            port = core.port_title(r["if_name"], r["if_descr"], r["if_index"])
            out.append(
                f'<tr><td><input type="checkbox" name="pick" value="{r["device_id"]}:{r["if_index"]}"></td>'
                f'<td><a href="device?id={r["device_id"]}">{esc(dlabel(r, ip=False))}</a></td>'
                f'<td class="mono">{esc(r["ip"])}</td>'
                f'<td class="mono">{esc(port)}</td><td><b>{r["n"]}</b></td>'
                f'<td class="small">{esc(addr)}</td></tr>')
        out.append("</table>")
        out.append('<div class="row" style="margin:6px 0 12px">'
                   '<button class="btn" onclick="return confirm(\'Пометить выбранные порты магистралью?\')">'
                   'Пометить выбранные</button></div></form>')
        out.append('<script>(function(){var a=document.getElementById("pickall");'
                   'if(a)a.addEventListener("change",function(){document.querySelectorAll('
                   '\'input[name="pick"]\').forEach(function(c){c.checked=a.checked;});});})();</script>')

    if multi:
        out.append(f'<h3>MAC виден в нескольких местах — {len(multi)}</h3>')
        cl_by_mac = clients_by_mac(conn)
        # ip -> id устройства, чтобы каждое место в списке было ссылкой: дубль нужно не прочитать,
        # а исправить (пометить магистральный порт), и попадать для этого надо в карточку.
        dev_by_ip = {d["ip"]: d["id"] for d in conn.execute("SELECT id, ip FROM devices")}
        out.append('<table><tr><th>MAC</th>'
                   '<th title="что это: абонент, камера, устройство сети">Объект</th>'
                   '<th title="номер договора и имя клиента">Имя</th>'
                   '<th>Мест</th><th>Где виден</th></tr>')
        for r in multi[:20]:
            cl = cl_by_mac.get((r["mac"] or "").upper())
            who = _who_cell(cl, r["mac"])
            plinks = []
            for x in str(r["where_"] or "").split(",")[:8]:
                x = x.strip()
                ip = x.split(":", 1)[0]
                did = dev_by_ip.get(ip)
                plinks.append(f'<a href="device?id={did}">{esc(x)}</a>' if did else esc(x))
            places = " · ".join(plinks)
            out.append(f'<tr><td class="mono">{esc(r["mac"])}</td>'
                       f'<td class="small">{esc(_owner_kind(cl))}</td><td>{who}</td>'
                       f'<td class="mono">{r["places"]}</td><td class="small">{places}</td></tr>')
        out.append('</table>')
        if len(multi) > 20:
            out.append(f'<div class="small">показаны первые 20 из {len(multi)}</div>')
        out.append('<div class="small">Где-то не помечен магистральный порт '
                   '<span class="info" title="Один MAC не может быть подключён сразу в двух местах: '
                   'значит, где-то не помечен магистральный порт — как только пометка появится, '
                   'адреса с него перестанут сниматься, а старые удалятся. Здесь только настоящие '
                   'порты доступа: адреса с магистралей не снимаем, а если адрес виден ещё и на '
                   'терминале — это нормально (за терминалом стоит коммутатор дома).">i</span></div>')


    # Неизвестные устройства за терминалами.
    # Адрес, который OLT видит за терминалом, но которого нет ни среди абонентов, ни среди наших
    # устройств. Так видно новое оборудование клиента: за каким терминалом он появился (серийник,
    # порт:ONU) и когда его увидели впервые. Случайные адреса телефонов (локально назначенные)
    # по умолчанию скрыты — иначе список тонет в них и смотреть его бесполезно.
    _since = f"datetime('now','localtime','-{unk_days} days')" if unk_days else "''"
    _rand = "" if unk_random else " AND SUBSTR(m.mac, 2, 1) NOT IN ('2','6','A','a','E','e')"
    _unk_where = f"""COALESCE(m.behind_trunk,0)=0
          AND m.device_id IN (SELECT DISTINCT device_id FROM onus)
          AND m.first_seen >= {_since}
          AND NOT EXISTS (SELECT 1 FROM clients c WHERE UPPER(c.mac)=UPPER(m.mac)){_rand}"""
    unk_n = conn.execute(f"SELECT COUNT(*) c FROM mac_seen m WHERE {_unk_where}").fetchone()["c"]
    unk = conn.execute(
        f"""SELECT m.mac, m.device_id, m.if_index, m.first_seen, m.last_seen, m.seen_count,
                   o.onu_no, o.pon_port, o.serial, o.onu_mac, o.status AS onu_status,
                   d.model, d.ip, d.sysname, d.name, pr.code AS pcode
              FROM mac_seen m
              JOIN devices d ON d.id = m.device_id
              LEFT JOIN profiles pr ON pr.id = d.profile_id
              LEFT JOIN onus o ON o.device_id = m.device_id AND o.onu_index = m.if_index
             WHERE {_unk_where}
             ORDER BY m.first_seen DESC, m.mac LIMIT 60""").fetchall()
    _unk_periods = [(1, "сутки"), (7, "7 дней"), (30, "месяц"), (0, "всё время")]
    out.append(f"<h2>Устройства за терминалами без владельца — {unk_n} "
               f"<span class=\"small\">({dict(_unk_periods).get(unk_days, str(unk_days) + ' дн')})</span></h2>")
    out.append('<div class="small">Новое оборудование за терминалами — адреса, которых нет ни '
               'среди абонентов, ни среди наших устройств '
               '<span class="info" title="Так видно новое оборудование клиента и новые терминалы: '
               'в строке — сам адрес, устройство и терминал (порт, номер терминала, серийник), '
               'а «Когда впервые» отвечает, когда он появился. Случайные адреса телефонов '
               '(локально назначенные) по умолчанию не показываем.">i</span></div>')
    _links = []
    for _d, _lab in _unk_periods:
        _url = f"monitor?unk={'all' if not _d else _d}" + ("&unk_rand=1" if unk_random else "")
        _links.append(f"<a href='{_url}'{' class=on' if _d == unk_days else ''}>{_lab}</a>")
    _rand_url = f"monitor?unk={'all' if not unk_days else unk_days}" + ("" if unk_random else "&unk_rand=1")
    _links.append(f"<a href='{_rand_url}'>{'скрыть случайные адреса' if unk_random else 'показать и случайные'}</a>")
    out.append('<div class="row" style="margin:8px 0; gap:10px">' + " · ".join(_links) + "</div>")
    if not unk:
        out.append('<div class="card ok">Незнакомых адресов за терминалами за это время не появилось.</div>')
    else:
        out.append("<table><tr><th>MAC</th><th title='когда адрес впервые появился за терминалом'>"
                   "Когда впервые</th><th>Устройство</th><th>Терминал</th>"
                   "<th title='когда адрес видели за терминалом в последний раз'>Видели</th></tr>")
        for u in unk:
            _term = (f'{esc(u["pon_port"])}:{u["onu_no"]}' if u["pon_port"] and u["onu_no"]
                     else f'индекс {u["if_index"]}')
            _ser = u["serial"] or u["onu_mac"] or ""
            out.append(
                f"<tr><td class='mono'>{esc(u['mac'])}</td>"
                f"<td class='nowrap'>{esc(fmt_dt(u['first_seen']))}</td>"
                f"<td><a href='device?id={u['device_id']}'>{esc(u['model'] or u['sysname'] or u['name'] or u['ip'])}</a>"
                f"<div class='small mono'>{esc(u['ip'])}</div></td>"
                f"<td><a href='port?device={u['device_id']}&amp;onu={u['if_index']}'>{esc(_term)}</a>"
                f"<div class='small mono'>{esc(_ser)}</div></td>"
                f"<td class='small'>{seen_cell(u['last_seen'])}</td></tr>")
        out.append("</table>")
        if unk_n > len(unk):
            out.append(f'<div class="small">Показаны первые {len(unk)} из {unk_n}.</div>')

    # Опросы и события переехали в отдельный раздел «Журнал»: здесь отвечают на вопрос «что
    # сейчас не так», а там — «что было». Иначе хвост страницы занимали 40 событий и таблица
    # опросов, и «требует внимания» терялось между ними.
    # Одна строка со ссылкой: всё остальное про «что было» живёт в самом журнале.
    out.append('<h2>Журнал</h2><div class="small">Что происходило на сети: опросы оборудования '
               f'и события изменений — <a href="journal">журнал</a> '
               f'({ev_day} событий за сутки, {ev_total} всего, время внутри — когда событие произошло).</div>')
    return "\n".join(out)


# Когда процесс панели поднялся: по этому времени дежурный видит, перезапускалась ли панель.
WEB_STARTED = time.time()

JOURNAL_PERIODS = (("1", "сутки"), ("3", "3 дня"), ("7", "неделю"), ("0", "всё время"))
JOURNAL_KINDS = (("", "все"), ("mac_moved", "MAC переехал"), ("mac_new", "MAC появился"),
                 ("device_down", "устройство не отвечает"), ("device_up", "устройство вернулось"),
                 ("port_down", "порт упал"))
JOURNAL_PER = 100
# Названия проходов сборщика и его служебные метки — по-человечески: «cron-1» оператору
# ничего не говорит, а «адреса и порты» говорит.
RUN_KINDS = {"mac": "адреса и порты", "olt": "терминалы (PON)"}


def _run_kind(kind: str) -> str:
    return RUN_KINDS.get((kind or "").strip(), (kind or "").strip())


def _run_note(note: str) -> str:
    n = (note or "").strip()
    if not n:
        return ""
    if n.startswith("cron"):
        return ""
    if n.startswith("manual"):
        return "запуск вручную"
    return n


def journal_html(conn, days: str = "1", kind: str = "", page: int = 1) -> str:
    """Журнал: что происходило на сети — опросы оборудования и события изменения.

    Отдельный раздел, а не низ «Мониторинга»: там отвечают на вопрос «что сейчас не так»,
    здесь — «что было». Поэтому первое, что видно, — период, а не сортировка: журнал читают
    сверху вниз, от свежего к старому, и сужают время, пока не найдут нужное.
    Пустой список событий — не поломка: сюда попадают только изменения, тогда как опрос идёт
    каждые 5 минут (адреса) и 15 минут (порты и терминалы). Что сбор работает, видно по
    таблице опросов ниже.
    """
    days = str(days or "1")
    kind = (kind or "").strip()
    _days = int(days) if days.isdigit() else 0

    def period_where() -> tuple[str, list]:
        if _days:
            return "e.ts >= datetime('now','localtime',?)", [f"-{_days} days"]
        return "", []

    # Счётчики по типам считаем внутри выбранного периода: иначе метка «MAC переехал: 400»
    # стоит рядом с выдачей из двух событий и читается как ошибка.
    wp, ap = period_where()
    by_kind = {r["kind"]: r["n"] for r in conn.execute(
        f"SELECT e.kind, COUNT(*) n FROM events e {'WHERE ' + wp if wp else ''} GROUP BY e.kind", ap)}
    total = sum(by_kind.values())
    ev_total = conn.execute("SELECT COUNT(*) c FROM events").fetchone()["c"]
    if kind:
        n_filtered = by_kind.get(kind, 0)
        where = (wp + " AND e.kind = ?") if wp else "e.kind = ?"
        args = ap + [kind]
    else:
        n_filtered = total
        where, args = wp, ap
    # Пропажи и возвраты в общей ленте — одна и та же пара строк десятки раз.
    # В «все» их не печатаем построчно: сводка по устройству стоит выше ленты.
    _fold_flap = kind in ("", "device_down", "device_up")
    if not kind:
        where = (where + " AND " if where else "") + "e.kind NOT IN ('device_down','device_up')"
        n_list = total - by_kind.get("device_down", 0) - by_kind.get("device_up", 0)
    else:
        n_list = n_filtered
    wsql = f"WHERE {where}" if where else ""

    per = JOURNAL_PER
    _list_n = n_list if not (kind in ("device_down", "device_up")) else 0
    page = min(max(1, int(page or 1)), max(1, -(-max(_list_n, 1) // per)))
    events = [] if kind in ("device_down", "device_up") else conn.execute(f"""SELECT e.*, d.name AS device_name, d.ip AS device_ip,
                                     d.model AS device_model, d.sysname AS device_sysname,
                                     p.if_name, p.if_descr, p.if_alias
                                FROM events e LEFT JOIN devices d ON d.id=e.device_id
                                LEFT JOIN ports p ON p.device_id=e.device_id AND p.if_index=e.if_index
                                {wsql}
                               ORDER BY e.id DESC LIMIT ? OFFSET ?""",
                          args + [per, (page - 1) * per]).fetchall()
    # Повторы одного события (MAC прыгает между терминалами) — одной строкой.
    if events:
        _seen_ev, _folded = {}, []
        for e in events:
            _key = (e["kind"], (e["mac"] or "").upper(), e["detail"] or "", e["device_id"])
            if _key in _seen_ev:
                _seen_ev[_key]["_n"] += 1
                continue
            _rec = dict(e)
            _rec["_n"] = 1
            _seen_ev[_key] = _rec
            _folded.append(_rec)
        events = _folded

    runs = conn.execute("SELECT * FROM runs ORDER BY id DESC LIMIT 20").fetchall()
    runs_total = conn.execute("SELECT COUNT(*) c FROM runs").fetchone()["c"]
    last_poll_at = conn.execute("SELECT MAX(started_at) t FROM runs").fetchone()["t"]
    offline_n = conn.execute("SELECT COUNT(*) c FROM devices d WHERE COALESCE((SELECT alive FROM liveness WHERE kind='device' AND object_id=d.id), d.snmp_ok)=0"
                             ).fetchone()["c"]

    # Тексты событий приходят из сборщика служебными: «ONU 16780832 -> 16780800», «No SNMP
    # response received before timeout». Оператору это ничего не говорит, поэтому переводим
    # в момент показа: английское — по словарю, индекс ONU — в номер терминала. Служебный
    # текст остаётся в подсказке: по нему ищут в логах и сверяют с устройством.
    _texts = {"No SNMP response received before timeout": "не ответило за отведённое время",
              "authorizationError": "не подошёл пароль (сообщество SNMP)"}
    _onu_cache: dict = {}

    def onu_name(device_id, idx) -> str:
        """«терминал 42» по индексу ONU из события: индекс оператору ничего не говорит."""
        if not idx:
            return ""
        key = (device_id, idx)
        if key not in _onu_cache:
            r = conn.execute("SELECT onu_no FROM onus WHERE device_id=? AND onu_index=?",
                             key).fetchone()
            _onu_cache[key] = f'терминал {r["onu_no"]}' if r and r["onu_no"] is not None else ""
        return _onu_cache[key]

    def detail_words(e) -> str:
        d = (e["detail"] or "").strip()
        m = re.fullmatch(r"ONU (\d+) -> (\d+)", d)
        if m:
            was = onu_name(e["device_id"], int(m.group(1))) or "неизвестно"
            now = onu_name(e["device_id"], int(m.group(2))) or "неизвестно"
            return f"переехал: {was} → {now}"
        return _texts.get(d, d)

    def jlink(**over) -> str:
        params = {"days": days, "kind": kind, "page": ""}
        params.update({k: str(v) for k, v in over.items()})
        q = urllib.parse.urlencode({k: v for k, v in params.items() if v not in ("", None)})
        return "journal?" + q if q else "journal"

    out = ['<div class="infostrip">']
    # Полоса не повторяет то, что видно ниже своим заголовком: число событий за период стоит
    # в заголовке списка, число опросов — в заголовке таблицы опросов. Число событий здесь
    # показываем только на видах с отбором, где его в заголовке нет как «всё время».
    items = []
    if kind:
        items.append((f'{dict(JOURNAL_KINDS).get(kind, kind)}', n_filtered, "", ""))
    if ev_total != total:
        items.append(("Всего событий", ev_total, "", jlink(days="0")))
    # «Сейчас не в сети» — единственное «сейчас» на этой странице; ведём в мониторинг,
    # где разобрано, кто и почему.
    items.append(("Сейчас не в сети", offline_n, "alarm" if offline_n else "good", "monitor"))
    for label, val, cls, href in items:
        inner = f'<span class="lab">{label}</span><span class="val">{val}</span>'
        out.append(f'<a class="item {cls}" href="{href}">{inner}</a>' if href
                   else f'<div class="item {cls}">{inner}</div>')
    out.append("</div>")
    out.append(data_fresh_html(conn))

    # Отбор: период и тип. Ссылками, а не полями формы: журнал смотрят «за сутки / за неделю»
    # одним нажатием, и адрес такого вида можно переслать коллеге.
    out.append('<div class="chips" style="margin:12px 0 6px"><span class="small">Период:</span>')
    for v, lab in JOURNAL_PERIODS:
        out.append(f'<a class="chip{" on" if v == days else ""}" href="{jlink(days=v)}">{lab}</a>')
    out.append('<span class="small" style="margin-left:8px">Тип:</span>')
    for v, lab in JOURNAL_KINDS:
        n = by_kind.get(v, 0) if v else total
        # Метка с нулём за выбранный период только занимает место в строке. Показываем её,
        # лишь когда по ней что-то есть или когда она уже выбрана (чтобы можно было снять).
        if v and not n and v != kind:
            continue
        out.append(f'<a class="chip{" on" if v == kind else ""}" href="{jlink(kind=v, page="")}">'
                   f'{lab} <b>({n})</b></a>')
    if kind:
        out.append(f'<a class="chip" href="{jlink(kind="")}" title="показать все типы">✕ тип</a>')
    out.append('</div>')

    if _fold_flap and (by_kind.get("device_down") or by_kind.get("device_up")):
        flap_where, flap_args = period_where()
        flap_sql = "e.kind IN ('device_down','device_up')"
        if kind in ("device_down", "device_up"):
            flap_sql = "e.kind = ?"
            flap_args = flap_args + [kind]
        if flap_where:
            flap_where = flap_where + " AND " + flap_sql
        else:
            flap_where = flap_sql
        flaps = conn.execute(
            f"""SELECT e.device_id,
                       SUM(e.kind='device_down') downs, SUM(e.kind='device_up') ups,
                       MIN(e.ts) t0, MAX(e.ts) t1,
                       d.name AS device_name, d.ip AS device_ip,
                       d.model AS device_model, d.sysname AS device_sysname
                  FROM events e LEFT JOIN devices d ON d.id = e.device_id
                 WHERE {flap_where}
                 GROUP BY e.device_id
                 ORDER BY downs DESC, t1 DESC""", flap_args).fetchall()
        shown = flaps[:40]
        out.append(f"<h2>Пропадали и возвращались ({len(flaps)})</h2>")
        out.append("<table><tr><th>Устройство</th><th>Что было</th>"
                   "<th>С</th><th>Последний раз</th></tr>")
        for e in shown:
            bits = []
            if e["downs"]:
                bits.append(f"падений: {e['downs']}")
            if e["ups"]:
                bits.append(f"возвратов: {e['ups']}")
            out.append(f"<tr><td><a href='device?id={e['device_id']}'>{esc(dlabel(e, ip=False))}</a>"
                       f"<div class='small mono'>{esc(e['device_ip'] or '')}</div></td>"
                       f"<td>{esc(' · '.join(bits))}</td>"
                       f"<td class='small nowrap'>{esc(fmt_dt(e['t0']))}</td>"
                       f"<td class='small nowrap'>{esc(fmt_dt(e['t1']))}</td></tr>")
        out.append("</table>")
        if len(flaps) > len(shown):
            out.append(f'<div class="small">Показаны {len(shown)} из {len(flaps)} — '
                       'те, что пропадали чаще.</div>')

    if kind not in ("device_down", "device_up"):
        out.append(f"<h2>События{' — ' + dict(JOURNAL_KINDS).get(kind, kind) if kind else ''} "
                   f"({n_list})</h2>")
        if not kind and _fold_flap:
            out.append('<div class="small">Пропажи и возвраты устройств — в сводке выше. '
                       'Здесь только переезды адресов и новые адреса.</div>')
    if kind in ("device_down", "device_up"):
        pass
    elif not events:
        out.append('<div class="card small">За этот период изменений не было. Это нормально: '
                   'событие — это переезд MAC на другой порт, пропажа или возврат устройства. '
                   'Что опрос идёт, видно по последней проверке ниже.</div>')
    else:
        # Порт относится к устройству и стоит под его именем: отдельный столбец уводил
        # таблицу за правый край ради значения в одно слово.
        _ev_th = "" if kind else "<th>Событие</th>"
        out.append(f"<table><tr><th>Время</th>{_ev_th}<th>MAC</th><th>Устройство, порт</th>"
                   "<th>Детали</th></tr>")
        kinds = dict(JOURNAL_KINDS)
        who_by_mac = clients_by_mac(conn) if any(e["mac"] for e in events) else {}
        for e in events:
            port = (core.port_title(e["if_name"], e["if_descr"], e["if_index"]) if e["if_index"]
                    else "")
            # core.port_title отдаёт «индекс N», когда порта нет в таблице портов, а на PON
            # по этому индексу стоит терминал. Показываем терминал, индекс — в подсказке.
            if e["if_index"] and (port.lower().startswith("индекс") or not port):
                port = onu_name(e["device_id"], e["if_index"]) or "не определён"
            # Служебный индекс — в подсказке столбца: по нему сверяются с устройством и логами.
            _idx_tip = f"индекс {e['if_index']}" if e["if_index"] else ""
            _mac = e["mac"] or ""
            _who = _who_cell(who_by_mac.get(_mac.upper()), _mac) if _mac else ""
            _who_html = f"<div class='small'>{_who}</div>" if _who else ""
            _times = f" <span class='small'>×{e['_n']}</span>" if e.get("_n", 1) > 1 else ""
            _ev_td = ("" if kind else f"<td>{esc(kinds.get(e['kind'], e['kind']))}{_times}</td>")
            out.append(f"<tr><td class='small nowrap'>{esc(fmt_dt(e['ts']) or e['ts'])}</td>"
                       + _ev_td +
                       f"<td class='mono'>{esc(_mac)}{_who_html}</td>"
                       f"<td>{esc(dlabel(e, ip=False))} "
                       f"<span class='small mono'>{esc(e['device_ip'] or '')}</span>"
                       f"<div class='small mono' title='{esc(_idx_tip)}'>{esc(port)}</div></td>"
                       f"<td class='small free' title='{esc(e['detail'] or '')}'>"
                       f"{esc(detail_words(e))}</td></tr>")
        out.append("</table>")
        out.append(_pager({"days": days, "kind": kind}, "page", page, per, n_list,
                          path="journal"))

    out.append("<h2>Опросы оборудования</h2>")
    # Столбец назывался «Начало», но в данных время начала прохода равно времени окончания
    # (пишется одна метка), поэтому показываем её как «Завершён» — иначе давний проход
    # выглядел как только что начавшийся.
    out.append("<table><tr><th title='когда проход закончился; столбец «Секунд» — сколько "
               "он шёл'>Завершён</th><th>Что собирали</th><th>Устройств</th><th>Ответили</th>"
               "<th>MAC</th><th>Событий</th><th>Секунд</th><th>Примечание</th></tr>")
    for r in runs:
        ok = "" if (r["devices_ok"] or 0) == (r["devices_total"] or 0) else " class='warn'"
        out.append(f"<tr><td class='nowrap'>{esc(fmt_dt(r['finished_at'] or r['started_at']))}</td>"
                   f"<td>{esc(_run_kind(r['kind']))}</td><td>{esc(r['devices_total'])}</td>"
                   f"<td{ok}>{esc(r['devices_ok'])}</td><td>{esc(r['macs_seen'])}</td>"
                   f"<td>{esc(r['events'])}</td><td>{esc(r['duration_s'])}</td>"
                   f"<td class='small'>{esc(_run_note(r['note']))}</td></tr>")
    out.append("</table>")
    if runs_total > len(runs):
        out.append(f'<div class="small">Показаны последние {len(runs)} из {runs_total} за всё время. '
                   f'Последняя проверка — {esc(fmt_dt(last_poll_at) if last_poll_at else "не было")}.</div>')
    return "\n".join(out)


def save_device(conn, form: dict) -> tuple[bool, str, int]:
    """Сохранение устройства из формы (добавление или правка)."""
    def one(key, default=""):
        v = form.get(key)
        # Пустой список (галочка не отправлена) и отсутствие поля — одно и то же:
        # без этого защитного шага список без элементов валил сохранение формы.
        if isinstance(v, list):
            v = v[0] if v else None
        return v if v is not None else default

    def many(key) -> list:
        v = form.get(key)
        if v is None:
            return []
        return [str(x).strip() for x in (v if isinstance(v, list) else [v]) if str(x).strip()]

    did = int(one("id", "0") or 0)
    name = one("name").strip() or None      # имя приходит из SNMP, руками не вводится
    ip = one("ip").strip()
    if not re.match(r"^\d{1,3}(\.\d{1,3}){3}$", ip):
        return False, "IP адрес выглядит неправильно", did
    if not all(0 <= int(p) <= 255 for p in ip.split(".")):
        return False, "в IP адресе есть число больше 255", did
    community = one("community").strip()
    if not community:
        if did:
            old_c = conn.execute("SELECT community FROM devices WHERE id=?", (did,)).fetchone()
            community = ((old_c["community"] if old_c else None) or "public")
        else:
            community = "public"
    try:
        version = int(one("snmp_version", "2") or 2)
    except ValueError:
        version = 2
    profile_code = (one("profile_code") or one("profile")).strip()
    profile_id = None
    if profile_code:
        row = conn.execute("SELECT id FROM profiles WHERE code=?", (profile_code,)).fetchone()
        profile_id = row["id"] if row else None
    # Профиль PON — часть профиля устройства: если выбран PON-профиль, запоминаем его код
    # в devices.pon_profile (по нему опрос ищет таблицы ONU); для прочих профилей — пусто,
    # и тогда вендорский профиль определится пробой при опросе.
    kind_row = conn.execute("SELECT kind FROM profiles WHERE code=?", (profile_code,)).fetchone() \
        if profile_code else None
    pon_profile = (profile_code if (kind_row and (kind_row["kind"] or "") == "pon")
                   else (one("pon_profile").strip() or None))
    # аплинки выбираются галочками на портах (плюс свободное поле для портов без опроса)
    uplink_parts = many("uplink") + many("uplink_extra")
    seen_up, uplink_clean = set(), []
    for part in uplink_parts:
        part = part.strip().replace(" ", "")
        for piece in part.split(","):
            if piece and piece not in seen_up:
                seen_up.add(piece)
                uplink_clean.append(piece)
    if did and not name:
        name = None                          # при правке пустое имя не затирает то, что дал SNMP
    if not profile_code:
        profile_id = None                    # профиль подбирается по SNMP, из формы не приходит
    fields = dict(
        name=name, ip=ip, community=community, snmp_version=version, profile_id=profile_id,
        pon_profile=pon_profile,
        uplink=",".join(uplink_clean) or None, nasp=one("nasp").strip() or None,
        street=one("street").strip() or None, house=one("house").strip() or None,
        place=one("place").strip() or None, note=one("note").strip() or None,
        collect_mac=1 if one("collect_mac") else 0,
        monitor=1 if one("monitor") else 0,
        # Сенсор состояния: галочка — проверять доступность пингом, без галочки — только SNMP
        # (пишем значение явно, а не пусто: так видно, что выбор сделан осознанно).
        sensor=core.SENSOR_PING if one("sensor_ping") else core.SENSOR_SNMP,
        updated_at=now(),
    )
    # Терминалы-магистрали текстом из формы; нет поля — значение не трогаем.
    if form.get("onu_uplink") is not None:
        _pairs = core.parse_onu_marks(one("onu_uplink"))
        fields["onu_uplink"] = ",".join(f"{p}:{o}" for p, o in _pairs) or None
    # Шейпер (лимит скорости абонентам по тарифу): галочка есть только у голов PON — и то
    # же самое правило здесь. Форма другого устройства поле не трогает, иначе флаг слетал бы
    # от любой правки карточки.
    if kind_row and (kind_row["kind"] or "") == "pon":
        fields["shaper"] = 1 if one("shaper") else 0
    elif did:
        cur_shaper = conn.execute("SELECT shaper FROM devices WHERE id=?", (did,)).fetchone()
        if cur_shaper is not None and cur_shaper["shaper"]:
            fields["shaper"] = 1 if one("shaper") else 0
    # Доступ к устройству: протокол и логин лежат в базе, пароль — в файле секрета (600).
    # Пароль хранится в базе (devices.access_password). Пустое поле = «не менять», иначе
    # каждое сохранение формы затирало бы пароль. Протокол «нет» = доступа у устройства нет.
    access_proto = (one("access_proto") or "").strip().lower()
    access_login = one("access_login").strip()
    access_password = one("access_password")
    fields["access_proto"] = access_proto or None
    old = conn.execute("SELECT ip, access_login, access_proto, access_password FROM devices WHERE id=?",
                       (did,)).fetchone() if did else None
    no_access = not access_proto or access_proto not in access.PROTO_CODES
    creds_changed = bool(old and (access_login != (old["access_login"] or "")
                                  or (access_proto or None) != (old["access_proto"] or None))) \
        or bool(access_password)
    if no_access:
        # «нет» в списке протоколов: доступ у устройства не заводим
        fields["access_login"] = None
        fields["access_password"] = None
        creds_changed = bool(old and (old["access_login"] or old["access_password"]))
    else:
        fields["access_login"] = access_login or None
        if access_password:
            fields["access_password"] = access_password
        elif not old:
            fields["access_password"] = None       # новое устройство, пароль не задан
        # пустое поле у существующего устройства — пароль оставляем как есть
    if creds_changed:
        fields["access_ok"] = None
        fields["access_checked_at"] = None
        fields["access_note"] = None
    dup = conn.execute("SELECT id, name FROM devices WHERE ip=? AND id<>?", (ip, did)).fetchone()
    if dup:
        return False, f"устройство с таким IP уже есть: {dlabel(dup)} (id {dup['id']})", did
    if did:
        if fields.get("name") is None:
            fields.pop("name")              # имя из SNMP не затираем пустым значением из формы
        if fields.get("profile_id") is None:
            fields.pop("profile_id")        # профиль оставляем тот, что подобрал опрос
        sets = ", ".join(f"{k}=:{k}" for k in fields)
        conn.execute(f"UPDATE devices SET {sets} WHERE id=:did", {**fields, "did": did})
        # Порты-аплинки помечаем сразу по карточке: иначе список в карточке и отметки
        # на портах расходятся (например, порт 50 остаётся «абонентским»).
        up_now = [p.strip() for p in (fields["uplink"] or "").split(",") if p.strip()]
        placeholders = ",".join("?" * len(up_now)) if up_now else "NULL"
        if up_now:
            conn.execute(f"UPDATE ports SET usage='uplink', updated_at=? WHERE device_id=? "
                         f"AND CAST(if_index AS TEXT) IN ({placeholders})", (now(), did, *up_now))
            # MAC-адреса абонентов с аплинк-портов в базе не держим: при пометке порта
            # магистралью убираем их и оставляем только число увиденных (ports.fdb_macs).
            conn.execute(f"""DELETE FROM mac_seen WHERE device_id=? AND CAST(if_index AS TEXT) IN ({placeholders})
                             AND REPLACE(REPLACE(UPPER(mac),':',''),'-','') NOT IN
                                 (SELECT REPLACE(REPLACE(REPLACE(UPPER(base_mac),'0X',''),':',''),'-','')
                                    FROM devices WHERE base_mac IS NOT NULL)""", (did, *up_now))
            conn.execute(f"""UPDATE ports SET fdb_macs=(SELECT COUNT(*) FROM mac_seen m
                                 WHERE m.device_id=ports.device_id AND m.if_index=ports.if_index)
                             WHERE device_id=? AND CAST(if_index AS TEXT) IN ({placeholders})
                               AND (fdb_macs IS NULL OR fdb_macs=0)""", (did, *up_now))
        conn.execute(f"UPDATE ports SET usage='unknown', updated_at=? WHERE device_id=? AND usage='uplink' "
                     + (f"AND CAST(if_index AS TEXT) NOT IN ({placeholders})" if up_now else ""),
                     (now(), did, *up_now))
        # С магистралей адреса не храним.
        for onu_idx in core.onu_uplink_indexes(conn, did):
            conn.execute("DELETE FROM mac_seen WHERE device_id=? AND if_index=?", (did, onu_idx))
            conn.execute("DELETE FROM mac_history WHERE device_id=? AND if_index=?", (did, onu_idx))
    else:
        fields["name"] = fields.get("name") or ip   # name NOT NULL: у нового устройства до опроса это IP
        cols = ", ".join(fields)
        marks = ", ".join(f":{k}" for k in fields)
        cur = conn.execute(f"INSERT INTO devices({cols}) VALUES({marks})", fields)
        did = cur.lastrowid
    # адрес указан человеком — закрепляем привязку к справочнику биллинга.
    # Такая привязка помечена как ручная: ночная синхронизация её не перезаписывает.
    if fields["nasp"] and fields["street"] and fields["house"]:
        cat = conn.execute("""SELECT id FROM addr_address
                              WHERE nasp=? AND street=? AND house=?
                              ORDER BY (flat IS NOT NULL), mountpoint DESC, id LIMIT 1""",
                           (fields["nasp"], fields["street"], fields["house"])).fetchone()
        if cat:
            conn.execute("DELETE FROM device_address WHERE device_id=? AND source<>'auto_by_147_address'",
                         (did,))
            conn.execute("""INSERT OR REPLACE INTO device_address(device_id, address_id, source,
                                                                  confidence, matched_at)
                            VALUES(?,?,?,?,?)""",
                         (did, cat["id"], "карточка устройства", "high", now()))
        else:
            # Адрес введён свой, в справочнике такого нет: убираем старую автоматическую
            # привязку, иначе в карточке остаётся прежний адрес и кажется, что не сохранилось.
            conn.execute("DELETE FROM device_address WHERE device_id=? AND source='auto_by_147_address'",
                         (did,))
            conn.commit()
            return (True, "устройство сохранено, но адреса нет в справочнике биллинга — "
                          "привязка к справочнику не сделана (в карточке показан введённый адрес)", did)
    conn.commit()
    return True, "", did


MANY_MACS = 20          # столько MAC на порту означает, что это магистраль, а не абонентский порт
# Отдельный порог для списка «требует внимания». С прежним порогом 20 в мониторинге было пусто
# (в базе максимум 16 адресов на порту), поэтому портов с забытой пометкой никто не видел.
MANY_MACS_WARN = 5


def access_kind(r) -> str:
    """Что это за место, где виден MAC.

    access — абонентский порт (единицы MAC), pon — привязка к ONU на OLT (самое точное),
    uplink — порт помечен магистралью, many — магистралью не помечен, но через него видно
    много MAC. Последнее — не «транзит», а забытая пометка аплинка: MAC не может быть
    подключён сразу в нескольких местах одного сегмента.
    """
    if int(r["if_index"] or 0) == core.TERMINAL_PORT:
        return "terminal"          # сам мост: адрес терминируется на устройстве, порта у него нет
    if r["behind_trunk"]:
        return "behind"            # виден только через магистраль: сохранили, чтобы абонент нашёлся
    if (r["usage"] or "") == "uplink":
        return "uplink"
    if r["onu_mac"] or r["onu_serial"] or r["onu_no"]:
        return "pon"
    if (r["port_macs"] or 0) > MANY_MACS:
        return "many"
    return "access"


def split_places(locs: list) -> tuple[list, list]:
    """Делит места, где виден MAC, на точку подключения и на «здесь забыт аплинк»."""
    good = [r for r in locs if access_kind(r) in ("access", "pon")]
    suspect = [r for r in locs if access_kind(r) in ("uplink", "many")]
    terminal = [r for r in locs if access_kind(r) == "terminal"]
    if not good and locs:                       # абонентского порта нет — берём самый «узкий»
        best = min(locs, key=lambda r: (r["port_macs"] or 0))
        good = [best]
        suspect = [r for r in locs if r is not best]
    return good, suspect


def _days_between(first, last) -> int:
    """Сколько суток между двумя датами из базы (текст «2026-09-28 10:55:28»)."""
    def _d(v):
        try:
            return datetime.datetime.strptime(str(v)[:19], "%Y-%m-%d %H:%M:%S")
        except ValueError:
            return None
    a, b = _d(first), _d(last)
    return max(0, (b - a).days) if a and b else 0


def fmt_dt(value, with_time: bool = True) -> str:
    """Дата из базы -> «28.09 23:30» (или «28.09»).

    В базе всё лежит в машинном виде («2026-09-28 23:30:27») — на экране это лишние символы,
    а обрезка строки давала «09-28 23:28», что читается как месяц-день.
    """
    text = str(value or "")
    if len(text) < 10 or text[4] != "-" or text[7] != "-":
        return text
    day = f"{text[8:10]}.{text[5:7]}"
    if with_time and len(text) >= 16:
        return f"{day} {text[11:16]}"
    return day


def fmt_phone(value: str | None) -> str:
    """Телефон из биллинга → «8 911 214-57-60».

    В Феликсе номер лежит кучей цифр («9112145760» или «79112145760») — так его не набрать
    и не продиктовать. Код страны не показываем: поддержка звонит как с городской, через 8.
    """
    raw = (value or "").strip()
    digits = searchq.norm_phone(raw)
    if len(digits) == 11 and digits[0] in "78":
        digits = digits[1:]
    if len(digits) == 10 and digits[0] == "9":
        return f"8 {digits[:3]} {digits[3:6]}-{digits[6:8]}-{digits[8:]}"
    return raw


def phone_html(value: str | None) -> str:
    """Телефон ссылкой tel: — с рабочего места с софтфоном можно набрать сразу."""
    pretty = fmt_phone(value)
    if not pretty:
        return ""
    digits = searchq.norm_phone(value or "")
    if len(digits) == 11 and digits[0] in "78":
        tel = "+7" + digits[1:]
    elif len(digits) == 10 and digits[0] == "9":
        tel = "+7" + digits
    else:
        return esc(pretty)
    return f'<a href="tel:{tel}" title="позвонить">{esc(pretty)}</a>'


def tidy_status(value: str | None) -> str:
    """Статус биллинга без лишних пробелов: «Финансовая блокировка ( 36 дней )»."""
    text = re.sub(r"\s+", " ", (value or "").strip())
    return text.replace("( ", "(").replace(" )", ")")


def fmt_uptime(seconds) -> str:
    """1234567 -> «14 дн 6 ч 56 мин». Аптайм устройства показывает, когда оно последний раз перезагружалось."""
    if not seconds:
        return "—"
    seconds = int(seconds)
    days, rest = divmod(seconds, 86400)
    hours, rest = divmod(rest, 3600)
    mins = rest // 60
    parts = []
    if days:
        parts.append(f"{days} дн")
    if hours or days:
        parts.append(f"{hours} ч")
    parts.append(f"{mins} мин")
    return " ".join(parts)


def unix_ts_to_str(ticks) -> str:
    """ifLastChange приходит в сотых долях секунды от старта устройства — показываем как «назад»."""
    return f"{ticks / 100 / 86400:.1f} дн назад" if ticks else ""


def poll_now(device_id: int) -> tuple[bool, str]:
    """Опрос устройства по кнопке «опросить сейчас» — здесь и сейчас, без очереди.

    Раньше задача клалась в poll_queue, её разбирал poll_worker.py (по крону или сразу), а
    страница самообновлялась, пока опрос идёт. Владелец решил иначе: опрос идёт прямо в этом
    запросе, страница отдаётся уже с новыми данными — никакого «обновится через минуту».

    Выбор сборщика: у OLT терминалы и адреса за ними снимает olt.py (обычный сбор портов их не
    знает), поэтому для PON запускаются оба — как было и в воркере. Возвращаем (получилось ли,
    последняя строка сборщиков).
    """
    conn = core.connect()
    try:
        dev = conn.execute("""SELECT d.ip, COALESCE(p.kind,'') AS kind
                              FROM devices d LEFT JOIN profiles p ON p.id=d.profile_id
                              WHERE d.id=?""", (device_id,)).fetchone()
    finally:
        conn.close()
    if not dev or not dev["ip"]:
        return False, "устройство не найдено или без адреса"

    tails: list[str] = []
    ok = True
    scripts = [COLLECT]
    if dev["kind"] == "pon":
        scripts.insert(0, OLT)
    for script in scripts:
        try:
            res = subprocess.run([sys.executable, script, "--ip", dev["ip"],
                                  "--note", "по запросу из интерфейса"],
                                 capture_output=True, text=True, timeout=POLL_TIMEOUT)
        except subprocess.TimeoutExpired:
            tails.append(f"{os.path.basename(script)}: не завершился за {POLL_TIMEOUT // 60} мин")
            ok = False
            continue
        except OSError as exc:
            tails.append(f"{os.path.basename(script)}: не запустился ({type(exc).__name__})")
            ok = False
            continue
        out = (res.stdout or "").strip().splitlines()
        err = (res.stderr or "").strip().splitlines()
        tails.append(out[-1] if out else (err[-1] if err else ""))
        if res.returncode != 0 or "НЕТ ОТВЕТА" in (res.stdout or ""):
            ok = False
    return ok, " | ".join(t for t in tails if t)[:300]


def clients_by_mac(conn) -> dict:
    """Карта MAC -> владелец: абонент из биллинга или наше устройство из справочника.

    Устройства (камеры, регистраторы, коммутаторы) живут на той же сети, что и абоненты,
    поэтому в любом месте, где показывается MAC, должно быть видно устройство, а не пустой
    адрес: иначе поддержка по порту не понимает, чей это MAC.
    """
    m = {}
    for c in conn.execute("""SELECT c.mac, c.params_id, c.account_id, c.customer_id,
                                    COALESCE(s.name, c.name) who_name,
                                    COALESCE(s.ls, c.ls) who_ls,
                                    COALESCE(s.address, c.address) who_address
                             FROM clients c LEFT JOIN subscribers s ON s.customer_id=c.customer_id
                             WHERE c.mac IS NOT NULL"""):
        m.setdefault((c["mac"] or "").upper(), c)
    # Абонент из биллинга главнее: если MAC есть и там, и в справочнике, показываем абонента.
    try:
        reg.ensure_assets(conn)
        for a in conn.execute("SELECT * FROM assets WHERE COALESCE(mac,'')<>''"):
            key = (a["mac"] or "").strip().upper()
            if not key or key in m:
                continue
            addr = ", ".join(x for x in (a["nasp"], a["street"], a["house"], a["place"]) if x)
            m[key] = {
                "mac": key, "params_id": None, "account_id": None, "customer_id": None,
                "who_name": a["name"] or a["model"] or a["kind"] or a["ip"] or key,
                "who_ls": None, "who_address": addr,
                "is_asset": True, "asset_id": a["id"], "asset_kind": a["kind"] or "устройство",
                "asset_ip": a["ip"] or "", "asset_model": a["model"] or "",
            }
    except Exception:
        pass
    return m


def _is_asset(who) -> bool:
    """Запись из справочника устройств, а не абонент биллинга (строки sqlite не имеют .get)."""
    try:
        return bool(who["is_asset"])
    except (KeyError, IndexError, TypeError):
        return False


def _owner_kind(who) -> str:
    """Кто это: абонент биллинга, камера/коммутатор из справочника или неизвестный MAC.

    Владелец: MAC, которого нет ни в биллинге, ни в справочнике, подписываем просто
    «неизвестное» — слово «устройство» в столбце «Объект» только удлиняло строку.
    """
    if not who:
        return "неизвестное"
    if _is_asset(who):
        return who["asset_kind"] or "устройство"
    return "абонент"


def _who_cell(who, mac: str) -> str:
    """Столбец «Имя»: номер договора и имя клиента одной строкой, у устройства — название.

    Общее правило для всех списков, где виден владелец MAC. Иначе в одном месте «ЛС 1234»
    стоит под ФИО, в другом — той же строкой, и таблицы начинают выглядеть по-разному.
    """
    if not who:
        return '<span class="small">без владельца</span>'
    if _is_asset(who):
        tip = " · ".join(x for x in (who["asset_kind"], who["asset_ip"],
                                     addr_clean_text(who["who_address"])) if x)
        return (f'<a href="asset/edit?id={who["asset_id"]}" title="{esc(tip)}">'
                f'{esc(who["who_name"] or mac)}</a>')
    # Ссылка — имя клиента; номер договора в конце, серым и без ссылки (владелец: «он не
    # должен быть кликабельным»), чтобы клик всегда вёл в карточку абонента.
    link = (f'client?params_id={who["params_id"]}' if who["params_id"]
            else f'client?mac={urllib.parse.quote(mac)}')
    txt = (f'<a href="{link}"><b>{esc(who["who_name"] or mac)}</b></a>'
           + (f' <span class="small">ЛС {esc(who["who_ls"])}</span>' if who["who_ls"] else ""))
    return txt


ONU_FIELDS = """o.onu_index, o.onu_mac, o.serial, o.status, o.pon_port, o.onu_no,
                o.first_seen, o.last_seen, o.distance_m, o.uptime_s,
                o.copper_status, o.copper_speed, o.rx_power, o.tx_power,
                o.last_down, o.last_down_at,
                (SELECT m.mac FROM mac_seen m
                  WHERE m.device_id=o.device_id AND m.if_index=o.onu_index
                  ORDER BY m.last_seen DESC LIMIT 1) AS client_mac,
                (SELECT p.code FROM profiles p JOIN devices dd ON dd.profile_id = p.id
                  WHERE dd.id = o.device_id) AS pcode"""


def onu_uplinks(conn, device_id: int) -> set[int]:
    """Индексы ONU из `devices.onu_uplink` (`5:41`)."""
    try:
        return core.onu_uplink_indexes(conn, device_id)
    except sqlite3.OperationalError:
        return set()


def onu_rows(conn, device_id: int, flt: str = "", limit: int = 0):
    """ONU этого OLT и ВСЕ объекты за каждой: абонент, камеры, устройства сети.

    Раньше за терминалом показывали одного владельца — первого, чей MAC нашёлся. За одной
    ONU может сидеть и абонент, и камеры, и коммутатор: владелец просил, «чтобы и камеры
    сюда попадали тоже». Поэтому собираем все MAC, видимые на интерфейсе терминала, и
    раскладываем их на абонентов биллинга и устройства из справочника.
    """
    rows = conn.execute(f"""SELECT {ONU_FIELDS} FROM onus o WHERE o.device_id=?
                            ORDER BY o.onu_index""", (device_id,)).fetchall()
    ups = onu_uplinks(conn, device_id)
    clients = clients_by_mac(conn)
    # MAC по каждому терминалу — одним запросом на устройство, а не по одному на ONU:
    # у крупной OLT терминалов сотни, и запрос на каждый заметно тормозит карточку.
    macs_on: dict[int, list[str]] = {}
    for m in conn.execute("""SELECT m.if_index, m.mac FROM mac_seen m
                              JOIN onus o ON o.device_id = m.device_id AND o.onu_index = m.if_index
                             WHERE m.device_id=?""", (device_id,)):
        macs_on.setdefault(m["if_index"], []).append(m["mac"])
    # Имена терминалов — по истории мест за срок хранения (90 дней): адрес, который у нас
    # уже был, остаётся привязан к своему терминалу, даже когда сейчас его не видно.
    hist_on: dict[int, list[dict]] = {}
    try:
        days = core.mac_keep_days(conn)
        for h in conn.execute("""SELECT h.if_index, h.mac FROM mac_history h
                                  WHERE h.device_id=? AND h.last_seen > datetime('now', ?)
                                  ORDER BY h.last_seen DESC""", (device_id, f"-{days} days")):
            c = clients.get((h["mac"] or "").upper())
            if c:
                hist_on.setdefault(h["if_index"], []).append(c)
    except sqlite3.OperationalError:
        pass        # истории ещё нет — работаем по снимку MAC
    out = []
    for r in rows:
        rec = dict(r)
        objs, seen = [], set()
        for mac in macs_on.get(r["onu_index"], []):
            key = (mac or "").upper()
            c = clients.get(key)
            if not c or key in seen:
                continue
            seen.add(key)
            objs.append(c)
        # За терминалом адресов не видно (не в работе) — пробуем его собственный MAC.
        if not objs:
            c = clients.get((r["client_mac"] or "").upper()) or clients.get((r["onu_mac"] or "").upper())
            if c:
                objs.append(c)
        # Снимок MAC молчит — берём владельца из истории мест (до 90 дней), самого свежего.
        if not objs:
            c = next((c for c in hist_on.get(r["onu_index"], [])), None)
            if c:
                objs.append(c)
        rec["objects"] = objs
        rec["subs"] = [o for o in objs if not _is_asset(o)]
        rec["assets"] = [o for o in objs if _is_asset(o)]
        rec["uplink"] = r["onu_index"] in ups
        # «Кто за терминалом» для столбца «Адрес»: абонент важнее устройства.
        main = rec["subs"][0] if rec["subs"] else (objs[0] if objs else None)
        rec["who_name"] = main["who_name"] if main else None
        rec["who_ls"] = main["who_ls"] if main else None
        rec["who_address"] = main["who_address"] if main else None
        rec["params_id"] = main["params_id"] if main else None
        rec["account_id"] = main["account_id"] if main else None
        if flt:
            hay = " ".join(str(x or "") for x in (rec["serial"], rec["onu_mac"], rec["pon_port"],
                                                  rec["onu_no"], rec["who_name"], rec["who_ls"],
                                                  rec["who_address"]) if x)
            hay += " " + " ".join(f'{o["who_name"] or ""} {o["who_ls"] or ""}' for o in objs)
            if flt.lower() not in hay.lower():
                continue
        out.append(rec)
    # Время последнего наблюдения клиента, а не терминала: у абонента бывает несколько MAC,
    # берём самый свежий. Один запрос на все ONU, чтобы карточка крупной OLT не тормозила.
    client_macs = {str(o["mac"]).upper() for rec in out for o in rec["subs"] if o["mac"]}
    client_seen = core.mac_last_seen(conn, list(client_macs))
    client_now = core.mac_seen_now(conn, list(client_macs))
    for rec in out:
        seen_times = [client_seen.get(str(o["mac"]).upper()) or "" for o in rec["subs"] if o["mac"]]
        rec["client_last_seen"] = max(seen_times) if seen_times else ""
        rec["client_online"] = any(str(o["mac"]).upper() in client_now
                                   for o in rec["subs"] if o["mac"])
    return (out[:limit] if limit else out), len(out)


# ---------------------------------------------------------------------------
# Справочники профилей: что именно читается и что из этого попадает в карточку
# ---------------------------------------------------------------------------

OID_LABELS = {
    "sys_descr": ("Описание системы (sysDescr)", "модель и прошивка — из него берётся «Модель из SNMP»"),
    "sys_name": ("Имя устройства (sysName)", "имя в списке устройств и в карточке"),
    "sys_uptime": ("Время работы (sysUpTime)", "«Работает без перезагрузки»; в SNMP это сотые доли секунды — переводим в секунды"),
    "sys_objectid": ("Идентификатор вендора (sysObjectID)", "по номеру предприятия подбирается профиль опроса"),
    "bridge_mac": ("MAC моста (dot1dBaseBridgeAddress)", "опорный MAC устройства: по нему ищут соседей и аплинки"),
    "if_descr": ("Описание интерфейса (ifDescr)", "тип порта: медь, оптика, PON, агрегат"),
    "if_type": ("Тип интерфейса (ifType)", "служебный тип порта по стандарту"),
    "if_admin": ("Состояние порта задано администратором", "«отключен» вместо up/down"),
    "if_oper": ("Состояние линка (ifOperStatus)", "up/down в таблице портов"),
    "if_name": ("Имя интерфейса (ifName)", "имя порта: Gi0/1, ether3, pon0/0/1"),
    "if_alias": ("Метка интерфейса (ifAlias)", "что написал на порту человек — помогаем искать"),
    "if_highspeed": ("Скорость порта (ifHighSpeed)", "Мбит/с в таблице портов"),
    "if_in_octets": ("Принято байт", "загрузка порта"),
    "if_out_octets": ("Отдано байт", "загрузка порта"),
    "if_in_errors": ("Ошибки приёма", "растущие ошибки = битый кабель, патчкорд или линк"),
    "if_out_errors": ("Ошибки передачи", "то же в обратную сторону"),
    "if_last_change": ("Когда порт менял состояние", "видно, когда линк терял связь в последний раз"),
    "fdb_q_port": ("Таблица MAC (Q-BRIDGE, порт)", "кто подключён: MAC → порт"),
    "fdb_q_status": ("Таблица MAC (Q-BRIDGE, состояние)", "живая запись или выученная давно"),
    "fdb_d_port": ("Таблица MAC (BRIDGE, порт)", "то же для устройств без Q-BRIDGE"),
    "fdb_d_status": ("Таблица MAC (BRIDGE, состояние)", "то же, старый вариант"),
    "vlan_name": ("Имена VLAN", "чтобы в MAC-таблице показывать не номер, а название"),
}

ONU_EXTRA_LABELS = {
    "distance": ("Расстояние до ONU", "сколько метров оптики до абонента"),
    "uptime": ("Время работы ONU", "когда терминал последний раз включали/ребутали"),
    "firmware": ("Прошивка ONU", "версия ПО терминала"),
    "onu_name": ("Имя ONU (как назвал её монтажник)", "подсказка, что за терминал"),
    "rx_power": ("Оптическая мощность приёма", "уровень на приёме, дБм — видно затухание"),
    "tx_power": ("Оптическая мощность передачи", "уровень от ONU, дБм"),
    "temperature": ("Температура ONU", "перегрев"),
    "copper_status": ("Состояние медного порта ONU", "есть ли линк на клиентском порту терминала"),
    "copper_speed": ("Скорость медного порта", "10/100/1000 на порту терминала"),
    "copper_duplex": ("Дуплекс медного порта", "half/full на порту терминала"),
}

PON_FIELDS_HINT = {
    "cdata_fd1xxx": "отдаёт почти всё: оптику, расстояние, аптайм, прошивку, медный порт",
    "cdata_fd16xxs": "отдаёт оптику, расстояние, аптайм, прошивку, медный порт (серийник вместо MAC)",
    "cdata_fd1108s": "отдаёт расстояние и медный порт; оптики и аптайма по SNMP нет",
    "zte_c320": "отдаёт только список ONU и состояние; оптики, меди и расстояния по SNMP нет",
    "bdcom_epon": "отдаёт только список ONU; оптики, меди, состояния и расстояния по SNMP нет",
}

ONU_INDEX_TEXT = {
    None: ("формула индекса для этой модели не разобрана", "в карточке виден только служебный индекс ONU"),
    "ifindex_port": ("в индексе ONU закодирован ifIndex физического PON-порта и номер ONU на нём",
                     "порт и номер терминала подставляются из таблицы интерфейсов самого OLT"),
    "cdata_gpon": ("индекс = 0x00480000 + ((номер PON-порта − 1) << 12) + номер ONU",
                   "номер терминала читается прямо из индекса"),
}


def _dev_rows(conn, where: str, params=(), limit: int = 60):
    return conn.execute(f"""SELECT d.id, d.ip, d.name, d.model, d.sysname, d.status,
                                   d.nasp, d.street, d.house,
                                   (SELECT COUNT(*) FROM onus o WHERE o.device_id=d.id) onu_n,
                                   -- Интерфейсы отдельных терминалов (pon0/0/5:17) — не порты:
                                   -- в счётчике их не учитываем, иначе у OLT «217 портов».
                                   (SELECT COUNT(*) FROM ports p WHERE p.device_id=d.id
                                     AND NOT (LOWER(COALESCE(p.if_name, p.if_descr, '')) LIKE '%pon%'
                                              AND COALESCE(p.if_name, p.if_descr, '') LIKE '%:%')) port_n
                            FROM devices d WHERE {where} ORDER BY d.ip LIMIT {limit}""", params).fetchall()


def _dev_table(rows) -> str:
    if not rows:
        return '<div class="small">Устройств с этим профилем нет.</div>'
    out = ['<table><tr><th>Устройство</th><th>IP</th><th>Модель</th><th>Портов</th><th>ONU</th>'
           '<th>Адрес установки</th></tr>']
    for r in rows:
        addr = addr_line(r["nasp"], r["street"], r["house"]) or "—"
        out.append(f'<tr><td><a href="device?id={r["id"]}">{esc(r["name"] or r["model"] or r["ip"])}</a></td>'
                   f'<td class="mono">{esc(r["ip"])}</td><td>{esc(r["model"] or "—")}</td>'
                   f'<td class="num">{r["port_n"]}</td><td class="num">{r["onu_n"] or ""}</td>'
                   f'<td class="small">{esc(addr)}</td></tr>')
    out.append("</table>")
    return "".join(out)


# ---------------------------------------------------------------------------
# BRAS (серверы доступа): справочник и проверка доступности
# ---------------------------------------------------------------------------

# Что именно берём с BRAS. Формулировки — из задачи: поиск абонента по DHCP, ping/arp-ping,
# замер скорости. Пока доступ к серверу не выдан, справочник ведёт учёт и проверяет связь.
BRAS_TRANSPORTS = {
    "rest": "REST API RouterOS (https, порт 443)",
    "api": "RouterOS API (порт 8728)",
    "ssh": "SSH",
}
BRAS_KINDS = {"mikrotik_ros": "MikroTik RouterOS"}
BRAS_TASKS = [
    ("Поиск абонента по DHCP", "какой IP и MAC сейчас у клиента, когда выдан и до когда"),
    ("ping", "жив ли клиент, отвечает ли его адрес"),
    ("arp-ping", "проверка адреса на уровне ARP, когда ICMP закрыт файрволом абонента"),
    ("Замер скорости", "проверка реальной полосы до клиента с сервера доступа"),
]



# Пояснение к разделу целиком — ушло в подсказку значка ⓘ на странице BRAS.
BRAS_TASKS_HINT = ("Поиск абонента по DHCP — какой IP и MAC сейчас у клиента, когда выдан и до когда. "
                   "ping — жив ли клиент, отвечает ли его адрес. "
                   "arp-ping — проверка адреса на уровне ARP, когда ICMP закрыт файрволом абонента. "
                   "Замер скорости — реальная полоса до клиента с сервера доступа. "
                   "Пароли в базе не храним: в карточке указывается логин и путь к файлу с паролем "
                   "(права 600), сам пароль — только в файле.")
def bras_conn_check(host: str, port: int, timeout: float = 3.0) -> tuple[bool, str]:
    """Проверка доступности BRAS без логина: ICMP + TCP до порта API.

    Это то, что можно проверить честно, не имея доступа: когда владелец даст логин, сюда
    добавится проверка самим API (RouterOS: /rest/system/resource).
    """
    import socket
    bits = []
    ok = False
    try:
        # Тот же ICMP, что у всего проекта: одна реализация в ядре (core.ping_host_sync).
        ok = core.ping_host_sync(host, timeout=2.0, count=2)
        bits.append("ICMP: " + ("отвечает" if ok else "не отвечает"))
    except (subprocess.SubprocessError, OSError) as e:
        bits.append(f"ICMP: не удалось проверить ({e})")
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            bits.append(f"TCP {port}: открыт")
            ok = True
    except OSError as e:
        bits.append(f"TCP {port}: недоступен ({e.strerror or e})")
    return ok, "; ".join(bits)


def save_bras(conn, form: dict) -> tuple[bool, str, int]:
    def one(key, default=""):
        v = form.get(key)
        return (v[0] if isinstance(v, list) else v) if v is not None else default

    bid = int(one("id", "0") or 0)
    title = one("title").strip()
    host = one("host").strip()
    kind = one("kind").strip() or "mikrotik_ros"
    transport = one("transport").strip() or "rest"
    try:
        port = int(one("api_port", "0") or 0)
    except ValueError:
        return False, "порт API должен быть числом", bid
    if not port:
        port = 443 if transport == "rest" else (8728 if transport == "api" else 22)
    if not title:
        return False, "нужно название (например «BRAS Гостилицы»)", bid
    if not host:
        return False, "нужен адрес сервера доступа", bid
    if kind not in BRAS_KINDS:
        return False, "неизвестный тип сервера доступа", bid
    if transport not in BRAS_TRANSPORTS:
        return False, "неизвестный способ доступа", bid
    secret = one("secret_file").strip() or None
    if bid and not secret:
        old_s = conn.execute("SELECT secret_file FROM bras WHERE id=?", (bid,)).fetchone()
        secret = old_s["secret_file"] if old_s else None
    fields = dict(title=title, host=host, kind=kind, transport=transport, api_port=port,
                  login=one("login").strip() or None,
                  secret_file=secret,
                  nets=one("nets").strip() or None,
                  note=one("note").strip() or None,
                  enabled=1 if one("enabled") else 0, updated_at=now())
    if bid:
        sets = ", ".join(f"{k}=:{k}" for k in fields)
        conn.execute(f"UPDATE bras SET {sets} WHERE id=:bid", {**fields, "bid": bid})
    else:
        cols = ", ".join(fields)
        marks = ", ".join(f":{k}" for k in fields)
        bid = conn.execute(f"INSERT INTO bras({cols}) VALUES({marks})", fields).lastrowid
    conn.commit()
    return True, "сохранено", bid


def bras_check(conn, bid: int) -> tuple[bool, str]:
    row = conn.execute("SELECT * FROM bras WHERE id=?", (bid,)).fetchone()
    if not row:
        return False, "BRAS не найден"
    # Если есть логин и файл с паролем — проверяем по-настоящему: входим в API и спрашиваем
    # опознание устройства. Иначе остаётся только проверка связи (ICMP + TCP до порта API).
    if (row["transport"] or "") == "api" and row["login"] and row["secret_file"]:
        try:
            import sys as _sys
            if ROOT not in _sys.path:
                _sys.path.insert(0, ROOT)
            import bras as bras_api
            with bras_api.open_bras(conn) as api:
                info = api.identity()
            ok, detail = True, (f"вход выполнен: {info.get('identity', '?')}, "
                                f"RouterOS {info.get('version', '?')}, uptime {info.get('uptime', '?')}")
        except Exception as e:
            ok, detail = False, f"{type(e).__name__}: {e}"
    else:
        ok, detail = bras_conn_check(row["host"], row["api_port"])
    conn.execute("UPDATE bras SET last_check=?, last_ok=?, last_error=? WHERE id=?",
                 (now(), 1 if ok else 0, None if ok else detail, bid))
    conn.commit()
    return ok, detail


def bras_html(conn, error: str = "", edit_id: int = 0) -> str:
    rows = conn.execute("SELECT * FROM bras ORDER BY title").fetchall()
    err = f'<div class="card bad">{esc(error)}</div>' if error else ""
    out = [err,
           '<div class="phead"><h2>Серверы доступа (BRAS)</h2>'
           '<div class="row"><a class="btn2" href="bras/diag">Диагностика по оборудованию</a>'
           '<a class="btn2" href="profiles">Профили SNMP</a></div></div>',
           # Пояснение «что делаем и зачем» — под значком: рабочей информации на странице
           # это не добавляет, а место занимало (владелец: длинные пояснения держать в ⓘ).
           f'<div class="card"><div class="small">Сервер доступа — маршрутизатор, который выдаёт '
           f'абонентам адреса по DHCP и видит их сессии. Что берём отсюда '
           f'<span class="info" title="{esc(BRAS_TASKS_HINT)}">i</span></div></div>']

    if not rows:
        out.append('<div class="card">Пока не заведён ни один сервер доступа. Добавь его формой ниже — '
                   'как только будет логин к API, включим поиск по DHCP, ping и замер скорости.</div>')

    for r in rows:
        state = ('<span class="ok">отвечает</span>' if r["last_ok"]
                 else ('<span class="bad">нет связи</span>' if r["last_check"] else '<span class="small">не проверяли</span>'))
        has_access = bool(r["login"] and r["secret_file"])
        out.append(f'<div class="card"><div class="phead"><h3 style="margin:0">{esc(r["title"])}</h3>'
                   f'<div class="row">'
                   f'<form method="post" action="bras/check"><input type="hidden" name="id" value="{r["id"]}">'
                   f'<button class="btn2">Проверить связь</button></form>'
                   f'<a class="btn2" href="bras?edit={r["id"]}">Изменить</a></div></div>'
                   f'<div class="chips pri">'
                   f'<span class="chip"><span class="k">Адрес</span>'
                   f'<span class="mono">{esc(r["host"])}</span></span>'
                   f'<span class="chip"><span class="k">Связь</span>{state}</span>'
                   + ('<span class="chip ok">диагностика доступна</span>' if has_access
                      else '<span class="chip warn">нет доступа к API</span>')
                   + '</div>'
                   + (f'<div class="small" style="margin-top:6px">{esc(r["last_error"])}</div>'
                      if r["last_error"] else "")
                   + (f'<div class="small">{esc(r["note"])}</div>' if r["note"] else "")
                   + '</div>')

    # форма добавления/правки
    edit = None
    if edit_id:
        edit = conn.execute("SELECT * FROM bras WHERE id=?", (edit_id,)).fetchone()
    def v(field, default=""):
        if edit is None:
            return default
        val = edit[field]
        return "" if val is None else val
    kind_opts = "".join(f'<option value="{esc(k)}"{" selected" if v("kind", "mikrotik_ros") == k else ""}>'
                        f'{esc(t)}</option>' for k, t in BRAS_KINDS.items())
    tr_opts = "".join(f'<option value="{esc(k)}"{" selected" if v("transport", "rest") == k else ""}>'
                      f'{esc(t)}</option>' for k, t in BRAS_TRANSPORTS.items())
    form = (f'<form method="post" action="bras/save"><input type="hidden" name="id" value="{v("id", 0)}">'
            f'<div class="grid2">'
            f'<label>Название<br><input name="title" value="{esc(v("title"))}" placeholder="BRAS Гостилицы" required></label>'
            f'<label>Тип<br><select name="kind">{kind_opts}</select></label>'
            f'<label>Адрес<br><input name="host" value="{esc(v("host"))}" placeholder="192.168.88.1" required></label>'
            f'<label>Порт API<br><input name="api_port" value="{esc(v("api_port"))}" placeholder="443 или 8728"></label>'
            f'<label>Способ доступа<br><select name="transport">{tr_opts}</select></label>'
            f'<label>Логин для API<br><input name="login" value="{esc(v("login"))}" placeholder="например readapi"></label>'
            f'<label>Файл пароля<span class="info" title="Путь к файлу с паролем на этой машине. На экране не показываем.">i</span><br>'
            f'<input name="secret_file" value="" autocomplete="off" '
            f'placeholder="{"задан — оставьте пустым" if v("secret_file") else "укажите файл"}"></label>'
            f'<label>Сети абонентов этого BRAS<br><input name="nets" value="{esc(v("nets"))}" '
            f'placeholder="10.20.0.0/18, 10.30.0.0/18"></label>'
            f'<label>Примечание<br><input name="note" value="{esc(v("note"))}"></label>'
            f'</div><div class="row" style="margin-top:10px">'
            f'<button>Сохранить</button>'
            f'<a class="btn2" href="bras">Отмена</a></div></form>')
    if edit:
        out.append(f'<div class="card"><h3 style="margin-top:0">Изменить сервер доступа</h3>{form}</div>')
    else:
        out.append(f'<details class="fold"><summary>Добавить сервер доступа</summary>'
                   f'<div class="fold-b">{form}</div></details>')
    return "".join(out)


import html as _html
import re as _re

H = _html.escape


def dbm_html(value, label: str = "") -> str:
    """Уровень оптики цветом: до −21 дБм — норма, −21…−25 — внимание, ниже −25 — плохо.

    Порог задан владельцем и одинаков везде, где показываются уровни (PON-терминалы и порты
    с оптическим модулем): −20,9 зелёный, −22 жёлтый, −26 красный.
    """
    if value is None or value == "":
        return esc(label or "—")
    if isinstance(value, (int, float)):
        text = f"{value:+.1f}"
    else:
        text = str(value).strip()
    m = re.search(r"-?\d+(?:[.,]\d+)?", text)
    if not m:
        return esc(label or text or "—")
    num = float(m.group(0).replace(",", "."))
    cls = "ok" if num > -21 else ("warn" if num >= -25 else "bad")
    return f'<span class="lvl {cls}" title="уровень {num:g} дБм">{esc(label or text)}</span>'


def optic_levels_html(item: dict, sep: str = " · ") -> str:
    """Уровни порта с оптическим модулем: приём цветом, передача обычным текстом."""
    parts = []
    if item.get("rx_dbm") is not None:
        parts.append("RX " + dbm_html(item["rx_dbm"]))
    if item.get("tx_dbm") is not None:
        parts.append(f"TX {item['tx_dbm']:+.1f}")
    return (sep.join(parts) + " дБм") if parts else ""


def port_link_html(device_id: int, if_index: int, label: str, tip: str = "",
                   onu_index: int | None = None, onu_no: int | None = None) -> str:
    """Имя порта ссылкой: открывается тем же модальным окном, что и везде.

    У PON-абонента это PON-порт OLT вместе с терминалом («pon0/0/1:48») — поддержке нужен полный
    адрес подключения, а не только номер ONU. Терминал открывается своим окном: у ONU-строки
    нет записи в таблице портов, вход по `if=` для неё не работает.
    """
    if onu_index:
        href = f"port?device={device_id}&onu={onu_index}"
    else:
        href = f"port?device={device_id}&if={if_index}"
    return (f'<a class="portlink" href="{href}" title="{esc(tip or label)}">'
            f'{esc(label)}</a>')


def bras_places(conn, mac: str, ip: str = "") -> list[dict]:
    """Где абонент виден по нашей базе: порты, по которым можно снять скорость.

    Возвращает список мест с device_id/if_index — из них страница диагностики берёт порт для
    замера скорости. Точка подключения идёт первой.
    """
    out: list[dict] = []
    if mac:
        for r in mac_locations(conn, mac):
            if (r["usage"] or "") == "uplink":
                continue
            port = r["if_name"] or r["if_descr"] or f"индекс {r['if_index']}"
            onu_no = r["onu_no"]
            onu_port = (r["onu_port"] or "").strip()
            onu_index = r["onu_index"] if "onu_index" in r.keys() else None
            is_onu = bool(r["onu_mac"] or onu_no or r["onu_serial"])
            label = f"{onu_port}:{onu_no}" if (is_onu and onu_port and onu_no) else (onu_port or port)
            tip = (f"PON-порт {onu_port or '?'} · терминал {onu_no or '?'}" if is_onu
                   else f"порт {port}")
            out.append({"device_id": r["device_id"], "if_index": r["if_index"],
                        "onu_index": onu_index, "onu_no": onu_no, "onu_port": onu_port,
                        "is_onu": is_onu, "label": label, "tip": tip,
                        "place": f'{dlabel(r)} · {tip}',
                        "device_ip": r["device_ip"], "macs": r["port_macs"] or 0})
    out.sort(key=lambda x: x["macs"])
    return out


def bras_api(conn, action: str, mac: str = "", ip: str = "", count: int = 4,
             device_id: int = 0, if_index: int = 0, seconds: int = 2,
             arp: str = "") -> dict:
    """Данные для страницы диагностики. Ничего не сохраняем в базу.

    action: dhcp | arp | ping | speed_port | speed_bras | resolve
    """
    import sys as _sys
    if ROOT not in _sys.path:
        _sys.path.insert(0, ROOT)

    mac = (mac or "").strip().upper()
    ip = (ip or "").strip()
    if action == "resolve":
        return {"places": bras_places(conn, mac, ip)}

    if action == "speed_port":
        if not (device_id and if_index):
            return {"error": "не выбран порт"}
        dev = conn.execute("SELECT ip, community, snmp_version, name FROM devices WHERE id=?",
                           (device_id,)).fetchone()
        if not dev:
            return {"error": "устройство не найдено"}
        import speed as speed_mod
        try:
            res = speed_mod.port_speed(dev["ip"], dev["community"], dev["snmp_version"] or 2, if_index, 3.0)
        except Exception as e:
            return {"error": f"{type(e).__name__}: {e}"}
        res["device"] = dev["name"] or dev["ip"]
        return res

    import bras as bras_api_mod
    if action == "speed_bras":
        if not ip:
            return {"error": "неизвестен адрес абонента — сначала DHCP по MAC"}
        try:
            with bras_api_mod.open_bras(conn, ip) as api:
                return speed_mod_bras(api, ip, seconds=seconds)
        except Exception as e:
            return {"error": f"{type(e).__name__}: {e}", "source": "bras"}

    if action == "state":
        # Один запрос вместо трёх: аренда DHCP, ARP и ping — то, что оператор проверяет первым.
        if not ip and not mac:
            return {"error": "нужен MAC или адрес абонента"}
        try:
            with bras_api_mod.open_bras(conn, ip or None) as api:
                leases = api.leases(mac=mac or None, ip=ip or None)
                views = [bras_api_mod.lease_view(l) for l in leases[:5]]
                # Адрес для проверки: адрес услуги из биллинга, иначе тот, который абонент
                # реально занял (active-address). «Ожидание» без активного адреса проверять
                # не по чему — тогда остаётся адрес услуги.
                use_ip = ip or next((v["ip"] for v in views if v["ip"] and v["renewed"]), "") \
                    or next((v["ip"] for v in views if v["ip"]), "")
                out: dict = {"leases": leases[:5], "lease_views": views, "lease_ip": use_ip}
                if use_ip:
                    where = api.iface_for_ip(use_ip)
                    out["ip"] = use_ip
                    out["arp"] = {"mac": where["mac"], "interface": where["interface"],
                                  "complete": where["complete"]}
                    cnt = max(1, min(20, count))
                    out["ping"] = api.ping(use_ip, cnt)
                    # ARP-ping отдельно: у абонента с закрытым ICMP он и показывает, что тот жив.
                    # RouterOS требует интерфейс, а его знает только ARP-запись: если адреса на
                    # сервере доступа не видно, ARP-ping не запускаем — вместо красной ошибки
                    # объясняем причину (у «ожидания» аренды так всегда).
                    if where["interface"]:
                        try:
                            out["arp_ping"] = api.ping(use_ip, cnt, arp=True,
                                                       interface=where["interface"])
                        except Exception as e:
                            out["arp_ping"] = {"error": f"{type(e).__name__}: {e}"}
                    else:
                        out["arp_ping"] = {"skipped": "адрес не виден на сервере доступа: нет "
                                                      "ARP-записи, а ARP-ping без интерфейса "
                                                      "RouterOS не выполняет"}
                return out
        except Exception as e:
            return {"error": f"{type(e).__name__}: {e}"}

    if not ip and action in ("arp", "ping"):
        return {"error": "нужен адрес абонента"}
    try:
        with bras_api_mod.open_bras(conn, ip or None) as api:
            if action == "dhcp":
                leases = api.leases(mac=mac or None, ip=ip or None)
                return {"leases": leases,
                        "lease_views": [bras_api_mod.lease_view(l) for l in leases[:5]]}
            if action == "arp":
                return {"arp": api.arp(ip)}
            if action == "ping":
                cnt = max(1, min(20, count))
                use_arp = arp == "1" or arp is True
                iface = ""
                if use_arp:
                    iface = api.iface_for_ip(ip).get("interface", "")
                    if not iface:
                        # Без ARP-записи интерфейс неизвестен, а RouterOS без него ARP-ping
                        # не выполняет: отвечаем объяснением, а не красной ошибкой движка.
                        return {"skipped": "адрес не виден на сервере доступа: нет ARP-записи, "
                                           "а ARP-ping без интерфейса RouterOS не выполняет",
                                "arp": True}
                return api.ping(ip, cnt, arp=use_arp, interface=iface)
    except Exception as e:
        return {"error": f"{type(e).__name__}: {e}"}
    return {"error": f"неизвестное действие: {action}"}


def speed_mod_bras(api, ip: str, seconds: int = 2) -> dict:
    """Текущая скорость абонента по данным BRAS.

    Берём /tool/torch: он показывает трафик по адресу абонента в обе стороны и при этом ничего
    не меняет в конфигурации BRAS. Раньше скорость снималась с порта коммутатора или через
    правила-счётчики в mangle — от коммутаторов ушли (их опрос для диагностики абонента не
    нужен), а правила на рабочем BRAS пусть заводит администратор, если понадобится счёт в байтах.
    """
    # Основной способ — счётчики на BRAS: пара правил в mangle (tx = от абонента, rx = к абоненту).
    # Адрес в правилах переставляется на текущего абонента, счётчики при этом сбрасываются,
    # поэтому первый отсчёт после переключения — базовый (в интерфейсе так и пишем).
    err = ""
    try:
        import speed as speed_mod
        got = speed_mod.monitor_rules(api, ip, reset=False, create=True)
        return {"source": "bras", "mode": "counters", "ip": ip,
                "tx_bytes": got["tx"]["bytes"], "rx_bytes": got["rx"]["bytes"],
                "packets_tx": got["tx"]["packets"], "packets_rx": got["rx"]["packets"],
                "reset": bool(got.get("reset"))}
    except Exception as e:
        err = f"{type(e).__name__}: {e}"

    # Счётчики не получились — покажем скорость через torch (совсем без правок конфигурации).
    where = api.iface_for_ip(ip)
    if not where["interface"]:
        return {"error": "BRAS не знает, где этот адрес: ни правил-счётчиков, ни ARP-записи",
                "hint": err, "source": "bras"}
    try:
        t = api.torch(ip, where["interface"], max(1, min(10, seconds)))
    except Exception as e:
        return {"error": f"{type(e).__name__}: {e}", "hint": err, "source": "bras"}
    return {"source": "bras", "mode": "torch", "ip": ip, "interface": where["interface"],
            "rx_mbps": round(t["rx_bps"] / 1e6, 2), "tx_mbps": round(t["tx_bps"] / 1e6, 2),
            "seconds": t["seconds"]}


def diag_widget_html(mac: str = "", ip: str = "", places: list | None = None,
                     show_head: bool = True, autoload: bool = False,
                     show_place: bool = False) -> str:
    """Диагностика абонента: кнопки и один компактный блок результатов.

    Оператору поддержки нужен один экран: кто это, есть ли аренда и ответ, проходит ли ping,
    что со скоростью. Поэтому MAC и адрес показываются справочно (вводить их вручную не нужно),
    а результаты ложатся строками «подпись — значение», без карточек-полей на пол-экрана.
    Все данные приходят по нажатию: на BRAS выполняется только чтение.
    """
    mac_e = esc((mac or "").strip().upper())
    ip_e = esc((ip or "").strip())
    head_html = ""
    if show_head:
        head_html = ('<div class="phead"><h2>Диагностика</h2><div class="row">'
                     '<a class="btn2" href="bras">BRAS</a>'
                     f'<a class="btn2" href="search?q={urllib.parse.quote(mac_e or ip_e)}">'
                     'Найти в базе</a></div></div>')
    who_row = ('' if not show_head else
               '<tr><td class="k" title="адрес и MAC услуги из биллинга">Услуга</td>'
               '<td id="d_who" class="small">MAC @MACSHOW@, адрес @IPSHOW@</td></tr>')
    tpl = r"""
@HEAD@
<div class="card">
  <div class="row diagrow" title="Проверка идёт в момент нажатия и нигде не сохраняется. Скорость — текущий обмен по адресу абонента, снятый на сервере доступа.">
    <button onclick="checkAll()">Проверить связь</button>
    <button class="btn2" onclick="doPing(4)">пинг ×4</button>
    <button class="btn2" id="pingLoopBtn" onclick="togglePingLoop()">постоянный пинг</button>
    <button class="btn2" id="speedBtn" onclick="startSpeed()">скорость</button>
    <button class="btn2" id="speedStopBtn" style="display:none" onclick="stopSpeed()">остановить</button>
    <span class="small" id="d_msg"></span>
  </div>
  <p class="hint" id="d_hint" style="margin:8px 0 0">На сервере доступа: выдан ли адрес, виден ли абонент, отвечает ли.</p>
  <input type="hidden" id="d_mac" value="@MAC@">
  <input type="hidden" id="d_ip" value="@IP@">
  <div class="diagcols" id="d_cols" hidden>
    <div>
      <table class="kv">
        @WHO@
        @PLACE@
        <tr><td class="k" title="что сервер доступа знает о выдаче адреса">Адрес</td>
            <td id="d_lease" class="small">—</td></tr>
        <tr><td class="k" title="отвечает ли адрес на запросы ARP">На сервере доступа</td>
            <td id="d_arp" class="small">—</td></tr>
        <tr id="d_ping_row" hidden><td class="k" title="ответ на ping с сервера доступа">Ответ</td>
            <td id="d_ping_fact" class="small">—</td></tr>
        <tr id="d_speed_row" hidden><td class="k" title="мгновенная скорость по счётчикам сервера доступа">Скорость сейчас</td>
            <td id="d_speed" class="small">—</td></tr>
      </table>
    </div>
    <div class="diag-log" id="d_log" hidden>
      <div class="pane">
        <div class="phead2"><span>Ответ (ping)</span><span id="d_ping_sum"></span></div>
        <div class="pout mono" id="d_ping_out"></div>
      </div>
      <div class="pane">
        <div class="phead2"><span>Ответ по ARP</span><span id="d_arp_sum"></span></div>
        <div class="pout mono" id="d_arp_out"></div>
      </div>
    </div>
    <canvas id="d_chart" style="display:none" title="красным — к абоненту, синим — от абонента, Мбит/с"></canvas>
  </div>
</div>

<script>
const PLACES = @PLACES@;
let pingLoop = null, speedTimer = null, pingOk = 0, pingAll = 0, lastSample = null;
const hist = {rx: [], tx: []};

function el(id) { return document.getElementById(id); }
function msg(t, bad) { el('d_msg').innerHTML = t ? '<span class="' + (bad ? 'bad' : 'warn') + '">' + t + '</span>' : ''; }
function val(id) { return el(id).value.trim(); }
function set(id, html) { el(id).innerHTML = html; }
function showFacts() {
  const cols = el('d_cols'), hint = el('d_hint');
  if (cols) cols.hidden = false;
  if (hint) hint.style.display = 'none';
}
function showLog() {
  showFacts();
  const log = el('d_log');
  if (log) log.hidden = false;
  const cols = el('d_cols');
  if (cols) cols.classList.add('has-log');
}

// Значения приходят с BRAS (имя хоста, комментарий) — вставляем их только экранированными.
function esc(t) {
  return String(t == null ? '' : t).replace(/[&<>"']/g, function (c) {
    return {'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c];
  });
}

// «1m43s» с BRAS — человеческим языком: «1 мин 43 с назад»
function rosTime(v) {
  if (!v) return '';
  const m = String(v).match(/^(?:(\d+)w)?(?:(\d+)d)?(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?/);
  if (!m) return String(v);
  const w = +(m[1]||0), d = +(m[2]||0), h = +(m[3]||0), mi = +(m[4]||0), se = +(m[5]||0);
  const parts = [];
  if (w) parts.push(w + ' нед');
  if (d) parts.push(d + ' дн');
  if (h) parts.push(h + ' ч');
  if (mi) parts.push(mi + ' мин');
  if (se && !w && !d) parts.push(se + ' с');
  return parts.slice(0, 2).join(' ') || '0 с';
}

async function call(action, extra) {
  const p = new URLSearchParams(Object.assign({action: action, mac: val('d_mac'), ip: val('d_ip')}, extra || {}));
  const r = await fetch('bras/api?' + p.toString());
  return await r.json();
}

// --- всё сразу: аренда, ARP и ping
async function checkAll() {
  msg('проверяю…', 0);
  const hint = el('d_hint');
  if (hint) hint.style.display = 'none';
  const d = await call('state', {count: 4});
  if (d.error) { msg(d.error, 1); return; }
  msg('');
  renderState(d);
}

// Аренда DHCP — две строки: сверху состояние, снизу реквизиты. Для активной аренды «когда
// видели последний раз» не нужно вовсе (она и значит, что абонент здесь сейчас) — это важно
// только когда аренды нет. Слова состояний — как в старом биллинге (bras.DHCP_STATUS).
function leaseHtml(v) {
  // Одна строка: выдан ли адрес, какой и до какого времени. Вторая строка с реквизитами
  // повторяла то же самое и раздувала блок проверки.
  const bits = [];
  if (v.renewed) {
    bits.push('<span class="ok">адрес выдан</span>');
    if (v.address) bits.push('<span class="mono">' + esc(v.address) + '</span>');
    if (v.expires_after) bits.push('до ' + rosTime(v.expires_after));
  } else {
    bits.push('<span class="warn">' + esc(v.status_text || 'адрес не держит') + '</span>');
    if (v.address) bits.push('<span class="mono">' + esc(v.address) + '</span>');
    if (v.last_seen) bits.push('видели ' + rosTime(v.last_seen) + ' назад');
  }
  if (v.blocked) bits.push('<span class="bad">заблокирована</span>');
  if (v.active_address && v.active_address !== v.address) bits.push('сейчас ' + esc(v.active_address));
  return bits.join(' · ');
}

function renderState(d) {
  showFacts();
  const views = (d.lease_views && d.lease_views.length) ? d.lease_views
    : (d.leases || []).map(function (l) {
        return {renewed: l.status === 'bound' && !!l['expires-after'], status_text: l.status,
                status: l.status, expires_after: l['expires-after'], last_seen: l['last-seen'],
                address: l.address, active_address: l['active-address'],
                host_name: l['host-name'], dynamic: l.dynamic === 'true',
                blocked: l.blocked === 'true'};
      });
  if (views.length) {
    set('d_lease', views.map(leaseHtml).join('<div style="height:7px"></div>'));
  } else {
    set('d_lease', '<span class="warn">адреса нет</span>'
      + '<div class="legend">Этого MAC нет в DHCP сервера доступа: абонент за другим сервером, '
      + 'выключен или адрес статический.</div>');
  }
  const a = d.arp;
  if (a && a.complete) {
    set('d_arp', '<span class="ok">виден</span>'
      + (a.mac ? ' · MAC ' + esc(a.mac) : ''));
  } else if (a) {
    set('d_arp', '<span class="warn">не виден</span>'
      + '<div class="legend">Адрес не отвечает по ARP — скорее всего абонент выключен.</div>');
  }
  // ARP сначала: иначе ping с закрытым ICMP рисуется красным «ответа нет», хотя абонент жив.
  if (d.arp_ping) window.__arpAlive = parseInt(d.arp_ping.received || '0', 10) > 0;
  if (d.ping) renderPing(d.ping);
  if (d.arp_ping) renderArpPing(d.arp_ping);
  if (d.lease_ip && !val('d_ip')) el('d_ip').value = d.lease_ip;
}

// Строки как у настоящего ping в консоли: время, seq, ответ/таймаут.
// RouterOS отдаёт время как «2ms465us» — переводим в «2,47 мс», «1 мин 48 с».
function rosDur(t) {
  const s = String(t || '');
  const units = {us: 1, ms: 1000, s: 1e6, m: 6e7, h: 36e8, d: 864e8, w: 6048e8};
  let us = 0, m;
  const re = /(\d+)(ms|us|w|d|h|m|s)/g;
  while ((m = re.exec(s))) { us += (+m[1]) * (units[m[2]] || 0); }
  if (!us) return s;
  const ms = us / 1000;
  if (ms < 1000) return ms.toFixed(2).replace('.', ',') + ' мс';
  const sec = ms / 1000;
  if (sec < 60) return sec.toFixed(2).replace('.', ',') + ' с';
  return Math.floor(sec / 60) + ' мин ' + Math.round(sec % 60) + ' с';
}

function pingLines(p, outId, sumId, arpMode) {
  showLog();
  const box = el(outId);
  const got = parseInt(p.received || '0', 10);
  const ok = got > 0;
  const loss = String(p['packet-loss'] || '0');
  const pane = box.closest('.pane');
  if (!arpMode && !ok && window.__arpAlive) {
    const closed = '<span class="ok">на сети</span> · ping закрыт, ARP отвечает';
    set(sumId, closed);
    const fact = el('d_ping_fact'), row = el('d_ping_row');
    if (fact) fact.innerHTML = closed;
    if (row) row.hidden = false;
    if (pane) pane.style.display = 'none';
    return;
  }
  if (pane) pane.style.display = '';
  let sum = (ok ? '<span class="ok">отвечает</span>' : '<span class="bad">ответа нет</span>')
    + ' · ' + got + ' из ' + (p.sent || '?');
  if (p['avg-rtt']) sum += ' · ' + rosDur(p['avg-rtt']);
  else if (loss && loss !== '0' && loss !== '0%') {
    sum += ' · потери ' + loss + (loss.indexOf('%') < 0 ? ' %' : '');
  }
  set(sumId, sum);
  // Разовая проверка — одна строка в таблице. Четыре строки «1 — 2 мс» нужны только
  // постоянному пингу, где видно, как ответ меняется.
  if (!pingLoop) {
    if (!arpMode) {
      const fact = el('d_ping_fact'), row = el('d_ping_row');
      if (fact) fact.innerHTML = sum;
      if (row) row.hidden = false;
    }
    if (pane) pane.style.display = 'none';
    return;
  }
  (p.lines || []).forEach(function (r) {
    const t = rosDur(r.time);
    const seq = (r.seq === '' || r.seq === null || r.seq === undefined)
      ? '?' : String(parseInt(r.seq, 10) + 1);
    const miss = (r.status === 'timeout' || !r.time);
    const line = miss ? (seq + ' — нет ответа') : (seq + ' — ' + t);
    box.insertAdjacentHTML('beforeend',
      '<div class="' + (miss ? 'bad' : '') + '">' + line + '</div>');
  });
  box.scrollTop = box.scrollHeight;
}

function renderPing(p) {
  const got = parseInt(p.received || '0', 10);
  const ok = got > 0;
  pingOk += ok ? 1 : 0; pingAll += 1;
  if (pingAll > 1) {
    set('d_ping_sum', (ok ? '<span class="ok">отвечает</span>' : '<span class="bad">ответа нет</span>')
      + ' · проверок ' + pingAll + ', удачных ' + pingOk);
  }
  pingLines(p, 'd_ping_out', 'd_ping_sum', false);
}

function renderArpPing(p) {
  if (p && p.error) { set('d_arp_sum', '<span class="bad">' + p.error + '</span>'); return; }
  if (p && p.skipped) {
    set('d_arp_sum', '');
    set('d_arp_out', '<span class="warn">' + esc(p.skipped) + '</span>');
    return;
  }
  window.__arpAlive = parseInt(p.received || '0', 10) > 0;
  pingLines(p, 'd_arp_out', 'd_arp_sum', true);
}

async function doPing(count) {
  if (!val('d_ip')) { msg('неизвестен адрес услуги', 1); return null; }
  const both = await Promise.all([call('ping', {count: count}),
                                call('ping', {count: count, arp: 1})]);
  const d = both[0], a = both[1];
  if (d.error) { msg(d.error, 1); return null; }
  renderPing(d);
  if (!a.error) renderArpPing(a);
  return d;
}

function togglePingLoop() {
  const btn = el('pingLoopBtn');
  if (pingLoop) { clearInterval(pingLoop); pingLoop = null; btn.textContent = 'постоянный пинг'; return; }
  pingOk = 0; pingAll = 0;
  el('d_ping_out').innerHTML = ''; el('d_arp_out').innerHTML = '';
  btn.textContent = 'остановить ping';
  doPing(1);
  pingLoop = setInterval(function () { doPing(1); }, 3000);
}

// --- скорость: два направления с BRAS, график за время наблюдения
// График скорости: две линии, сетка и подписи в Мбит/с. Слева место под цифры шкалы,
// снизу — легенда, чтобы оператор не догадывался, какая линия чья.
function drawChart() {
  const c = el('d_chart');
  // Рисуем в реальном размере колонки. Раньше холст был 1200×150 и сжимался
  // в ~540 px: подписи шкалы становились около 5 px и пропадали.
  const cssH = 220;
  c.style.height = cssH + 'px';
  const cssW = Math.max(280, c.clientWidth || 280);
  const dpr = Math.min(window.devicePixelRatio || 1, 2);
  c.width = Math.round(cssW * dpr);
  c.height = Math.round(cssH * dpr);
  const ctx = c.getContext('2d');
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  const W = cssW, H = cssH, left = 52, right = 12, top = 28, bottom = 36;
  const plotW = W - left - right, plotH = H - top - bottom;
  ctx.clearRect(0, 0, W, H);
  const data = hist.rx.concat(hist.tx, [0]);
  const peak = Math.max.apply(null, data);
  let step = 1;
  const steps = [0.1, 0.2, 0.5, 1, 2, 5, 10, 20, 50, 100, 200, 500, 1000];
  for (const v of steps) { step = v; if (peak / v <= 4) break; }
  const max = Math.max(step, Math.ceil(peak / step) * step);
  ctx.font = '14px sans-serif'; ctx.textBaseline = 'middle';
  ctx.fillStyle = '#555'; ctx.textAlign = 'left';
  ctx.fillText('Мбит/с', left, 12);
  for (let v = 0; v <= max + 1e-9; v += step) {
    const y = H - bottom - plotH * (v / max);
    ctx.strokeStyle = v === 0 ? '#ccc' : '#e6e6e6'; ctx.lineWidth = 1;
    ctx.beginPath(); ctx.moveTo(left, y); ctx.lineTo(W - right, y); ctx.stroke();
    ctx.fillStyle = '#333'; ctx.textAlign = 'right';
    ctx.fillText(v >= 1 ? String(Math.round(v * 10) / 10) : v.toFixed(1), left - 8, y);
  }
  const n = Math.max(hist.rx.length, hist.tx.length, 2);
  function line(arr, color) {
    if (arr.length < 2) return;
    ctx.strokeStyle = color; ctx.lineWidth = 2.5; ctx.beginPath();
    arr.forEach(function (v, i) {
      const x = left + plotW * i / (n - 1);
      const y = H - bottom - plotH * Math.min(1, v / max);
      i ? ctx.lineTo(x, y) : ctx.moveTo(x, y);
    });
    ctx.stroke();
  }
  line(hist.rx, '#e74c3c');
  line(hist.tx, '#2980b9');
  const ly = H - 14;
  ctx.lineWidth = 3; ctx.textAlign = 'left'; ctx.textBaseline = 'middle'; ctx.font = '14px sans-serif';
  ctx.strokeStyle = '#e74c3c'; ctx.beginPath();
  ctx.moveTo(left, ly); ctx.lineTo(left + 22, ly); ctx.stroke();
  ctx.fillStyle = '#222'; ctx.fillText('к абоненту', left + 28, ly);
  ctx.strokeStyle = '#2980b9'; ctx.beginPath();
  ctx.moveTo(left + 140, ly); ctx.lineTo(left + 162, ly); ctx.stroke();
  ctx.fillStyle = '#222'; ctx.fillText('от абонента', left + 168, ly);
}

// Аренда, ARP и ping — сразу при открытии: оператор не должен нажимать кнопку, чтобы узнать
// очевидное. Скорость остаётся по кнопке: она запускает наблюдение и занимает счётчики BRAS.
if (@AUTOLOAD@) { window.addEventListener('load', function () { checkAll(); }); }

async function sampleSpeed() {
  if (!val('d_ip')) { msg('неизвестен адрес услуги — скорость снять не по чему', 1); return; }
  const d = await call('speed_bras', {seconds: 2});
  if (d.error) {
    set('d_speed', '<span class="bad">' + d.error + '</span>'
      + (d.hint ? '<span class="small"> · ' + d.hint + '</span>' : ''));
    return;
  }
  if (d.mode === 'counters') {
    // Счётчики BRAS: считаем разницу байт между отсчётами. В правиле адрес мог остаться от
    // предыдущего абонента — тогда пришёл reset, и этот отсчёт только базовый.
    const now = Date.now();
    let rx = null, tx = null;
    if (lastSample && !d.reset) {
      const dt = (now - lastSample.t) / 1000;
      if (dt > 0.5) {
        rx = Math.max(0, (d.rx_bytes - lastSample.rx) * 8 / dt / 1e6);
        tx = Math.max(0, (d.tx_bytes - lastSample.tx) * 8 / dt / 1e6);
      }
    }
    lastSample = {t: now, rx: d.rx_bytes, tx: d.tx_bytes};
    if (rx === null) { set('d_speed', '<span class="small">счётчики сервера доступа: первый отсчёт…</span>'); return; }
    set('d_speed', '<span class="mono">к абоненту ' + rx.toFixed(2) + ' · от абонента ' + tx.toFixed(2)
      + ' Мбит/с</span><span class="small"> · счётчики сервера доступа'
      + (rx + tx === 0 ? ' · обмена нет: абонент молчит' : '') + '</span>');
    hist.rx.push(rx); hist.tx.push(tx);
    if (hist.rx.length > 120) { hist.rx.shift(); hist.tx.shift(); }
    drawChart();
    return;
  }
  const rx = Number(d.rx_mbps || 0), tx = Number(d.tx_mbps || 0);
  set('d_speed', '<span class="mono">к абоненту ' + rx.toFixed(2) + ' · от абонента ' + tx.toFixed(2)
    + ' Мбит/с</span><span class="small"> · наблюдение на сервере доступа'
    + (d.interface ? ' (' + d.interface + ')' : '')
    + (rx + tx === 0 ? ' · обмена нет: абонент молчит' : '') + '</span>');
  hist.rx.push(rx); hist.tx.push(tx);
  if (hist.rx.length > 120) { hist.rx.shift(); hist.tx.shift(); }
  drawChart();
}

function startSpeed() {
  showFacts();
  const sr = el('d_speed_row');
  if (sr) sr.hidden = false;
  el('speedBtn').style.display = 'none';
  el('speedStopBtn').style.display = '';
  hist.rx = []; hist.tx = []; hist.rx.push(0); hist.tx.push(0); lastSample = null;
  el('d_chart').style.display = '';
  const hint = el('d_hint');
  if (hint) hint.style.display = 'none';
  sampleSpeed();
  speedTimer = setInterval(sampleSpeed, 3000);
}
function stopSpeed() {
  clearInterval(speedTimer); speedTimer = null;
  el('speedBtn').style.display = '';
  el('speedStopBtn').style.display = 'none';
}
</script>
"""
    # Место подключения: устройство и порт ссылкой. В карточке такая таблица уже есть — там
    # строку не дублируем, а на странице диагностики она нужна сразу, вместе с порт-ссылкой.
    place_row = ""
    if show_place and places:
        p = places[0]
        port_html = port_link_html(p["device_id"], p["if_index"], p.get("label") or "",
                                   p.get("tip") or "", p.get("onu_index"), p.get("onu_no"))
        dev_html = f'<a href="device?id={p["device_id"]}">{esc((p.get("place") or "").split(" · ")[0])}</a>'
        place_row = (f'<tr><td class="k">Подключён</td><td class="small">{dev_html} · '
                     f'{port_html}</td></tr>')
    return (tpl.replace("@PLACE@", place_row)
               .replace("@WHO@", who_row)
               .replace("@AUTOLOAD@", "true" if autoload else "false")
               .replace("@HEAD@", head_html)
               .replace("@PLACES@", json.dumps(places or [], ensure_ascii=False))
               .replace("@MACSHOW@", mac_e or "не указан")
               .replace("@IPSHOW@", ip_e or "неизвестен")
               .replace("@MAC@", mac_e).replace("@IP@", ip_e))


def _diag_row_by_ls(conn, ls: str):
    """Строка диагностики по ЛС в любом написании (SQLite UPPER не знает кириллицу)."""
    target = searchq.norm_ls(ls)
    if not target:
        return None
    for row in conn.execute("""SELECT c.params_id, c.account_id, c.mac AS mac, c.ip AS ip,
                                     COALESCE(s.name, c.name) nm, COALESCE(s.ls, c.ls) ls,
                                     s.address addr, s.tariff, s.status, s.phone
                                FROM clients c LEFT JOIN subscribers s ON s.customer_id=c.customer_id"""):
        if searchq.norm_ls(row["ls"] or "") == target:
            return row
    return None


def _client_by_ls(conn, ls: str):
    """Услуга по ЛС в любом написании: SQLite UPPER не знает кириллицу."""
    target = searchq.norm_ls(ls)
    if not target:
        return None
    for row in conn.execute("SELECT * FROM clients WHERE ls IS NOT NULL AND ls <> ''"):
        if searchq.norm_ls(row["ls"]) == target:
            return row
    return None


def bras_diag_html(conn, res_places: list | None = None, mac: str = "", ip: str = "",
                   params_id: str = "", ls: str = "", error: str = "") -> str:
    """Страница диагностики абонента: понятная службе поддержки — кнопки, живые данные, график.

    Всё, что здесь показывается, приходит по запросу с сервера доступа и из опроса оборудования;
    в базу не пишется. «Скорость сейчас» — счётчики порта доступа (или BRAS), снятые дважды.
    """
    mac_u = esc((mac or "").strip().upper())
    ip_e = esc((ip or "").strip())

    # кто это: подтягиваем из нашего кеша, чтобы поддержка видела, кого именно проверяет
    who_html = ""
    row = None
    if params_id:
        row = conn.execute("""SELECT c.params_id, c.account_id, c.mac AS mac, c.ip AS ip,
                                     COALESCE(s.name, c.name) nm, COALESCE(s.ls, c.ls) ls,
                                     s.address addr, s.tariff, s.status, s.phone
                                FROM clients c LEFT JOIN subscribers s ON s.customer_id=c.customer_id
                               WHERE c.params_id=?""", (params_id,)).fetchone()
    elif ls:
        row = _diag_row_by_ls(conn, ls)
    elif mac:
        row = conn.execute("""SELECT c.params_id, c.account_id, c.mac AS mac, c.ip AS ip,
                                     COALESCE(s.name, c.name) nm, COALESCE(s.ls, c.ls) ls,
                                     s.address addr, s.tariff, s.status, s.phone
                                FROM clients c LEFT JOIN subscribers s ON s.customer_id=c.customer_id
                               WHERE UPPER(c.mac)=? LIMIT 1""", (mac_u,)).fetchone()
    if row:
        if not mac_u and row["mac"]:
            mac_u = esc(row["mac"])
        if not ip_e and row["ip"]:
            ip_e = esc(row["ip"])
        bits = [f'<div><span class="k">Абонент</span><b>{esc(row["nm"] or "—")}</b></div>',
                f'<div><span class="k">Лицевой счёт</span><span class="mono">{esc(row["ls"] or "—")}</span></div>',
                # Адрес из биллинга: «Без улицы», «д. Без дома», «Б/н» — служебные значения,
                # в карточке они только мешают. Полное значение — в подсказке.
                (f'<div><span class="k">Адрес</span>'
                 f'<span title="{esc(row["addr"])}">{esc(addr_clean_text(row["addr"]))}</span></div>'
                 if row["addr"] else '<div><span class="k">Адрес</span>—</div>'),
                f'<div><span class="k">Тариф</span>{esc(row["tariff"] or "—")} '
                f'<span class="small">{esc(row["status"] or "")}</span></div>',
                f'<div><span class="k">MAC / адрес услуги</span>'
                f'<span class="mono">{esc(row["mac"] or "—")}</span> / '
                f'<span class="mono">{esc(row["ip"] or "—")}</span></div>']
        if row["params_id"]:
            bits.append(f'<div><span class="k">Карточка</span>'
                        f'<a href="client?params_id={esc(row["params_id"])}">открыть в справочнике</a></div>')
        who_html = '<div class="card">' + "".join(bits) + '</div>'
    else:
        who_html = ('<div class="card"><div class="small">Абонент не найден в данных биллинга — проверяем '
                    'только то, что видно на оборудовании и на сервере доступа.</div></div>')

    places = (res_places if res_places is not None else bras_places(conn, mac_u, ip_e))
    places_json = json.dumps(places, ensure_ascii=False)

    return f"""
{who_html}
{diag_widget_html(mac_u, ip_e, places, autoload=True, show_place=True)}"""


def _addr_parts_ok(row, nasp: str, street: str, house: str, field: str = "address") -> bool:
    """Подходит ли адрес строкой: «Лопухинка» находит «д. Лопухинка, Мира, д. 5»."""
    text = (row[field] if field in row.keys() else "") or ""
    low = text.lower()

    def part(want: str) -> bool:
        need = (want or "").strip().lower()
        return not need or need in low

    if not (part(nasp) and part(street) and part(house)):
        return False
    return True


def registry_hint(conn, q: str, limit: int = 3) -> list:
    """Что нашлось в справочнике устройств по тому же запросу.

    Камеру с адресом 192.168.88.219 ищут в списке оборудования и не находят: там только
    оборудование с SNMP. Подсказка ведёт в справочник, чтобы не искали дважды.
    """
    needle = (q or "").strip().lower()
    if not needle:
        return []
    try:
        reg.ensure_assets(conn)
        rows = conn.execute("SELECT * FROM assets ORDER BY ip").fetchall()
    except Exception:
        return []
    out = []
    for a in rows:
        hay = " ".join(str(a[k] or "") for k in ("ip", "mac", "name", "model", "kind")).lower()
        if needle in hay:
            out.append(a)
            if len(out) >= limit:
                break
    return out


def _devices_by_addr(conn, q: str, nasp: str, street: str, house: str, limit: int = 50) -> list:
    """Оборудование сети: ищем по имени, модели, IP, MAC и адресу установки.

    Поля перебираем через keys(): набор колонок в devices менялся, и обращение к несуществующей
    колонке (`comment`) роняло весь поиск — страница отдавала пустой ответ.
    """
    needle = (q or "").strip().lower()
    out = []
    for d in conn.execute("SELECT * FROM devices"):
        keys = set(d.keys())

        def val(k):
            return str(d[k] or "") if k in keys else ""

        # адрес тоже в строке поиска: запрос «Лопухинка» должен находить оборудование в этом
        # населённом пункте, а не только абонентов и камеры
        hay = " ".join(val(k) for k in
                       ("name", "model", "ip", "base_mac", "sysdescr", "vendor", "note",
                        "nasp", "street", "house", "place")).lower()
        if needle and needle not in hay:
            continue
        if not _addr_fields_ok(d, nasp, street, house):
            continue
        out.append(d)
        if len(out) > 4000:
            break
    return out[:limit]


def _addr_fields_ok(row, nasp: str, street: str, house: str) -> bool:
    """Адрес разложен по полям (так хранят устройства и записи справочника)."""
    keys = set(row.keys())
    for field, want in (("nasp", nasp), ("street", street), ("house", house)):
        need = (want or "").strip().lower()
        if not need:
            continue
        have = str(row[field] or "").lower() if field in keys else ""
        if need not in have and have not in need:
            return False
    return True


SEARCH_PER_PAGE = [50, 100, 200, 500]


def _qs(base: dict, path: str = "search", **over) -> str:
    """Ссылка с сохранением условий: пустые значения в строку не пишем.

    ``path`` — куда ведёт ссылка по умолчанию поиск абонентов; панель страниц передаёт сюда
    свою страницу (журнал), иначе «вперёд» уводило бы из журнала в поиск.
    """
    params = {k: v for k, v in base.items() if v not in ("", None, 0)}
    params.update({k: v for k, v in over.items() if v not in ("", None)})
    query = urllib.parse.urlencode({k: str(v) for k, v in params.items()})
    return f"{path}?" + query if query else path


def _page_numbers(page: int, pages: int) -> list:
    """Номера страниц для панели: текущая, края и по соседям, пропуски — многоточием."""
    nums = {1, pages, page, page - 1, page + 1, page + 2, page - 2}
    if page <= 3:
        nums |= {2, 3, 4}
    if page >= pages - 2:
        nums |= {pages - 1, pages - 2, pages - 3}
    out, prev = [], 0
    for n in sorted(x for x in nums if 1 <= x <= pages):
        if prev and n - prev > 1:
            out.append(None)
        out.append(n)
        prev = n
    return out


def _pager(base: dict, param: str, page: int, per: int, total: int, path: str = "search") -> str:
    """Панель страниц: сколько показано, номера, назад/вперёд, по сколько на страницу."""
    pages = max(1, -(-total // per))
    page = min(max(1, page), pages)
    first = (page - 1) * per + 1
    last = min(total, page * per)
    out = ['<div class="pager">']
    if pages > 1:
        out.append(f'<span class="small">показано {first}–{last} из {total}</span>')
        if page > 1:
            out.append(f'<a class="btn2" href="{_qs(base, path, **{param: page - 1 if page - 1 > 1 else ""})}">'
                       '← назад</a>')
        for n in _page_numbers(page, pages):
            if n is None:
                out.append('<span class="small">…</span>')
            elif n == page:
                out.append(f'<span class="btn2 on">{n}</span>')
            else:
                out.append(f'<a class="btn2" href="{_qs(base, path, **{param: n if n > 1 else ""})}">{n}</a>')
        if page < pages:
            out.append(f'<a class="btn2" href="{_qs(base, path, **{param: page + 1})}">вперёд →</a>')
    else:
        out.append(f'<span class="small">показано {total}</span>')
    # «Показать по 50/200/500» — приём поиска абонентов; у журнала своя страница на 100
    # событий, и выбор размера там только сбивает (подсвечивать было бы нечего).
    if path == "search":
        sizes = []
        for size in SEARCH_PER_PAGE:
            href = _qs(base, per=size if size != SEARCH_PER_PAGE[0] else "",
                       page="", dpage="", mpage="")
            cls = "btn2 on" if size == per else "btn2"
            sizes.append(f'<a class="{cls}" href="{href}">{size}</a>')
        out.append('<span class="small">на странице:</span>' + "".join(sizes))
    out.append('</div>')
    return "".join(out)


def search_html(conn, q: str = "", what: str = "", nasp: str = "", street: str = "",
                house: str = "", mount: str = "", page: int = 1, per: int = 50,
                dpage: int = 1, mpage: int = 1, apage: int = 1,
                sort: str = "", dr: str = "") -> str:
    """Поиск по всему сразу: абоненты биллинга, оборудование сети, справочник устройств, MAC.

    Раньше это была только форма с полем «q». Теперь можно указать, что ищем (абонента, камеру,
    видеорегистратор, оборудование сети) и адрес установки — населённый пункт, улицу, дом.
    """
    q = (q or "").strip()
    what = (what or "").strip()
    # Запрос разбираем один раз: телефон ищем по цифрам, MAC — в каноническом виде,
    # адрес — по словам. Раньше сравнение шло строкой как есть, и «+7 921 …» не находил ничего.
    sq = searchq.parse(q)
    # выбранный тип — тоже условие поиска: «показать всех абонентов» или «все камеры» без запроса
    has_filter = bool(q or nasp or street or house or what)
    per = per if per in SEARCH_PER_PAGE else SEARCH_PER_PAGE[0]
    page, dpage, mpage, apage = max(1, page), max(1, dpage), max(1, mpage), max(1, apage)
    # условия поиска — их надо сохранять во всех ссылках страниц
    base = {"q": q, "what": what, "nasp": nasp, "street": street, "house": house,
            "per": per if per != SEARCH_PER_PAGE[0] else "", "sort": sort, "dr": dr}

    out: list[str] = []
    # Тот же ряд, что у оборудования: подпись над полем, н.п. рядом с поиском.
    # «Сузить по адресу» прятало списки и ставило подпись в одну строку со значением.
    out.append('<form method="get" action="search" class="filters devices people">')
    out.append(f'<label class="q">Поиск<br><input type="search" name="q" value="{esc(q)}" '
               f'placeholder="ЛС, ФИО, телефон, MAC, IP" autocomplete="off" '
               f'autofocus></label>')
    def _sel(name: str, label: str, values, current: str, all_label: str,
             onch: str = "") -> str:
        opts = [f'<option value=""{"" if current else " selected"}>{esc(all_label)}</option>']
        for val in values:
            sel = " selected" if val == current else ""
            opts.append(f'<option value="{esc(val)}"{sel}>{esc(val)}</option>')
        return (f'<label>{esc(label)}<br><select name="{name}"{onch}>'
                + "".join(opts) + '</select></label>')

    _nasp_ch = (' onchange="var f=this.form;if(f.street)f.street.value=\'\';'
                'if(f.house)f.house.value=\'\';f.submit();"')
    out.append(_sel("nasp", "Населённый пункт", addr_nasps(conn), nasp,
                    "все населённые пункты", _nasp_ch).replace("<label>", '<label class="fnasp">', 1))
    _search_on = bool(q or what or nasp or street or house)
    out.append('<div class="fbtns"><button class="btn">Найти</button>'
               + ('<a class="link" href="search">Сбросить</a>' if _search_on else '')
               + '</div>')
    if what:
        out.append(f'<input type="hidden" name="what" value="{esc(what)}">')
    if nasp:
        _street_ch = ' onchange="var f=this.form;if(f.house)f.house.value=\'\';f.submit();"'
        out.append('<div class="faddr">'
                   + _sel("street", "Улица", addr_streets(conn, nasp), street, "все улицы", _street_ch)
                   + _sel("house", "Дом", addr_houses(conn, nasp, street or None), house,
                          "все дома", ' onchange="this.form.submit()"')
                   + '</div>')
    if per != SEARCH_PER_PAGE[0]:
        out.append(f'<input type="hidden" name="per" value="{per}">')
    out.append('</form>')
    # Подсказки-даталисты заменены выпадающими списками: незачем грузить адресный
    # справочник в страницу, если выбор идёт из списка.

    if not has_filter:
        # Полоса-путеводитель: сколько чего в системе и переход в раздел. Одна строка —
        # владелец просил главную без нагромождения, но и не пустую. Числа считаются из
        # базы теми же запросами, что и на самих страницах, чтобы значения совпадали.
        def _cnt(sql: str, *args) -> int:
            try:
                return conn.execute(sql, args).fetchone()[0] or 0
            except sqlite3.OperationalError:
                return 0

        def _item(lab: str, val: str, cls: str, href: str, tip: str) -> str:
            return (f'<a class="item {cls}" href="{href}" title="{esc(tip)}">'
                    f'<span class="lab">{esc(lab)}</span><span class="val">{val}</span></a>')

        n_people = _cnt("SELECT COUNT(DISTINCT COALESCE(NULLIF(ls,''), customer_id, name)) "
                        "FROM subscribers")
        n_dev = _cnt("SELECT COUNT(*) FROM devices")
        n_off = _cnt("SELECT COUNT(*) FROM devices d WHERE COALESCE((SELECT alive FROM liveness WHERE kind='device' AND object_id=d.id), d.snmp_ok)=0")
        n_ok = max(0, n_dev - n_off)
        n_assets = _cnt("SELECT COUNT(*) FROM assets")
        n_ev = _cnt("SELECT COUNT(*) FROM events "
                    "WHERE ts >= datetime('now','-1 day','localtime')")
        out.append('<div class="infostrip">' + "".join([
            _item("Абоненты", str(n_people), "", "search?what=" + urllib.parse.quote("абонент"),
                  "все абоненты из выгрузки биллинга"),
            _item("Оборудование сети", str(n_dev), "", "devices",
                  "коммутаторы, роутеры и OLT, которые опрашивает сборщик"),
            _item("Не в сети", str(n_off), "alarm" if n_off else "good", "devices?status=bad",
                  "нет успешного ответа SNMP на последний опрос (отвечают: %d)" % n_ok),
            _item("Устройства сети", str(n_assets), "", "assets",
                  "камеры, регистраторы и прочее из справочника устройств"),
            _item("События за сутки", str(n_ev), "", "journal",
                  "изменения адресов и портов за последние сутки"),
        ]) + '</div>')
        out.append('<div class="hint" style="margin:8px 0 0">'
                   'например: 11008 · Иванов · 921 507-61-14 · 14:CC:20:E6:92:49</div>')
        out.append('<div class="small" id="recent" style="margin-top:4px"></div>')
        out.append("""<script>(function(){var f=document.querySelector('form.filters'),
          b=document.getElementById('recent'); if(!f||!b)return; var k='equip_recent';
          function esc(t){return String(t).replace(/[<>&"]/g,function(c){return {'<':'&lt;','>':'&gt;','&':'&amp;','"':'&quot;'}[c];});}
          function draw(){var a=[];try{a=JSON.parse(localStorage.getItem(k)||'[]');}catch(e){}
            b.innerHTML=a.length?'Недавние: '+a.map(function(q){return '<a href="search?q='+encodeURIComponent(q)+'">'+esc(q)+'</a>';}).join(' · '):'';}
          f.addEventListener('submit',function(){var e=f.querySelector('input[name=q]'),q=e?e.value.trim():'';
            if(!q)return; var a=[];try{a=JSON.parse(localStorage.getItem(k)||'[]');}catch(x){}
            a=[q].concat(a.filter(function(x){return x!==q;})).slice(0,5); localStorage.setItem(k,JSON.stringify(a));});
          draw();})();</script>""")
        return "\n".join(out)

    limit = 50
    sections: list[str] = []

    # Страница — только поиск абонентов (владелец: «не будем делать сборную солянку, страница
    # поиска будет для поиска абонентов»). Оборудование сети и устройства ищутся в своих разделах.
    subs_rows: list[dict] = []
    subs = []
    # Отбор в базе идёт по нормализованным копиям полей (phone_digits, name_key, address_key),
    # иначе «+7 921 953-16-71» не совпадал с «9219531671» и кандидат даже не доходил до
    # проверки. Условия собираются из разобранного запроса (searchq) — по одному на каждый
    # способ ввода: цифры телефона и счёта, MAC, слова адреса, текст без разделителей.
    # Колонки пишем с алиасом таблицы: `ls` есть и у абонента, и у услуги — без этого
    # SQL отвечает «ambiguous column name», отбор падал и запрос молча уходил в откат.
    conds, params = [], []
    for form in sq["phone_forms"]:
        if not form:
            continue
        # = — точный номер, LIKE — абонент записан с добавочным/другим кодом
        conds.append("(s.phone_digits = ? OR s.phone_digits LIKE ?)")
        params += [form, f"%{form}"]
    # Лицевой счёт: цифры без ведущих нулей либо префикс ЮЛ/ИП; иначе телефон шёл бы в счёт.
    ls_python = False
    if sq["digits_nolead"] and (q.isdigit() or re.match(r"^[А-Яа-яЁёA-Za-z]{1,4}[-\s]*\d", q)):
        if q.isdigit():
            # цифры ASCII: LTRIM снимает только ведущие нули, не трогая середину номера
            ls_norm = "REPLACE(REPLACE(REPLACE(REPLACE(COALESCE(s.ls,''),'-',''),' ',''),'.',''),'/','')"
            conds.append(f"({ls_norm} = ? OR LTRIM({ls_norm}, '0') = ?)")
            params += [sq["digits_nolead"], sq["digits_nolead"]]
        else:
            # SQLite UPPER не знает кириллицу: для ЮЛ/ИП отбираем строки с ЛС и сверяем в Python
            conds.append("COALESCE(s.ls,'') <> ''")
            ls_python = True
    if sq["mac"]:
        conds.append("(UPPER(REPLACE(REPLACE(COALESCE(c.mac,''), ':', ''), '-', '')) = ?)")
        params.append(sq["mac_key"])
    for word in sq["words"]:
        conds.append("(s.address_key LIKE ? OR s.name_key LIKE ?)")
        params += [f"%{word}%", f"%{word}%"]
    if sq["norm_text"]:
        conds.append("(s.name_key LIKE ? OR s.address_key LIKE ? OR s.phone_digits LIKE ?)")
        params += [f"%{sq['norm_text']}%", f"%{sq['norm_text']}%", f"%{sq['norm_text']}%"]
    where = ("(" + " OR ".join(conds) + ")") if conds else "1"
    # Без текстового отбора это список всех абонентов: LIMIT его обрезал, и число в заголовке
    # расходилось с числом абонентов в полосе на главной. Ограничение нужно против широких
    # LIKE-запросов, а не против полного списка.
    row_cap = 20000 if (not conds or ls_python) else 6000
    # IP ищем отдельно: он лежит в услуге, а не в справочнике абонентов
    try:
        if q:
            rows = conn.execute(f"""SELECT s.*, c.params_id, c.mac, c.ip, c.account_id
                                      FROM subscribers s
                                      LEFT JOIN clients c ON c.customer_id = s.customer_id
                                     WHERE {where} OR COALESCE(c.ip,'') LIKE ?
                                     LIMIT {row_cap}""", (*params, f"%{q}%")).fetchall()
        else:
            rows = conn.execute(f"""SELECT s.*, c.params_id, c.mac, c.ip, c.account_id
                                      FROM subscribers s
                                      LEFT JOIN clients c ON c.customer_id = s.customer_id
                                     WHERE {where}
                                     LIMIT {row_cap}""", params).fetchall()
    except sqlite3.OperationalError:
        # на случай старой базы без нормализованных колонок — откат на прямое сравнение
        rows = conn.execute("""SELECT s.*, c.params_id, c.mac, c.ip, c.account_id
                                 FROM subscribers s
                                 LEFT JOIN clients c ON c.customer_id = s.customer_id
                                WHERE COALESCE(s.name,'') LIKE ? OR COALESCE(s.ls,'') LIKE ?
                                   OR COALESCE(s.address,'') LIKE ? OR COALESCE(s.phone,'') LIKE ?
                                   OR COALESCE(c.mac,'') LIKE ? OR COALESCE(c.ip,'') LIKE ?
                                LIMIT {row_cap}""", [f"%{q}%"] * 6).fetchall()
    for r in rows:
        if not _addr_parts_ok(r, nasp, street, house):
            continue
        if not q or _sub_hit(sq, r):
            subs.append(r)
    seen, dedup = set(), []
    for r in subs:
        key = (r["ls"] or r["params_id"] or r["customer_id"] or r["name"])
        if key in seen:
            continue
        seen.add(key)
        dedup.append(r)
    for r in dedup:
        pid = r["params_id"]
        link = (f'client?params_id={pid}' if pid else
                (f'client?account_id={r["account_id"]}' if r["account_id"] else
                 (f'client?customer_id={r["customer_id"]}' if r["customer_id"] else
                 (f'client?mac={esc(r["mac"])}' if r["mac"] else ""))))
        subs_rows.append({
            "title": r["name"] or "—",
            "addr": r["address"] or "",
            "extra": f'{r["ls"] or ""}',
            "contact": r["phone"] or "",
            "state": (r["status"] or "", "small"),
            "mac": r["mac"] or "",
            "link": link,
            "button": "карточка и диагностика",
        })

    # --- абоненты биллинга
    if subs_rows:
        # «На связи» — по таблице MAC: видно ли устройство абонента на сети прямо сейчас.
        _macs = [p["mac"] for p in subs_rows if p["mac"]]
        net = core.mac_last_seen(conn, _macs)
        net_now = core.mac_seen_now(conn, _macs)

        def _sortkey(p):
            if sort == "addr":
                return (p["addr"] or "").lower()
            if sort == "status":
                return (p["state"][0] or "").lower()
            if sort == "seen":
                return net.get((p["mac"] or "").upper()) or ""
            return p["title"].lower()

        subs_rows.sort(key=_sortkey, reverse=(dr == "desc"))
        total_people = len(subs_rows)
        pages = max(1, -(-total_people // per))
        page = min(page, pages)
        window = subs_rows[(page - 1) * per: page * per]
        places = mac_best_places(conn, [p["mac"] for p in window if p["mac"]])
        rows = []
        for p in window:
            if p["mac"]:
                _seen = net.get(p["mac"].upper())
                # Один ответ на «клиент в сети?»: MAC в текущем снимке FDB — «на связи»,
                # иначе «не в сети» и когда видели последний раз. Так же отвечают порт и «Где».
                if p["mac"].upper() in net_now:
                    state_text, state_cls = ("на связи", "chip ok")
                elif _seen:
                    state_text, state_cls = (f"не в сети · {fmt_dt(_seen)}", "chip bad")
                else:
                    state_text, state_cls = ("не в сети", "chip bad")
                _lab, _, _when = state_text.partition(" · ")
                net_cell = (f'<span class="{state_cls}">{esc(_lab)}</span>'
                            + (f'<div class="small">{esc(_when)}</div>' if _when else ""))
            else:
                net_cell = '<span class="small">—</span>'
            # Лицевой счёт и телефон — под именем: это один и тот же «кто», и отдельными
            # столбцами они растягивали таблицу поиска на 1996 px против полосы 1160.
            _st_full = tidy_status((p["state"][0] if p["state"] else "") or "—") or "—"
            _sm = re.match(r"^(.*?)\s*\((.*)\)\s*$", _st_full)
            _st_lab = (_sm.group(1) if _sm else _st_full).strip()
            _st_note = (_sm.group(2) if _sm else "").strip()
            _st_low = _st_lab.lower()
            if "блок" in _st_low:
                _st_lab = "блокировка"
            _st_cls = ("ok" if _st_low.startswith(("актив", "работ", "подключ"))
                       else ("bad" if "блок" in _st_low else "warn"))
            _st_cell = (f'<span class="st {_st_cls}">{esc(_st_lab)}</span>'
                        + (f'<div class="small">{esc(_st_note)}</div>' if _st_note else ""))
            _who = " · ".join(x for x in ((f'ЛС {p["extra"]}' if p["extra"] else ""),
                                          (fmt_phone(p["contact"]) if p["contact"] else "")) if x)
            _mac_key = re.sub(r"[^0-9A-F]", "", (p["mac"] or "").upper())
            place = places.get(_mac_key)
            if place is not None:
                is_onu = access_kind(place) == "pon"
                if is_onu and place["onu_port"]:
                    port = str(place["onu_port"]) + (f':{place["onu_no"]}' if place["onu_no"] else "")
                    kind = "терминал"
                else:
                    port = core.port_title(place["if_name"], place["if_descr"], place["if_index"])
                    kind = "порт"
                dev = (f'<a href="device?id={place["device_id"]}">'
                       f'{esc(dlabel(place, ip=False))}</a>')
                plink = port_link_html(
                    place["device_id"], place["if_index"], port,
                    f'{kind} {port}',
                    place["onu_index"] if is_onu else None, place["onu_no"] if is_onu else None)
                # Место из истории: статус уже стоит в «На связи», отдельной строкой
                # «последнее место» он только дублировал её. Пояснение — в подсказке.
                _hist_tip = (' title="последнее известное место; сейчас MAC здесь не виден"'
                             if "hist_last_seen" in place.keys() else "")
                where = (f'<span class="where-line"{_hist_tip}>{dev}'
                         f'<span class="sep">·</span>{plink}</span>')
            elif p["mac"]:
                where = ('<div class="small" title="MAC не виден на абонентском порту '
                         'коммутатора и не привязан к терминалу OLT">не найден</div>')
            else:
                where = '<span class="small">—</span>'
            _name = (f'<a href="{p["link"]}" title="{esc(p["title"])} — диагностика">{esc(p["title"])}</a>'
                     if p["link"] else f'<b>{esc(p["title"])}</b>')
            rows.append(
                f'<tr class="rowlink" data-href="{p["link"] or ""}"><td class="who">{_name}'
                + (f'<div class="small mono">{esc(_who)}</div>' if _who else "")
                + '</td>'
                f'<td class="small addr"><div class="clamp2">{esc(addr_clean_text(p["addr"]) or "—")}</div></td>'
                f'<td class="st-cell">{_st_cell}</td>'
                f'<td class="mono small">{esc(p["mac"] or "")}</td>'
                f'<td class="place">{where}</td>'
                f'<td class="nowrap">{net_cell}</td></tr>')
        _list_title = "Абоненты"
        if what.lower() in ("абонент", "абоненты") and not q and not (nasp or street or house):
            _list_title = "Все абоненты"
        _addr_note = ""
        if nasp or street or house:
            _addr_note = (" · " + esc(addr_line(nasp, street, house, sep=", ")))

        def _th(key, label, tip="", w=0):
            cur = sort == key
            nxt = "desc" if cur and dr != "desc" else "asc"
            url = _qs(base, "search", sort=key, dr=(nxt if nxt != "asc" else ""), page="")
            mark = " ↓" if cur and dr == "desc" else (" ↑" if cur else " ↕")
            t = f' title="{esc(tip)}"' if tip else ""
            st = f' style="width:{w}px"' if w else ""
            return f'<th class="th-sort"{st}><a href="{url}"{t}>{esc(label)}{mark}</a></th>'

        _row_js = ('<script>(function(){document.querySelectorAll("tr.rowlink").forEach('
                   'function(tr){tr.addEventListener("click",function(e){'
                   'if(e.target.closest("a,button,form"))return;var h=tr.dataset.href;'
                   'if(h)location.href=h;});});})();</script>')
        sections.insert(0, f'<h2>{_list_title}{_addr_note} — {total_people}</h2>'
                           '<table class="people"><tr>'
                           + _th("name", "Абонент", "ФИО, лицевой счёт и телефон под именем", 200)
                           + _th("addr", "Адрес", "сортировать по адресу", 175)
                           + _th("status", "Статус", "сортировать по статусу в биллинге", 110)
                           + '<th style="width:150px">MAC</th>'
                           + '<th style="width:225px">Где</th>'
                           + _th("seen", "На связи", "виден ли MAC абонента на сети сейчас", 110)
                           + '</tr>'
                           + "".join(rows) + '</table>'
                           + _row_js
                           + _pager(base, "page", page, per, total_people))

    if not sections:
        # Оборудование сети (коммутаторы, OLT) в этом поиске не показываем — у него свой раздел.
        # Но если запрос похож на устройство, честно отправляем туда, а не молчим «ничего не нашлось».
        hint = ""
        needle = (q or "").strip()
        if needle:
            try:
                got = conn.execute(
                    "SELECT id FROM devices WHERE ip=? OR UPPER(sysname)=? "
                    "OR UPPER(COALESCE(model,'')) LIKE ? LIMIT 1",
                    (needle, needle.upper(), f"%{needle.upper()}%")).fetchone()
            except Exception:
                got = None
            if got:
                hint = (f' Сетевое оборудование ищется в разделе '
                        f'<a href="devices?q={urllib.parse.quote(needle)}">Сетевое оборудование</a>.')
        # Пустой ответ — не тупик: следующий шаг оператора — проверить, не наше ли это
        # оборудование или камера. Даём оба перехода с перенесённым запросом.
        _qt = urllib.parse.quote(needle)
        out.append('<div class="card">Ничего не нашлось. Проверьте написание или поищите '
                   'без фильтров: по лицевому счёту, ФИО, MAC, IP или адресу.' + hint +
                   f' Поискать в разделах: <a href="devices?q={_qt}">сетевое оборудование</a> · '
                   f'<a href="assets?q={_qt}">устройства сети</a>.</div>')
    else:
        out.extend(sections)
    return "\n".join(out)


def _asset_hit(sq: dict, asset) -> bool:
    """Подходит ли устройство справочника под запрос.

    MAC сравниваем канонически (раньше «aa-bb-cc-dd-ee-ff» не находил «AA:BB:…»), адрес —
    по словам, остальное — подстрокой по всем полям сразу.
    """
    if sq["mac"] and searchq.mac_key(asset["mac"]) == sq["mac_key"]:
        return True
    addr = [asset["nasp"], asset["street"], asset["house"], asset["place"]]
    if searchq.words_hit(sq, *addr):
        return True
    return searchq.text_hit(sq, asset["ip"], asset["mac"], asset["model"], asset["name"],
                            asset["comment"], *addr)


def find_onus_by_serial(conn, q: str) -> list[dict]:
    """Терминалы ONU по серийнику (HWTC…, BDCM…), MAC терминала или куску серийника.

    Возвращает терминал вместе с абонентом за ним: абонента ищем по номерам, которые видно
    на интерфейсе этого терминала (`mac_seen` по индексу ONU), — прямой связи «серийник ↔
    лицевой счёт» в базах нет, а MAC терминала в биллинге не хранится (проверено: 0 из 4185).
    """
    needle = searchq.norm_text(q).upper()
    mac = searchq.mac_key(q)
    if not needle and not mac:
        return []
    try:
        # Отбор в базе по нормализованным ключам (serial_key/onu_mac_key). Серийник и MAC —
        # разные способы найти ОДИН терминал, поэтому условия соединяем через ИЛИ, а не И:
        # серийник вида HWTC… сам выглядит как hex и раньше подходил под «похоже на MAC»,
        # из-за чего терминал отсекался собственным же условием.
        conds, params = ["COALESCE(o.serial, '') <> ''"], []
        for_branch = []
        if needle:
            for_branch.append("o.serial_key LIKE ?")
            params.append(f"%{needle}%")
        if mac:
            for_branch.append("o.onu_mac_key = ?")
            params.append(mac)
        if for_branch:
            conds.append("(" + " OR ".join(for_branch) + ")")
        rows = conn.execute(f"""
            SELECT o.onu_index, o.serial, o.onu_mac, o.status, o.pon_port, o.onu_no,
                   o.rx_power, o.distance_m, d.id AS device_id, d.ip AS device_ip,
                   (SELECT pr.code FROM profiles pr WHERE pr.id = d.profile_id) AS pcode
              FROM onus o JOIN devices d ON d.id = o.device_id
             WHERE {' AND '.join(conds)}
             ORDER BY d.ip, o.serial""", params).fetchall()
    except sqlite3.OperationalError:
        return []
    out = []
    for r in rows:
        item = dict(r)
        item["ls"] = item["who_name"] = None
        # абонент: MAC услуг, видимые на интерфейсе этого терминала
        who = conn.execute("""
            SELECT c.ls, c.name FROM mac_seen m
              JOIN clients c ON UPPER(c.mac) = UPPER(m.mac)
             WHERE m.device_id = ? AND m.if_index = ?
             LIMIT 1""", (r["device_id"], r["onu_index"])).fetchone()
        if who:
            item["ls"], item["who_name"] = who["ls"], who["name"]
        out.append(item)
    return out


def _sub_hit(sq: dict, row) -> bool:
    """Подходит ли абонент под разобранный запрос — с учётом формата записи.

    Телефон и лицевой счёт сравниваем по цифрам («+7 921 953-16-71» = «79219531671»),
    MAC — в каноническом виде, адрес — по словам («Медниково 42А»), остальное — подстрокой
    (ФИО, название, IP, примечание). Номер услуги из биллинга в деле не участвует: поддержка
    его не диктует, а по нему всплывали чужие абоненты.
    """
    name = row["name"]
    phone = row["phone"] if "phone" in row.keys() else ""
    if sq["phone_forms"] and searchq.phone_hit(sq, phone):
        return True
    if sq["digits_nolead"] and searchq.ls_hit(sq, row["ls"]):
        return True
    if sq["mac"] and searchq.mac_key(row["mac"] if "mac" in row.keys() else "") == sq["mac_key"]:
        return True
    if searchq.words_hit(sq, row["address"]):
        return True
    if searchq.text_hit(sq, name, row["address"], row["ls"], row["phone"],
                        row["ip"] if "ip" in row.keys() else ""):
        return True
    # телефон может быть записан через 8, а ищут через +7 — сравниваем и хвосты номеров
    return bool(sq["digits"]) and len(sq["digits"]) >= 7 and \
        searchq.norm_phone(row["phone"] or "").endswith(sq["digits"][-7:])


def _part_ok(value: str | None, want: str) -> bool:
    """Сравнение части адреса без учёта регистра и лишних слов («д.», «кв.»)."""
    need = (want or "").strip().lower()
    if not need:
        return True
    have = (value or "").strip().lower()
    return need in have or have in need



def profiles_html(conn) -> str:
    """Справочник профилей: один список — профиль устройства целиком.

    Профиль PON — такой же профиль устройства, только помимо стандартных таблиц (имя, модель,
    порты, MAC) он читает ещё и вендорские таблицы ONU. Поэтому здесь одна таблица, а не две.
    """
    rows = conn.execute("""SELECT p.code, p.title, p.kind, p.oid, COUNT(d.id) n,
                                  (SELECT COUNT(*) FROM onus o JOIN devices dd ON dd.id=o.device_id
                                    WHERE dd.profile_id=p.id) onu_n
                           FROM profiles p LEFT JOIN devices d ON d.profile_id=p.id
                           GROUP BY p.id ORDER BY p.kind DESC, n DESC, p.code""").fetchall()
    out = ['<div class="phead"><h2>Профили SNMP</h2></div>',
           '<div class="small">Профиль задаёт, что опрашивать у устройства. Подбирается сам; '
           'сменить можно в карточке устройства. '
           '<span class="info" title="Набор OID по sysObjectID/sysDescr (для OLT — ещё проба таблиц ONU). '
           'Профиль PON — тот же профиль устройства, плюс вендорские таблицы ONU.">i</span></div>',
           # «Что читаем» — счётчик групп вместо перечисления вендорских таблиц, «Номер
           # терминала ONU» — да/нет: подробности в подсказках, иначе таблица шире полосы.
           '<table><tr><th>Профиль</th><th>Что читаем</th>'
           '<th title="умеем ли получать номер ONU по данным профиля">ONU по S/N</th>'
           '<th>Устройств</th><th>ONU</th></tr>']
    for r in rows:
        try:
            keys = list(json.loads(r["oid"] or "{}").keys())
        except (ValueError, TypeError):
            keys = []
        kind = r["kind"] or "snmp"
        if kind == "pon":
            # Разбор вендорских таблиц ONU — справочный текст, и в столбце он растягивал
            # таблицу на полторы полосы. В строке — сколько групп читаем, подробности в подсказке.
            _onu_tabs = PON_FIELDS_HINT.get(r["code"], "")
            what = f'PON, групп: {len(keys) or "—"}'
            what_tip = _onu_tabs
            rule = ("да" if core.ONU_INDEX_RULES.get(r["code"])
                    else '<span class="warn">нет</span>')
            rule_tip = ("" if core.ONU_INDEX_RULES.get(r["code"])
                        else "номер терминала берём только из служебного индекса ONU")
        else:
            what = f'групп: {len(keys)}' if keys else "MIB-II"
            what_tip = ""
            rule = "—"
            rule_tip = ""
        out.append(f'<tr><td><a href="profile?code={esc(r["code"])}" title="{esc(r["code"])}">'
                   f'{esc(r["title"] or r["code"])}</a></td>'
                   f'<td class="small"'
                   + (f' title="{esc(what_tip)}"' if what_tip else "")
                   + f'>{esc(what)}</td>'
                   f'<td class="small"' + (f' title="{esc(rule_tip)}"' if rule_tip else "")
                   + f'>{rule}</td><td class="num">{r["n"]}</td>'
                   f'<td class="num">{r["onu_n"] or ""}</td></tr>')
    out.append("</table>")
    return "".join(out)


def profile_html(conn, code: str) -> str:
    """Что содержится в конкретном профиле: OID, определение, устройства."""
    code = (code or "").strip()
    if not code:
        return '<div class="card bad">Профиль не указан</div>'
    out = [f'<div class="phead"><h2>Профиль {esc(code)}</h2>'
           '<div class="row"><a class="btn2" href="profiles">Все профили</a></div></div>']

    # --- профиль PON
    pdef = core.OLT_PROFILES.get(code)
    if pdef:
        out.append(f'<div class="card"><div class="grid2">'
                   f'<div><span class="k">Тип</span>профиль устройства: PON (OLT) — стандартные таблицы + таблицы ONU</div>'
                   f'<div><span class="k">Название</span>{esc(pdef.get("title") or "")}</div>'
                   f'<div><span class="k">Что отдаёт</span>{esc(PON_FIELDS_HINT.get(code, "—"))}</div>'
                   f'<div><span class="k">Определяется</span>пробой таблицы ONU этого вендора '
                   f'(порядок проб: {", ".join(core.OLT_TRY_ORDER)})</div></div></div>')
        rows = [("Таблица ONU (MAC/серийник)", pdef.get("onu_mac"), "список терминалов на OLT"),
                ("Состояние ONU", pdef.get("onu_status"), "в работе или нет связи"),
                ("Таблица MAC на OLT (FDB)", pdef.get("fdb"),
                 f'какой абонентский MAC за каким ONU (формат {pdef.get("fdb_format") or "обычный"})')]
        out.append("<h3>Основные таблицы</h3>")
        out.append("<table><tr><th>Что берём</th><th>OID</th><th>Зачем</th></tr>")
        for title, oid, why in rows:
            oid_txt = f'<span class="mono">{esc(oid)}</span>' if oid else '<span class="warn">нет</span>'
            out.append(f'<tr><td>{esc(title)}</td><td>{oid_txt}</td><td class="small">{esc(why)}</td></tr>')
        out.append("</table>")

        extra = core.ONU_EXTRA.get(code) or {}
        out.append("<h3>Дополнительные поля ONU</h3>")
        if extra:
            out.append("<table><tr><th>Поле в карточке</th><th>OID</th><th>Что показывает</th></tr>")
            for key, oid in extra.items():
                label, why = ONU_EXTRA_LABELS.get(key, (key, ""))
                out.append(f'<tr><td>{esc(label)}</td><td class="mono">{esc(oid)}</td>'
                           f'<td class="small">{esc(why)}</td></tr>')
            out.append("</table>")
        else:
            out.append('<div class="small">Эта модель дополнительных полей по SNMP не отдаёт: '
                       'в карточке ONU будут только серийник, состояние и MAC.</div>')

        rule = core.ONU_INDEX_RULES.get(code)
        rtxt = ONU_INDEX_TEXT.get(rule)
        out.append("<h3>Номер терминала на PON-порту</h3>")
        if rtxt:
            out.append(f'<div class="small">{esc(rtxt[0])} — {esc(rtxt[1])}. '
                       f'Иначе один и тот же ONU показывался дважды: и как порт, и как служебный индекс.</div>')
        else:
            out.append('<div class="small">Формула индекса для этого профиля не разобрана: в карточке '
                       'порт и номер терминала пустые, виден только служебный индекс ONU. '
                       'Порт можно узнать в консоли OLT по этому индексу.</div>')

        # Профиль PON — это профиль устройства целиком: печатаем и стандартную часть,
        # иначе непонятно, что вместе с таблицами ONU читается обычный набор.
        prow = conn.execute("SELECT oid FROM profiles WHERE code=?", (code,)).fetchone()
        try:
            oids = json.loads((prow["oid"] if prow else None) or "{}")
        except (ValueError, TypeError):
            oids = {}
        out.append("<h3>Стандартные таблицы (читаются у всех устройств)</h3>")
        out.append("<table><tr><th>Группа OID</th><th>Что это даёт</th></tr>")
        for k in (list(oids.keys()) or list(core.BASE_OIDS.keys())):
            label, why = OID_LABELS.get(k, (k, ""))
            out.append(f'<tr><td>{esc(label)}</td><td class="small">{esc(why)}</td></tr>')
        out.append("</table>")

        devs = _dev_rows(conn, "d.profile_id=(SELECT id FROM profiles WHERE code=?)", (code,))
        out.append(f"<h3>Устройства с этим профилем ({len(devs)})</h3>")
        out.append(_dev_table(devs))
        return "".join(out)

    # --- профиль опроса SNMP
    prow = conn.execute("SELECT * FROM profiles WHERE code=?", (code,)).fetchone()
    if prow:
        n = conn.execute("SELECT COUNT(*) c FROM devices WHERE profile_id=?", (prow["id"],)).fetchone()["c"]
        try:
            oids = json.loads(prow["oid"] or "{}")
        except (ValueError, TypeError):
            oids = {}
        pens = [p for p, c2 in core.VENDOR_PENS.items() if c2 == code]
        words = dict(core.VENDOR_WORDS).get(code) or ()
        out.append(f'<div class="card"><div class="grid2">'
                   f'<div><span class="k">Тип</span>профиль опроса (SNMP)</div>'
                   f'<div><span class="k">Название</span>{esc(prow["title"] or "")}</div>'
                   f'<div><span class="k">Устройств</span>{n}</div>'
                   f'<div><span class="k">Определяется</span>'
                   + ("по sysObjectID (номер предприятия: " + ", ".join(map(str, pens)) + ")"
                      if pens else "по словам в sysDescr: " + ", ".join(words) if words else "вручную")
                   + '</div></div></div>')
        out.append("<h3>Что читаем</h3>")
        keys = list(oids.keys()) or []
        if not keys:
            out.append('<div class="small">В базе для этого профиля OID не заданы: используется общий набор '
                       'стандартных MIB-II (имя, модель, аптайм, порты, таблица MAC).</div>')
            keys = list(core.BASE_OIDS.keys())
        out.append("<table><tr><th>Группа OID</th><th>OID</th><th>Что это даёт</th></tr>")
        for k in keys:
            oid = oids.get(k) or core.BASE_OIDS.get(k) or ""
            label, why = OID_LABELS.get(k, (k, ""))
            out.append(f'<tr><td>{esc(label)}</td><td class="mono">{esc(str(oid))}</td>'
                       f'<td class="small">{esc(why)}</td></tr>')
        out.append("</table>")
        if pens or words:
            out.append("<h3>По каким признакам подбирается</h3><div class='small'>"
                       + ("Номер предприятия в sysObjectID: " + ", ".join(map(str, pens)) + ". " if pens else "")
                       + ("Слова в sysDescr/sysName: " + ", ".join(words) if words else "")
                       + "</div>")
        devs = _dev_rows(conn, "d.profile_id=?", (prow["id"],))
        out.append(f"<h3>Устройства с этим профилем ({len(devs)})</h3>")
        out.append(_dev_table(devs))
        return "".join(out)

    out.append(f'<div class="card bad">Профиль «{esc(code)}» не найден ни среди профилей опроса, '
               f'ни среди профилей PON.</div>')
    return "".join(out)


def _shaper_last(conn, device_id: int) -> str:
    """Последняя запись журнала шейпера по этой голове — для плашки на карточке.

    Путь журнала можно задать в настройках; по умолчанию — в каталоге журналов.
    """
    path = st.effective(conn, "shaper.log_path") or os.path.join(config.log_dir(), "olt_shaper.log")
    try:
        with open(path, errors="replace") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - 200_000))
            lines = f.read().splitlines()
    except OSError:
        return ""
    key = f"головы {device_id}"
    for line in reversed(lines):
        if key in line and ("применено" in line or "выключен" in line or "запуск" in line):
            return line.strip()
    return ""


def device_html(conn, device_id: int, show_transit: bool = False, flt: str = "") -> str:
    d = conn.execute(
        f"""SELECT d.*, {ADDR_SUBQUERY},
                   COALESCE(lv.alive, d.snmp_ok) net_alive, lv.checked_at net_at, lv.src net_src
            FROM devices d
            LEFT JOIN liveness lv ON lv.kind='device' AND lv.object_id=d.id
            WHERE d.id=?""", (device_id,)).fetchone()
    if not d:
        return '<div class="card bad">Устройство не найдено</div>'
    profile_title = ""
    profile_code = ""
    profile_kind = "snmp"
    if d["profile_id"]:
        pr = conn.execute("SELECT code, title, kind FROM profiles WHERE id=?", (d["profile_id"],)).fetchone()
        if pr:
            profile_code = pr["code"]
            profile_title = pr["title"] or pr["code"]
            profile_kind = pr["kind"] or "snmp"
    # Профиль PON: он же и профиль опроса, внутри — вендорские таблицы ONU.
    olt_code = profile_code if profile_code in core.OLT_PROFILES else (d["pon_profile"] or "")
    if olt_code and profile_kind != "pon":
        olt_code = ""
    ports = conn.execute(
        """SELECT p.*,
                  -- Число MAC на порту: на аплинках адреса абонентов не храним, поэтому берём
                  -- запомненное число из последнего опроса, иначе — реальные строки.
                  COALESCE(NULLIF(p.fdb_macs, 0),
                           (SELECT COUNT(*) FROM mac_seen m WHERE m.device_id=p.device_id
                              AND m.if_index=p.if_index)) macs
             FROM ports p WHERE p.device_id=? ORDER BY p.if_index""", (device_id,)).fetchall()
    # На OLT в таблице интерфейсов есть по строке на каждую ONU (pon0/0/1:2 и т. п.) — это те же
    # терминалы, что и в таблице ONU ниже. Раньше они показывались дважды, разными списками;
    # оставляем один список — ONU, там же виден реальный номер терминала.
    # Интерфейсы ONU (pon0/0/1:2) — это те же терминалы, что и в разделе «ONU»: их убираем из
    # таблицы портов, чтобы не было двух списков одного и того же. Признак: имя содержит «pon»
    # И номер терминала после двоеточия. По одному двоеточию судить нельзя — у D-Link и HPE
    # «1:9» это обычный физический порт, и такой фильтр выбрасывал половину портов коммутатора.
    # Служебные интерфейсы (bridge, vlan, loopback, туннели) — не порты: их нельзя пометить
    # аплинком и на них не может быть подключён абонент. У MikroTik именно они ломали список:
    # он начинался с lo, а ether1 оказывался вторым.
    ports = [p for p in ports
             if core.is_physical_iface(p["if_type"], p["if_name"] or p["if_descr"])]
    # Порядок — по возрастанию индекса: служебные интерфейсы отсеяны выше, поэтому список
    # идёт как на самом устройстве (1, 2, 3 …), а не вперемешку по именам.
    ports.sort(key=lambda p: p["if_index"])
    onu_ifaces = [p for p in ports if is_onu_iface(p["if_name"])]
    if onu_ifaces:
        ports = [p for p in ports if not is_onu_iface(p["if_name"])]
    cons = port_connections(conn, device_id)
    is_olt = bool(conn.execute(
        """SELECT 1 FROM profiles WHERE id=? AND (code='olt' OR kind='pon')""",
        (d["profile_id"],)).fetchone()) if d["profile_id"] else False
    has_pon = bool(conn.execute("SELECT 1 FROM onus WHERE device_id=? LIMIT 1", (device_id,)).fetchone())
    is_olt = is_olt or has_pon
    # Адрес, введённый в карточке руками, показываем первым: если человек его указал,
    # он и должен видеть свой адрес, а не тот, что подобрала автоматическая привязка.
    # «номер дома» и «Без дома» — служебные значения справочника биллинга, а не адрес: в шапке
    # они читались как часть адреса («Адрес установки: номер дома, в замке»).
    own_addr = addr_line(d["nasp"], d["street"], d["house"])
    # addr_short() уже выкидывает заглушки справочника («Без улицы», «Без дома», «номер дома»)
    cat_addr = addr_short(d["addr_name"])
    address = own_addr or cat_addr or "—"
    # Расхождение с справочником показываем в подсказке к адресу, а не отдельной строкой
    addr_note = "diff" if (own_addr and cat_addr
                           and cat_addr.replace(" ", "") != own_addr.replace(" ", "")) else ""
    # Аплинк показываем именами портов: служебные номера на MikroTik/D-Link не совпадают
    # с номерами портов, и «аплинк 6» человеку ничего не говорит.
    _names = {p["if_index"]: (p["if_name"] or p["if_descr"] or f'порт {p["if_index"]}') for p in ports}
    uplink_txt = (", ".join(_names.get(i, str(i)) for i in
                            sorted(int(x) for x in str(d["uplink"] or "").replace(";", ",").split(",")
                                   if x.strip().isdigit()))
                  or "не отмечен")
    place = f', {d["place"]}' if d["place"] else ""
    note = f'<div><span class="k">Примечание</span>{esc(d["note"])}</div>' if d["note"] else ""

    # Кто подключён, а кто просто ходит через устройство. Один MAC виден на нескольких
    # устройствах (на ядре и аплинках — это норма), поэтому главное место подключения
    # выбирается по всей сети один раз — см. primary_map().
    def is_connected(c) -> bool:
        """Абонент подключён именно здесь (а не виден через магистраль).

        Раньше главное место выбиралось по всей сети (primary_map) и всё остальное объявлялось
        «транзитом». Теперь так: если MAC виден на порту, помеченном магистралью, или на порту,
        через который видно много MAC, — это забытая пометка аплинка, и абонента тут не показываем.
        """
        if (c["usage"] or "") == "uplink":
            return False
        return (c["macs_on_port"] or 0) <= MANY_MACS

    subs_on_ports = [c for c in cons if is_connected(c) and (c["who_name"] or c["onu_mac"])]
    # Порты, через которые видно много MAC, но они не помечены магистралью: почти наверняка
    # это магистраль, у которой потерялась пометка. Показываем их списком с кнопкой.
    suspect_ports = [{"if_index": p["if_index"], "if_name": p["if_name"], "if_descr": p["if_descr"],
                      "if_alias": p["if_alias"], "macs_on_port": p["macs"] or 0}
                     for p in ports
                     if (p["usage"] or "") != "uplink" and (p["macs"] or 0) > MANY_MACS]
    suspect_ports.sort(key=lambda x: -x["macs_on_port"])
    # абоненты по портам: чтобы в строке порта сразу было видно, кто там сидит и куда идти
    on_port = {}
    for c in subs_on_ports:
        on_port.setdefault(c["if_index"], []).append(c)
    # ONU на PON-порту — по имени порта (pon0/0/1), а не по служебному индексу терминала:
    # индекс ONU не совпадает с if_index PON, и столбец «кто подключён» оставался пустым.
    onus_on_port = {}
    if has_pon:
        for o in conn.execute(
                "SELECT onu_index, onu_mac, serial, status, pon_port, onu_no FROM onus WHERE device_id=?",
                (device_id,)):
            key = (o["pon_port"] or "").strip().lower()
            if key:
                onus_on_port.setdefault(key, []).append(o)

    # Шапка карточки: имя устройства и IP — заголовком, дальше короткие плашки с фактами.
    # Так читается с одного взгляда: отвечает ли, что за модель, сколько портов и терминалов,
    # где стоит. Всё, что нужно знать изредка (что именно читает профиль, итог ручного опроса),
    # уезжает в подсказку к плашке.
    onu_total = onu_alive = 0
    if has_pon:
        _st = [o["status"] for o in conn.execute("SELECT status FROM onus WHERE device_id=?",
                                                 (device_id,))]
        onu_total, onu_alive = len(_st), sum(
            1 for st in _st if core.onu_status_ok(st, olt_code or profile_code))
    # Ручной опрос идёт прямо в запросе кнопки, поэтому «идёт опрос, страница перезагрузится»
    # писать нечего: к моменту отрисовки карточки данные уже новые. Когда опрашивали — плашка
    # «Опрос» ниже (время последнего удачного опроса).
    poll_line = ""
    chips = []
    # Состояние — одним словом, как его понимает поддержка: «отвечает», «не отвечает по SNMP»,
    # «нет доступа: не подходит community». Дословный текст ошибки остаётся в подсказке.
    st = (d["status"] or "").strip() or ("ok" if d["snmp_ok"] else core.status_code(d["last_error"]))
    # Сеть — первичное: это ответ слоя живости (alive.py), который проверяет объект каждые 2 минуты.
    # Состояние опроса SNMP показываем следом и только когда объект в сети: иначе «не отвечает»
    # читалось бы как поломка SNMP, хотя устройство просто не в сети.
    net_at = d["net_at"] if "net_at" in d.keys() else None
    if d["net_alive"] == 0:
        chips.append(f'<span class="chip bad" title="{esc(d["last_error"] or "нет ответа")}; '
                     f'проверка живости {esc(net_at or "—")}">'
                     f'<span class="k">Состояние</span>не в сети ({esc(net_at or "—")})</span>')
    else:
        _net_src = d["net_src"] if "net_src" in d.keys() else None
        chips.append(f'<span class="chip ok" title="ответ слоя живости (alive.py): '
                     f'{esc(_net_src or "ping")}; проверка {esc(net_at or "—")}">'
                     f'<span class="k">Состояние</span>в сети</span>')
    # Опрос данных по SNMP — отдельной плашкой рядом: «в сети» и «молчит SNMP» — разные факты,
    # и сливать их в одну надпись нельзя (владелец: «в сети, а рядом snmp красным»).
    if d["net_alive"]:
        _st_cls = "ok" if st == "ok" else ("warn" if st in ("auth", "unknown") else "bad")
        chips.append(f'<span class="chip {_st_cls}" title="опрос данных по SNMP: '
                     f'{esc(core.status_text(st, d["last_error"]))}'
                     f'{"; " + esc(d["last_error"]) if d["last_error"] else ""}">'
                     f'<span class="k">SNMP</span>{esc(status_short(st, d["last_error"]))}</span>')
    else:
        chips.append('<span class="chip" title="SNMP не проверяется, пока объекта нет в сети">'
                     '<span class="k">SNMP</span>не проверялся</span>')
    # Порядок плашек (владелец): Состояние → Работает → Адрес, дальше второстепенное.
    if d["uptime"]:
        chips.append(f'<span class="chip">Работает: {esc(fmt_uptime(d["uptime"]))}</span>')
    if address and address != "—":
        # Расхождение со справочником («в справочнике: …») — вопрос администратора, а не поддержки:
        # держим в подсказке, чтобы не печатать рядом два похожих адреса.
        addr_src = ("адрес подобран по привязке к справочнику биллинга" if not own_addr
                    else (f"в справочнике биллинга: {cat_addr}" if addr_note else ""))
        _addr_attr = (f' title="{esc(addr_src)}"' if addr_src else "")
        chips.append(f'<span class="chip"{_addr_attr}>'
                     f'<span class="k">Адрес установки</span>{esc(address)}{esc(place)}</span>')
    _polled = d["last_ok"] or d["last_try"]
    chips.append(f'<span class="chip" title="Последний опрос: успешный — {esc(d["last_ok"] or "не было")}, '
                 f'последняя попытка — {esc(d["last_try"] or "не было")}">Опрос: '
                 f'{esc(fmt_dt(_polled) if _polled else "не было")}'
                 f'<span class="info">i</span></span>')
    # «Терминалов ONU» плашкой не дублируем: то же число стоит заголовком списка ONU ниже.
    if uplink_txt != "не отмечен":
        chips.append(f'<span class="chip"><span class="k">Магистраль</span>{esc(uplink_txt)}</span>')
    # Шейпер: плашка только когда он включён (выключенный — это норма для 19 голов из 20,
    # и лишняя плашка читалась бы как «что-то не так»). Время — из журнала шейпера.
    if d["shaper"]:
        last = _shaper_last(conn, device_id)
        when = last[:16] if len(last) >= 16 else ""
        chips.append(f'<span class="chip" title="{esc(last or "в журнале шейпера записей по этой голове нет")}">'
                     f'<span class="k">Скорость абонентов</span>ограничена по тарифу'
                     + (f' · {esc(when)}' if when else '') + '</span>')
    # Модель — один параметр для всего интерфейса. Она разобрана из sysObjectID/sysDescr
    # при опросе, поэтому здесь не нужно ничего угадывать. Производитель и сырой sysDescr —
    # в подсказке: они отвечают на вопрос «откуда взялась такая модель».
    # Модель стоит в заголовке карточки и повторять её плашкой не нужно. Здесь — откуда она
    # взялась: производитель и сырой sysDescr, по которому разобрана модель.
    model_txt = (d["model"] or "").strip()
    if not model_txt:
        chips.append('<span class="chip warn">Модель не определена: устройство не сообщает '
                     'sysDescr/sysObjectID</span>')
    extra = []
    sysname_txt = core.device_name_clean(d["sysname"], model_txt) or ""
    if sysname_txt:
        extra.append(f'<span class="chip sec" title="имя, заданное в самом устройстве">'
                     f'{esc(sysname_txt)}</span>')
    if d["note"]:
        extra.append(f'<span class="chip sec">{esc(d["note"])}</span>')
    extra_html = (f'<div class="chips sec" style="margin-top:6px">{"".join(extra)}</div>'
                  if extra else "")

    title_txt = core.device_label(d["model"], d["sysname"], None, fallback=d["name"] or d["ip"])
    out = [f'<div class="phead"><h2>{esc(title_txt)}'
           f' <span class="sub mono">{esc(d["ip"])}</span></h2>'
           f'<div class="row"><a class="btn2 editdevice" href="device/edit?id={device_id}">Редактировать</a>'
           f'<form method="post" action="device/poll"><input type="hidden" name="id" value="{device_id}">'
           f'<button>Опросить сейчас</button></form></div></div>',
           f'<div class="card"><div class="chips pri">{"".join(chips)}</div>',
           extra_html, poll_line,
           '</div>']
    if d["last_error"]:
        out.append(f'<div class="card bad"><b>{esc(core.status_text(st, d["last_error"]))}</b>'
                   f'<details class="small"><summary>технический текст</summary>'
                   f'<div class="mono">{esc(d["last_error"])}</div></details></div>')

    # --- Порты: один список на всю страницу, без отдельной таблицы устройств.
    # Владелец: «список портов должен быть единым, не нужно отдельно "Порты"» и в нём должно
    # быть видно всё сразу: состояние порта, тип, скорость, ошибки, уровни SFP-модуля, а за
    # портом — «Объект» и «Имя». Поэтому у коммутатора строки таблицы портов дополнены
    # устройствами за портом (как «ONU на этом OLT» у PON-устройства), а второй таблицы нет.
    _port_dev = {}
    if not has_pon:
        _port_cl = clients_by_mac(conn)
        for _m in conn.execute(
                """SELECT mac, if_index, vlan, last_seen FROM mac_seen
                    WHERE device_id=? AND COALESCE(behind_trunk, 0)=0 AND if_index!=?
                    ORDER BY mac""", (device_id, core.TERMINAL_PORT)):
            _port_dev.setdefault(_m["if_index"], []).append(
                (_m, _port_cl.get((_m["mac"] or "").upper())))
        # История по портам: кого видели раньше, а сейчас не видно. Владелец (13.10.2026):
        # «открыв коммутатор и ища клиента 8060, должен увидеть его на 45 порту» — порт погашен,
        # текущих адресов нет, назвать абонента может только история. По 8 строк на порт.
        _hist_on_port: dict = {}
        # На магистралях истории нет по правилу сбора; если строка осталась от прежней пометки —
        # в таблице портов её тоже не показываем.
        _up_idx = {q["if_index"] for q in ports if (q["usage"] or "") == "uplink"}
        for _h in mac_history_rows(conn, device_id, limit=1200):
            _ifx = _h["if_index"]
            if _ifx == core.TERMINAL_PORT or _ifx in _up_idx:
                continue
            if any((_m["mac"] or "").upper() == (_h["mac"] or "").upper()
                   for _m, _c in _port_dev.get(_ifx, [])):
                continue
            _hist_on_port.setdefault(_ifx, []).append(_h)
        for _ifx in _hist_on_port:
            _hist_on_port[_ifx] = _hist_on_port[_ifx][:8]
    else:
        _hist_on_port = {}
        _port_cl = {}
    shown_ports = ports
    if flt and not has_pon:
        flt_l = flt.lower()

        def _fld(row, key):
            # sqlite3.Row не имеет .get, а справочник отдаёт dict.
            try:
                return row[key] or ""
            except (IndexError, KeyError, TypeError):
                return ""

        def _port_ok(p) -> bool:
            hay = " ".join(str(x or "") for x in (p["if_name"], p["if_descr"], p["if_index"],
                                                   p["if_alias"] if "if_alias" in p.keys() else ""))
            for c in on_port.get(p["if_index"], []):
                hay += " " + " ".join(str(_fld(c, k)) for k in ("who_name", "mac", "who_ls"))
            for m, cl in _port_dev.get(p["if_index"], []):
                hay += " " + ((m["mac"] if m else "") or "")
                if cl:
                    hay += " " + " ".join(str(_fld(cl, k)) for k in ("who_name", "who_ls"))
            # История тоже участвует в поиске по странице: абонента ищут на коммутаторе, когда
            # его порт погашен, и без истории он «не находится» (владелец, 13.10.2026).
            for h in _hist_on_port.get(p["if_index"], []):
                hay += " " + (h["mac"] or "")
                hcl = _port_cl.get((h["mac"] or "").upper())
                if hcl:
                    hay += " " + " ".join(str(_fld(hcl, k)) for k in ("who_name", "who_ls"))
            return flt_l in hay.lower()

        shown_ports = [p for p in ports if _port_ok(p)]
    if has_pon:
        # PON и медь одним списком; порты без линка не скрываем.
        def _port_rank(p):
            name = (p["if_name"] or p["if_descr"] or "").lower()
            pon = 0 if "pon" in name else 1
            dead = 0 if p["oper_status"] == 1 else 1
            return (pon, dead, p["if_index"] or 0)
        shown_ports = sorted(shown_ports, key=_port_rank)
    _port_table = False
    if ports:
        out.append(f'<h2>Порты ({len(shown_ports)}{"" if len(shown_ports) == len(ports) else f" из {len(ports)}"})</h2>')
    if not has_pon:
        _port_reset = (f' <a class="btn2" href="device?id={device_id}">сбросить</a>' if flt else "")
        out.append(f'<form method="get" action="device" class="row" style="margin:0 0 10px">'
                   f'<input type="hidden" name="id" value="{device_id}">'
                   f'<input name="port" value="{esc(flt)}" placeholder="порт, MAC или имя абонента">'
                   f'<button class="btn2">Найти</button>{_port_reset}'
                   f'</form>')
    if flt and not has_pon and not shown_ports:
        out.append('<div class="card small">Портов по этому фильтру нет — '
                   f'<a href="device?id={device_id}">показать все</a>.</div>')
    elif not has_pon:
        # «медь» и «абонент» стояли в каждой строке. Оптику и магистраль пишем под именем порта.
        out.append("<table><tr><th>Порт</th><th>Состояние</th>"
                   "<th title='ошибки приёма / передачи'>Ошибки</th>"
                   "<th>Скорость</th>"
                   "<th title='VLAN, в которых видели адреса порта; 0 — трафик без метки'>VLAN</th>"
                   "<th title='MAC-адрес устройства за портом'>MAC</th>"
                   "<th title='номер договора и имя клиента, под именем — тип объекта'>Имя</th>"
                   "<th title='когда этот адрес видели за портом в последний раз'>Видели</th></tr>")
        _port_table = True
    elif has_pon and shown_ports:
        # «оптика» и «1000 Мбит/с» на каждом PON-порту одинаковые и ничего не говорят.
        # Скорость пишем только у медного порта, который реально в линке.
        out.append("<table><tr><th>Порт</th><th>Состояние</th>"
                   "<th title='ошибки приёма / передачи'>Ошибки</th>"
                   "<th>Кто подключён</th></tr>")
        _port_table = True
    for num, p in enumerate(shown_ports, 1):
        state = ('<span class="ok">линк есть</span>' if p["oper_status"] == 1
                 else ('<span class="bad">линка нет</span>' if p["oper_status"] == 2 else "—"))
        if p["admin_status"] == 2:
            state = '<span class="small">отключен</span>'
        errs = ""
        if p["in_errors"] or p["out_errors"]:
            bad = "bad" if (p["in_errors"] or 0) + (p["out_errors"] or 0) > 0 else ""
            errs = f'<span class="{bad}">{p["in_errors"] or 0} / {p["out_errors"] or 0}</span>'
        else:
            errs = "—"
        # кто подключён: абоненты и ONU этого порта, каждый — ссылкой в диагностику
        who = []
        for c in on_port.get(p["if_index"], [])[:5]:
            name = c["who_name"] or c["mac"]
            if c["params_id"]:
                name = f'<a href="client?params_id={c["params_id"]}">{esc(name)}</a>'
            elif c["who_name"]:
                name = f'<a href="client?mac={c["mac"]}">{esc(name)}</a>'
            else:
                name = esc(name)
            ls = f' <span class="small">ЛС {esc(c["who_ls"])}</span>' if c["who_ls"] else ""
            who.append(f'<div>{name}{ls}</div>')
        rest = len(on_port.get(p["if_index"], [])) - 5
        if rest > 0:
            who.append(f'<div class="small"><a href="port?device={device_id}&amp;if={p["if_index"]}">'
                       f'и ещё {rest}</a></div>')
        _pon_key = (p["if_name"] or "").strip().lower()
        _onus = onus_on_port.get(_pon_key) or []
        if _onus:
            _alive = sum(1 for o in _onus if core.onu_status_ok(o["status"], olt_code or profile_code))
            _down = len(_onus) - _alive
            _sum = f"в работе {_alive} из {len(_onus)}"
            if _down:
                _sum += f" · {_down} нет связи"
            who.append(f'<div>{_sum}</div>')
        descr = esc(p["if_descr"] or "")
        # Число MAC на порту — ссылка на список этих адресов: раньше это было просто число,
        # и поддержка искала адреса по одному. На аплинке список пуст по правилу, поэтому там
        # ссылки нет — только число и подпись.
        is_uplink = (p["usage"] or "") == "uplink"
        if p["macs"] and not is_uplink:
            macs_cell = (f'<a href="port?device={device_id}&amp;if={p["if_index"]}" '
                         f'title="показать эти MAC-адреса">{p["macs"]}</a>')
        else:
            macs_cell = f"{p['macs']}" if p["macs"] else ""
        if macs_cell and is_uplink:
            # «адреса аплинка не храним» держим в подсказке: строкой под числом это читалось
            # как ещё один комментарий в каждой строке таблицы (владелец просил убрать).
            macs_cell = (f'<span title="адреса аплинка не храним — только их число">'
                         f'{macs_cell}</span>')        # Служебный индекс (на MikroTik/D-Link он не равен номеру порта) раньше печатался
        # отдельной строкой под именем и удваивал высоту каждой строки таблицы. Теперь он
        # в подсказке при наведении — там же, где подпись порта.
        port_tip = f"индекс {p['if_index']}"
        if p["if_descr"] and p["if_descr"] != p["if_name"]:
            port_tip += f" · подпись: {p['if_descr']}"
        # Уровни — под именем порта, и только у оптики: у медного порта этой строки нет,
        # поэтому строки таблицы не растут. Тип порта пишем прямо: «медь» или «оптика»
        # (для порта OLT — «PON»), назначение («магистраль», «служебный») — строкой ниже.
        _lv = optic_levels_html({"tx_dbm": p["tx_dbm"], "rx_dbm": p["rx_dbm"]})
        if _lv:
            # В подсказке — уровни обычным текстом, в ячейке — как HTML: `esc()` вокруг
            # готовой разметки показывал оператору теги («<span class="lvl ok"…»).
            port_tip += " · оптика: " + re.sub(r"<[^>]+>", "", _lv)
            port_cell = (f"{esc(p['if_name'] or p['if_descr'] or p['if_index'])}"
                         f"<div class='small mono'>{_lv}</div>")
        else:
            port_cell = esc(p['if_name'] or p['if_descr'] or p['if_index'])
        # Имя порта — ссылка на сам порт: по ней видно, что порт можно открыть (окно поверх страницы).
        port_cell = (f"<a class='portlink' href='port?device={device_id}&amp;if={p['if_index']}'"
                     f" title='открыть порт: адреса, состояние, вланы, что за устройство'>"
                     f"{port_cell}</a>")
        _usage_t = usage_title(p["usage"])
        if not has_pon:
            _extra = []
            if (p["media"] or "") not in ("", "медь"):
                _extra.append(esc(p["media"]))
            if _usage_t not in ("абонент", "не определён", "—", "", "PON"):
                _extra.append(esc(_usage_t))
            if _extra:
                port_cell += "<div class='small'>" + " · ".join(_extra) + "</div>"
        if has_pon:
            _pname = (p["if_name"] or p["if_descr"] or "").lower()
            _spd = ""
            if p["oper_status"] == 1 and "pon" not in _pname and p["speed_mbps"]:
                _spd = f"<div class='small'>{esc(str(p['speed_mbps']))} Мбит/с</div>"
            _use = ""
            # «PON» под каждым pon0/0/N повторяет имя порта. Оставляем только
            # назначение, которое само по имени не читается (магистраль, служебный).
            if _usage_t not in ("абонент", "не определён", "—", "", "PON"):
                _use = f"<div class='small'>{esc(_usage_t)}</div>"
            out.append(
                f"<tr>"
                f"<td class='mono' title='{esc(port_tip)}'>{port_cell}{_use}</td>"
                f"<td>{state}{_spd}</td>"
                f"<td class='mono nowrap'>{errs}</td>"
                f"<td>{''.join(who) or '<span class=small>—</span>'}</td></tr>")
        else:
            # У коммутатора за портом — устройства: каждому своя строка таблицы, а данные
            # самого порта занимают первую строку блока (`rowspan`). Так объект, имя, MAC и
            # «Видели» не могут разъехаться: они лежат в одной строке, а не в одной ячейке
            # через <br> (владелец поймал съезд, когда длинное имя перенеслось на две строки).
            _devs = _port_dev.get(p["if_index"], [])
            # Раньше видели: строки из истории наблюдений, помеченные «по истории» — чтобы их
            # не приняли за адреса, которые там есть сейчас.
            _hist = _hist_on_port.get(p["if_index"], [])
            # VLAN порта — из адресов, которые на нём видели (текущих и по истории);
            # «0» показываем как «без метки».
            _vl = sorted(({_vlan_text(_m["vlan"]) for _m, _c in _devs}
                          | {_vlan_text(_h["vlan"]) for _h in _hist}) - {""})
            _vlan_cell = esc(", ".join(_vl)) if _vl else ""
            _span = max(1, len(_devs) + len(_hist))
            _spd = (esc(str(p["speed_mbps"]) + " Мбит/с")
                    if p["speed_mbps"] and p["oper_status"] == 1 else "")
            _errs = (f"<span class='bad'>{p['in_errors'] or 0} / {p['out_errors'] or 0}</span>"
                     if (p["in_errors"] or p["out_errors"]) else "<span class='small'>—</span>")
            _lead = (f"<td class='mono' rowspan='{_span}' title='{esc(port_tip)}'>{port_cell}</td>"
                     f"<td rowspan='{_span}'>{state}</td>"
                     f"<td class='mono nowrap' rowspan='{_span}'>{_errs}</td>"
                     f"<td class='nowrap' rowspan='{_span}'>{_spd}</td>"
                     f"<td class='mono' rowspan='{_span}'>{_vlan_cell}</td>")
            if not _devs and not _hist:
                out.append(f"<tr>{_lead}<td colspan='3' class='small'>адресов нет</td></tr>")
            else:
                for _i, (_m, _c) in enumerate(_devs):
                    out.append(
                        f"<tr>{_lead if _i == 0 else ''}"
                        f"<td class='mono'>{esc(_m['mac'])}</td>"
                        f"<td class='who'>{_who_cell(_c, _m['mac'])}"
                        f"<div class='small'>{esc(_owner_kind(_c))}</div></td>"
                        f"<td class='small nowrap'>{seen_cell(_m['last_seen'])}</td></tr>")
                # Строки истории идут после текущих и всегда с пометкой: иначе они читаются как
                # адреса, которые на порту есть сейчас.
                for _j, _h in enumerate(_hist):
                    _hc = _port_cl.get((_h["mac"] or "").upper())
                    out.append(
                        f"<tr>{_lead if (not _devs and _j == 0) else ''}"
                        f"<td class='mono'>{esc(_h['mac'])}</td>"
                        f"<td class='who'>{_who_cell(_hc, _h['mac'])}"
                        f"<div class='small'>{esc(_owner_kind(_hc))}</div></td>"
                        f"<td class='small nowrap'>{not_seen_html(_h['last_seen'])}</td></tr>")
    if _port_table:
        out.append("</table>")
    # Адреса на портах, которых нет в таблице портов (у части моделей порт не читается):
    # терять их нельзя, иначе устройство пропадёт со страницы совсем.
    if not has_pon:
        _known_idx = {q["if_index"] for q in ports}
        _extra = sorted((i for i in _port_dev if i not in _known_idx), key=lambda x: str(x))
        if _extra:
            out.append('<div class="small">Порты, которых нет в таблице портов устройства, '
                       'но адреса на них видны:</div>')
            out.append("<table><tr><th>Порт</th><th>Объект</th><th>Имя</th></tr>")
            for _ifx in _extra:
                _devs = _port_dev[_ifx]
                out.append(
                    f"<tr><td class='mono' title='индекс {_ifx}'>"
                    f"<a class='portlink' href='port?device={device_id}&amp;if={_ifx}'>{_ifx}</a></td>"
                    f"<td class='small'>" + "<br>".join(esc(_owner_kind(_c)) for _m, _c in _devs) + "</td>"
                    f"<td>" + "<br>".join(_who_cell(_c, _m["mac"]) for _m, _c in _devs) + "</td></tr>")
            out.append("</table>")
    # --- ONU на OLT: отдельный раздел, потому что это и есть «кто за какой ONU»
    if has_pon:
        onus, total = onu_rows(conn, device_id, flt)
        alive = sum(1 for o in onus if core.onu_status_ok(o["status"], olt_code or profile_code))
        _onu_title = "ONU по фильтру" if flt else "ONU на этом OLT"
        out.append(f'<h2>{_onu_title} — {total} <span class="small">(в работе {alive})</span></h2>')
        out.append(f'<form method="get" action="device" class="row" style="margin:8px 0">'
                   f'<input type="hidden" name="id" value="{device_id}">'
                   f'<input name="onu" value="{esc(flt)}" placeholder="серийник, MAC, ЛС или ФИО" style="width:260px">'
                   f'<button class="btn2">Найти ONU</button>'
                   f'</form>')
        # Отбор по тому, что важно после жалобы: не в работе, слабая оптика, без владельца.
        out.append('<div class="onufilter"><span class="small">Показать:</span>'
                   '<button type="button" class="btn2 on" data-of="all">все</button>'
                   '<button type="button" class="btn2" data-of="down">не в работе</button>'
                   '<button type="button" class="btn2" data-of="weak" '
                   'title="оптический уровень приёма ниже −25 дБм">оптика хуже −25</button>'
                   '<button type="button" class="btn2" data-of="free" '
                   'title="за терминалом нет ни абонента, ни устройства справочника">'
                   'без владельца</button>'
                   '<button type="button" class="btn2" data-of="ups" '
                   'title="за терминалом стоит коммутатор или OLT: профиль скорости не ставится, '
                   'адреса с него не снимаем">магистрали</button>'
                   '<span class="small" id="onucount"></span></div>')
        if not onus:
            out.append('<div class="card small">Такой ONU не нашлось.</div>')
        else:
            no_place = sum(1 for o in onus if not o["pon_port"])
            if no_place:
                out.append(f'<div class="small">У {no_place} ONU не удалось восстановить номер терминала: '
                           f'эта модель отдаёт только служебный индекс, а таблица портов ONU у неё '
                           f'не читается. Порт и номер берём с OLT, когда она их отдаёт.</div>')
            # Владелец: строка должна читаться целиком, без прокрутки вбок —
            # порт, ONU, S/N, состояние, RX, абонент, адрес, онлайн клиента.
            # «Причину отключения» убрали: она дублировала состояние (у ZTE причина — это и есть
            # состояние, у остальных расшифровка уже в «Состоянии»), а TX не нужен — уровень
            # передачи у терминала всегда в норме и вопросов у поддержки не вызывает.
            # Серийник и адрес подняли из подсказок в свои столбцы: и серийник, и адрес — то,
            # что диктует абонент, и они нужны сразу, а не под наведением мыши.
            # Подробности терминала (индекс ONU, расстояние, наработка, порт/медь) остались
            # в подсказке к номеру. Столбцы «Объект» и «Имя»: первый — что за терминалом
            # (абонент, камеры, устройства сети), второй — номер договора с именем.
            out.append("<table id='onutable'><tr><th>Порт</th><th>ONU</th>"
                       "<th title='серийник терминала, а если OLT его не отдала — MAC терминала'>S/N</th>"
                       "<th title='состояние ONU по данным OLT; под выключенным — время последнего отключения'>Терминал</th>"
                       "<th title='когда последний раз видели MAC клиента за терминалом; «на связи» — адрес есть в текущем снимке'>Онлайн</th>"
                       "<th title='оптический уровень приёма с OLT, дБм'>RX</th>"
                       "<th title='номер договора и имя клиента, у устройства — название'>"
                       "Имя</th><th>Адрес</th></tr>")
            for o in onus:
                _up = core.onu_status_ok(o["status"], olt_code or profile_code)
                # «Онлайн» относится к MAC абонента, а не к терминалу: у работающего
                # терминала время опроса ничего не говорило.
                _client_when = o.get("client_last_seen") or ""
                if o.get("client_online"):
                    link_cell = ("<td class='small'><span class='seen ok nowrap'>"
                                 "на связи</span></td>")
                elif _client_when:
                    link_cell = f"<td class='small'>{seen_cell(_client_when, note='MAC клиента')}</td>"
                else:
                    link_cell = "<td class='small'>—</td>"
                # Состояние терминала: коды у каждого вендора свои, расшифровка — в core.
                if o["status"] is None:
                    st = "—"
                else:
                    _label = core.onu_status_text(o["status"], olt_code or profile_code)
                    _cls = "ok" if core.onu_status_ok(o["status"], olt_code or profile_code) else "bad"
                    st = f'<span class="{_cls}">{esc(_label)}</span>'
                if not _up:
                    # Время последнего отключения терминала — под состоянием, а не в
                    # отдельном столбце; если OLT его не отдала, не подставляем время опроса.
                    _why = (o["last_down"] or "").strip()
                    _down_when = fmt_dt(o["last_down_at"]) if o["last_down_at"] else ""
                    if _why:
                        st = f'<span title="{esc(_why)}">{st}</span>'
                    if _down_when:
                        st += f"<div class='small'>{esc(_down_when)}</div>"
                # «Объект» и «Имя» — построчно друг напротив друга: у каждого устройства своя
                # строка с типом и своя с названием. Сводную строку «абонент, камера ×4»
                # владелец не принял: непонятно, что к чему относится, — тип должен стоять
                # напротив своего устройства. Сокращать список тоже нельзя: по каждому
                # устройству поддержка потом ищет владельца.
                # Строку владельца собирает тот же `_who_cell`, что и остальные списки —
                # чтобы формат «имя + договор в конце» не разъезжался по страницам.
                pairs = [_who_cell(s, s["mac"] or "") for s in o["subs"]]
                pairs += [_who_cell(a, a["mac"] or "") for a in o["assets"]]
                name_cell = ("<br>".join(pairs) if pairs else '<span class="small">—</span>')
                # Порт OLT: у части моделей имя вида «EPON System, GE-1» — в столбце короткая
                # часть, полное имя и индекс — в подсказке.
                port_txt = str(o["pon_port"] or "")
                port_short = port_txt.rsplit(",", 1)[-1].strip() or port_txt
                port_tip = port_txt or "порт не определён"
                port_tip += f" · служебный индекс ONU {o['onu_index']}"
                # RX — одно число. Не у всех семейств уровни есть: у FD1108S их нет вовсе,
                # поэтому прочерк поясняем подсказкой, а не молчим.
                _lv_tip = ("" if o["pcode"] != "cdata_fd1108s"
                           else " title=\"это семейство OLT уровни терминала не отдаёт\"")
                rx = (dbm_html(o["rx_power"]) if o["rx_power"]
                      else f'<span{_lv_tip}>—</span>')
                # Терминал: номер и серийник (главное, что нужно для поиска в базе OLT).
                onu_no = o["onu_no"] if o["onu_no"] else "—"
                onu_tip = f"служебный индекс ONU {o['onu_index']}"
                if o["serial"]:
                    onu_tip += f" · серийник {o['serial']}"
                if o["distance_m"]:
                    onu_tip += f" · расстояние до OLT {o['distance_m']} м"
                if o["uptime_s"]:
                    onu_tip += f" · работает {fmt_uptime(o['uptime_s'])}"
                if o["copper_status"] is not None:
                    onu_tip += (" · порт терминала: линк есть"
                                + (f", {o['copper_speed']}" if o["copper_speed"] else "")
                                ) if o["copper_status"] == 1 else " · порт терминала: линка нет"
                # Номер терминала — ссылка: открывает его адреса в модальном окне (как порт).
                onu_no_cell = (f"<a class='portlink' href='port?device={device_id}&amp;onu={o['onu_index']}'"
                               f" title='открыть терминал: адреса за ним, состояние, оптика, VLAN'>"
                               f"{onu_no}</a>")
                if o["uplink"]:
                    # Магистраль: за терминалом коммутатор/OLT. Подпись под номером, а не
                    # отдельным столбцом — строка и так укладывается в полосу 1233 px.
                    onu_no_cell += ('<div class="small" title="за терминалом коммутатор или OLT: '
                                    'профиль скорости не ставится, адреса не снимаем">магистраль</div>')
                _sn = o["serial"] or o["onu_mac"] or "—"
                _sn_tip = "серийник" if o["serial"] else "MAC терминала"
                out.append(f"<tr data-up='{1 if _up else 0}'"
                           f" data-upl='{1 if o['uplink'] else 0}'"
                           f" data-rx='{esc(o['rx_power'] if o['rx_power'] is not None else '')}'"
                           f" data-sub='{1 if (o['subs'] or o['assets']) else 0}'>"
                           f"<td class='mono' title='{esc(port_tip)}'>{esc(port_short) or '—'}</td>"
                           f"<td class='mono' title='{esc(onu_tip)}'>{onu_no_cell}</td>"
                           f"<td class='mono' title='{esc(_sn_tip)}'>{esc(_sn)}</td>"
                           f"<td>{st}</td>"
                           + link_cell +
                           f"<td class='mono'>{rx}</td>"
                           f"<td class='nml'>{name_cell}</td>"
                           f"<td class='small free'>{esc(addr_clean_text(o['who_address']) or '—')}</td>"
                           "</tr>")
            out.append("</table>")

    if suspect_ports:
        # MAC виден через порт, который не помечен магистралью, но держит много адресов — значит,
        # пометка потерялась. Предлагаем поставить её одной кнопкой: пока этого не сделать,
        # список «кто подключён» на этом устройстве будет врать.
        rows_html = []
        for c in suspect_ports[:20]:
            port = c["if_name"] or c["if_descr"] or f"#{c['if_index']}"
            rows_html.append(
                f'<div>порт <span class="mono">{esc(port)}</span> · MAC на порту '
                f'<b>{c["macs_on_port"] or 0}</b> '
                f'<form method="post" action="port/save" style="display:inline">'
                f'<input type="hidden" name="device_id" value="{device_id}">'
                f'<input type="hidden" name="if_index" value="{c["if_index"]}">'
                f'<input type="hidden" name="if_alias" value="{esc(c["if_alias"] or "")}">'
                f'<input type="hidden" name="usage" value="uplink">'
                f'<button class="btn2">пометить аплинком</button></form></div>')
        out.append(f'<h2>Похоже, не помечен аплинк — {len(suspect_ports)} порт(ов)</h2>')
        out.append('<div class="card bad">Через эти порты видно много MAC-адресов, но они не помечены '
                   'магистралью, поэтому абоненты с них не показываются. Если это действительно '
                   'магистраль — пометь кнопкой.' + "".join(rows_html) + '</div>')
    return "\n".join(out)

def is_onu_iface(if_name: str | None) -> bool:
    """Интерфейс отдельной ONU на OLT: «pon0/0/1:2», «gpon-onu_1/1/1:1».

    Такие строки есть и в таблице портов, и в таблице ONU. Признак — «pon» в имени и номер
    терминала после двоеточия: у D-Link/HPE «1:9» — обычный физический порт, его терять нельзя.
    """
    name = (if_name or "").lower()
    return ":" in name and "pon" in name


# Статус «видно ли устройство сейчас» — общий с справочником: equip_core.device_state
_mac_last_seen = core.mac_last_seen
device_state = core.device_state


def device_kind(pcode: str | None, model: str | None, name: str | None, ports: int = 0,
                pkind: str | None = None) -> str:
    """Тип устройства для фильтра и группировки: OLT / Коммутатор / Роутер / Другое.

    Главный признак — вид профиля: у OLT профиль PON (внутри него таблицы ONU). Пока тип
    угадывался по коду 'olt', после перехода на единый профиль (cdata_fd1xxx) все OLT
    в списке стали «Коммутаторами».
    """
    if (pkind or "") == "pon":
        return "OLT (PON)"
    code = (pcode or "").lower()
    text = f"{model or ''} {name or ''}".lower()
    if "olt" in code or any(k in text for k in ("cdata", "c-data", "fd1", "fd2", "zte", "c320",
                                                "epon", "gpon", "huawei olt")):
        return "OLT (PON)"
    # Явные модели-коммутаторы проверяем ДО слов «mikrotik»/«cisco»: один и тот же вендор делает
    # и роутеры, и коммутаторы, поэтому решает модель. MikroTik CSS106/CSS326/CSS610 (серия
    # коммутаторов), RB260GS, CRS, SwOS — коммутаторы; C3550/Catalyst — тоже коммутаторы.
    if any(k in text for k in ("css106", "css326", "css610", "rb260", "rb250", "crs",
                               "swos", "catalyst", "ws-c")):
        return "Коммутатор"
    # Роутеры — по своим словам. «cisco»/«juniper» здесь стоять НЕ должны: это производители,
    # а не вид устройства, из-за них все Catalyst 3550 показывались «Роутерами».
    if any(k in text for k in ("router", "routeros", "mikrotik", "hex", "rb4", "rb9",
                               "ccr", "маршрутизатор", "isr4", "isr1", "asr1", "asr9",
                               "juniper srx", "juniper mx")):
        return "Роутер"
    if any(k in text for k in ("switch", "des-", "d-link", "dlink", "snr", "edge", "procurve",
                               "officeconnect", "bdcom", "tp-link", "tp_link", "comnet", "netgear",
                               "css106", "css326", "swos", "crss",
                               # Cisco: Catalyst и его серии — коммутаторы (в имени модели может
                               # не быть слова «switch»: «Cisco C3550», «WS-C2960-24TT-L»).
                               "catalyst", "ws-c", "c29", "c35", "c37", "c45", "c2960", "c3560",
                               "sg-", "sf-", "c1000", "c9200", "c9300")):
        return "Коммутатор"
    return "Коммутатор" if ports > 8 else "Другое"


def devices_html(conn, q: str = "", status: str = "", group: str = "none", kind: str = "",
                 nasp: str = "", street: str = "", house: str = "",
                 sort: str = "", dr: str = "") -> str:
    rows = conn.execute(f"""SELECT d.*, {ADDR_SUBQUERY},
                                  -- Сеть: ответ слоя живости (alive.py); если по устройству записи
                                  -- ещё нет — как раньше, по последнему опросу SNMP.
                                  COALESCE(lv.alive, d.snmp_ok) net_alive, lv.checked_at net_at,
                                  (SELECT code FROM profiles p WHERE p.id=d.profile_id) pcode,
                                  (SELECT kind FROM profiles p WHERE p.id=d.profile_id) pkind,
                                  -- Интерфейсы отдельных терминалов («pon0/0/5:17») — не порты:
                                  -- иначе в списке у OLT было «217 портов» вместо 20.
                                  (SELECT COUNT(*) FROM ports p WHERE p.device_id=d.id
                                    AND NOT (LOWER(COALESCE(p.if_name, p.if_descr, '')) LIKE '%pon%'
                                             AND COALESCE(p.if_name, p.if_descr, '') LIKE '%:%')) ports,
                                  (SELECT COUNT(*) FROM onus o WHERE o.device_id=d.id) onus,
                                  (SELECT COUNT(*) FROM mac_seen m WHERE m.device_id=d.id) macs,
                                  (SELECT a.nasp FROM device_address da JOIN addr_address a ON a.id=da.address_id
                                    WHERE da.device_id=d.id AND da.confidence IN ('high','medium')
                                    ORDER BY {CAT_ADDR_ORDER} LIMIT 1) cat_nasp,
                                  (SELECT a.street FROM device_address da JOIN addr_address a ON a.id=da.address_id
                                    WHERE da.device_id=d.id AND da.confidence IN ('high','medium')
                                    ORDER BY {CAT_ADDR_ORDER} LIMIT 1) cat_street,
                                  (SELECT a.house FROM device_address da JOIN addr_address a ON a.id=da.address_id
                                    WHERE da.device_id=d.id AND da.confidence IN ('high','medium')
                                    ORDER BY {CAT_ADDR_ORDER} LIMIT 1) cat_house
                           FROM devices d
                           LEFT JOIN liveness lv ON lv.kind='device' AND lv.object_id=d.id
                           ORDER BY d.ip""").fetchall()
    items = []
    kinds_all: dict[str, int] = {}
    for d in rows:
        d = dict(d)
        # place — «БЦ Арсенал», чердак, узел. Без него в списке остаётся один номер дома («69»).
        d["addr"] = addr_short(d["addr_name"]) or addr_line(
            d["nasp"], d["street"], d["house"], d.get("place"))
        d["kind"] = device_kind(d["pcode"], d["model"], d["name"], d["ports"], d.get("pkind"))
        kinds_all[d["kind"]] = kinds_all.get(d["kind"], 0) + 1
        if q:
            hay = " ".join(str(d.get(k) or "") for k in ("name", "ip", "addr", "model", "nasp", "note")).lower()
            if q.lower() not in hay:
                continue
        if status == "ok" and not d["net_alive"]:
            continue
        if status == "bad" and d["net_alive"]:
            continue
        if status == "pon" and not d["onus"]:
            continue
        if kind and d["kind"] != kind:
            continue
        # адрес учитываем и присвоенный, и из справочника: часть устройств привязана
        # к справочнику автоматически, но поля в карточке ещё не пересохранены
        if nasp and nasp not in (d["nasp"], d["cat_nasp"]):
            continue
        if street and street not in (d["street"], d["cat_street"]):
            continue
        if house and house not in (d["house"], d["cat_house"]):
            continue
        items.append(d)

    kinds = {}
    for d in items:
        kinds[d["kind"]] = kinds.get(d["kind"], 0) + 1
    alive = sum(1 for d in items if d["net_alive"])
    alive_all = sum(1 for d in rows if d["net_alive"])
    off_all = len(rows) - alive_all

    def opt(value, current, title):
        return f'<option value="{esc(value)}"{" selected" if value == current else ""}>{esc(title)}</option>'

    # Сколько устройств в каждом населённом пункте: в списке фильтра такие н.п. выделяем
    # жирным и показываем число — сразу видно, где вообще есть оборудование.
    dev_nasp: dict[str, int] = {}
    for d in rows:
        key = (d["cat_nasp"] or d["nasp"] or "").strip()
        if key:
            dev_nasp[key] = dev_nasp.get(key, 0) + 1

    def nasp_opt(name: str) -> str:
        cnt = dev_nasp.get(name, 0)
        # Жирным и с числом — только н.п., где стоит железо. Остальные из справочника
        # биллинга оставляем обычным шрифтом, иначе 90 посёлков неотличимы от рабочих.
        label = f"{name} · {cnt}" if cnt else name
        weight = "700" if cnt else "400"
        return (f'<option value="{esc(name)}"{" selected" if name == nasp else ""}'
                f' style="font-weight:{weight}">{esc(label)}</option>')

    nasp_names = list(addr_nasps(conn))
    have = set(nasp_names)
    for extra in sorted(dev_nasp):
        if extra not in have:
            nasp_names.append(extra)
    with_dev = sorted((n for n in nasp_names if dev_nasp.get(n)),
                      key=lambda n: (-dev_nasp[n], n.lower()))
    without = sorted((n for n in nasp_names if not dev_nasp.get(n)), key=str.lower)
    nasp_html = opt("", nasp, "все населённые пункты")
    if with_dev:
        nasp_html += ('<optgroup label="Есть оборудование">'
                      + "".join(nasp_opt(n) for n in with_dev) + '</optgroup>')
    if without:
        nasp_html += ('<optgroup label="Без устройств">'
                      + "".join(nasp_opt(n) for n in without) + '</optgroup>')

    def short_time(v) -> str:
        v = str(v or "")
        return f"{v[8:10]}.{v[5:7]} {v[11:16]}" if len(v) >= 16 else v

    # Ссылки-фильтры собираем из текущих условий: переход по счётчику или по заголовку
    # столбца не должен терять уже выбранные н.п., тип и поиск.
    def dev_href(**changes) -> str:
        params = {"q": q, "status": status, "group": group, "kind": kind,
                  "nasp": nasp, "street": street, "house": house,
                  "sort": sort, "dir": dr}
        params.update(changes)
        clean = {k: v for k, v in params.items() if v not in ("", None)}
        return "devices" + ("?" + urllib.parse.urlencode(clean) if clean else "")

    # Счётчики — готовые фильтры: 217 устройств, 9 отказов, состав по типам.
    # Подсвечиваем тот, что уже применён, чтобы было видно, откуда оператор смотрит список.
    # «Отвечают по SNMP» не показываем: это почти все устройства и слова про опрос
    # оператору ничего не дают. Полезное — сколько молчит и из чего состоит парк.
    strip = [("Устройства", len(rows), "", dev_href(status="", kind="")),
             ("Не в сети", off_all, "alarm" if off_all else "", dev_href(status="bad"))]
    strip += [(k, v, "", dev_href(kind=k)) for k, v in sorted(kinds_all.items())]
    # Ничего не нашлось — возможно, это устройство из справочника (камера, регистратор):
    # в списке оборудования его и не должно быть, поэтому даём ссылку, где оно есть.
    hint = ""
    if not items and q:
        found = registry_hint(conn, q)
        if found:
            links = []
            for a in found:
                param = urllib.parse.quote(a["ip"] or a["mac"] or a["name"] or "")
                kind = a["kind"] or "устройство"
                extra = f', {a["ip"]}' if a["ip"] else ""
                links.append(f'<a href="assets?q={param}">{esc(a["name"] or a["ip"] or a["mac"])}</a>'
                             f' ({esc(kind)}{esc(extra)})')
            hint = ('<div class="card small">В оборудовании сети ничего не нашлось. '
                    'В справочнике устройств: ' + ", ".join(links) + '</div>')
    def strip_item(lab, val, cls, href) -> str:
        on = ""
        # «Устройства» — это весь список, рамка на нём ничего не выбирает.
        # Подсветка только у счётчика, которым список уже сужен.
        active = (href.endswith("status=bad") and status == "bad") or \
                 (href.endswith("status=ok") and status == "ok") or \
                 (("kind=" in href) and kind and href.endswith("kind=" + urllib.parse.quote(kind)))
        if active:
            on = " on"
        tip = "показать эти устройства"
        if lab == "Не в сети":
            tip = "не отвечает на проверку живости (слой alive.py)"
        return (f'<a class="item {cls}{on}" href="{href}" title="{esc(tip)}">'
                f'<span class="lab">{esc(lab)}</span><span class="val">{val}</span></a>')

    # Сброс — только когда отбор уже что-то сузил. Пустая ссылка рядом с «Найти»
    # на полном списке только путает.
    _filt_on = bool(q or kind or status or nasp or street or house or group != "none")
    _reset = '<a class="link" href="devices">Сбросить</a>' if _filt_on else ""
    # Смена н.п. сбрасывает улицу и дом — иначе в запросе остаётся улица прошлого посёлка.
    _nasp_ch = (' onchange="var f=this.form;if(f.street)f.street.value=\'\';'
                'if(f.house)f.house.value=\'\';f.submit();"')
    _addr2 = ""
    if nasp:
        _addr2 = ('<div class="faddr">'
                  f'<label>Улица<br><select name="street" id="f_street" '
                  f'onchange="this.form.submit()">{opt("", street, "все улицы")}'
                  + "".join(opt(s, street, s) for s in addr_streets(conn, nasp))
                  + '</select></label>'
                  f'<label>Дом<br><select name="house" id="f_house" '
                  f'onchange="this.form.submit()">{opt("", house, "все дома")}'
                  + "".join(opt(h, house, h) for h in addr_houses(conn, nasp, street or None))
                  + '</select></label></div>')
    out = ['<div class="phead"><div><h2>Сетевое оборудование</h2>'
           '<div class="small">Коммутаторы, OLT и роутеры</div></div>'
           '<div class="row"><a class="btn2 editdevice" href="device/new" '
           'title="коммутатор, OLT, роутер">+ оборудование</a></div></div>',
           '<div class="infostrip">' + "".join(
               strip_item(lab, val, c, href) for lab, val, c, href in strip) + '</div>',
           '<form method="get" action="devices" class="filters devices">',
           f'<label class="q">Поиск<br><input name="q" value="{esc(q)}" '
           f'placeholder="имя, IP, модель"></label>',
           f'<label class="fnasp">Населённый пункт<br>'
           f'<select name="nasp" id="f_nasp"{_nasp_ch}>{nasp_html}</select></label>',
           f'<label>Тип<br><select name="kind" onchange="this.form.submit()">{opt("", kind, "все")}'
           f'{opt("OLT (PON)", kind, "только OLT (PON)")}{opt("Коммутатор", kind, "только коммутаторы")}'
           f'{opt("Роутер", kind, "только роутеры")}{opt("Другое", kind, "прочее")}</select></label>',
           f'<label>Состояние<br><select name="status" onchange="this.form.submit()">{opt("", status, "любое")}'
           f'{opt("ok", status, "в сети")}{opt("bad", status, "не в сети")}'
           f'</select></label>',
           f'<label>Группировка<br><select name="group" onchange="this.form.submit()">{opt("none", group, "списком")}'
           f'{opt("nasp", group, "по населённому пункту")}{opt("kind", group, "по типу устройства")}'
           f'{opt("status", group, "по состоянию")}</select></label>',
           '<div class="fbtns"><button>Найти</button>' + _reset + '</div>',
           _addr2,
           '</form>',
           # Типы уже посчитаны метками в полосе выше — второй раз их не печатаем, а строку
           # «Показано N из M» показываем только когда фильтр что-то отсёк: «Показано 217
           # из 217» — это шум в четыре числа на одном экране.
           (f'<div class="small">Показано {len(items)} из {len(rows)}</div>'
            if len(items) != len(rows) else ''),
           hint]

    def group_of(d) -> str:
        if group == "kind":
            return d["kind"]
        if group == "status":
            return "в сети" if d["net_alive"] else "не в сети"
        if group == "none":
            return ""
        # по умолчанию — населённый пункт: сначала привязка к справочнику биллинга, потом присвоенный вручную.
        # Если н.п. не определён, не выдумываем группу из улицы (получались «БАЛТИЙСКАЯ 13/2» и т.п.)
        # — такие устройства собираем в одну группу, их и надо доописать.
        nasp = (d["cat_nasp"] or d["nasp"] or "").strip()
        return nasp or "населённый пункт не определён"

    groups = {}
    for d in items:
        groups.setdefault(group_of(d), []).append(d)
    # Порядок групп: сначала то, что требует вмешательства. Отказы раньше отвечающих —
    # иначе до «не отвечают» надо прокрутить весь список (208 строк), а открывают страницу
    # обычно именно за ними. «Населённый пункт не определён» тоже в конце: это хвост для доописания.
    if group == "status":
        order = [k for k in ("не в сети", "в сети") if k in groups]
        order += [k for k in groups if k not in ("не в сети", "в сети")]
    else:
        order = sorted(groups, key=lambda k: (k == "населённый пункт не определён", k))
    for name in order:
        rows_g = groups[name]
        bad = sum(1 for d in rows_g if not d["net_alive"])
        # Один список — это и есть страница. Заголовок «все устройства» повторяет полосу
        # сверху, а «на связи — 210» не говорит ничего нового: молчащие и так в начале таблицы.
        if group == "none" and not name:
            head = ""
        else:
            head = f'{esc(name)} — {len(rows_g)}' if name else f'Все устройства — {len(rows_g)}'
            if bad and name != "не в сети":
                head += f' <span class="bad small">без ответа {bad}</span>'
        if head:
            out.append(f"<h2>{head}</h2>")
        # Столбцы сортируются кликом по заголовку: «где больше всего MAC», «кто давно не
        # опрашивался» — обычные вопросы, а раньше их приходилось искать глазами по 217 строкам.
        def th(label, key, cls="", title="") -> str:
            extra = f' class="{cls} th-sort"' if cls else ' class="th-sort"'
            mark = ""
            if sort == key or (not sort and key == "ip"):
                mark = " ↑" if (dr or "asc") == "asc" else " ↓"
            nxt = "desc" if (sort == key and (dr or "asc") == "asc") else "asc"
            t = f' title="{esc(title)}"' if title else ""
            return (f'<th{extra}><a href="{dev_href(sort=key, dir=nxt)}"{t}>{esc(label)}{mark}</a></th>')

        # Столбца «Тип» здесь нет намеренно: тип устройства и так виден в полосе сводки
        # и в отборе, а в строке он дублировал модель («D-Link DES-1228/ME» + «Коммутатор»)
        # и растягивал таблицу так, что состояние уезжало за правый край.
        # Столбец ONU пустой у коммутаторов (их большинство). Число терминалов пишем
        # под моделью, и только у OLT, где оно не ноль.
        cols = [th("Модель", "name"),
                th("IP", "ip"), th("Адрес установки", "addr"),
                th("Портов", "ports", "num", "число портов в опросе"),
                th("MAC", "macs", "num", "адресов в таблице коммутации устройства"),
                th("Состояние", "state"), th("Опрос", "poll", "", "когда устройство опрашивали")]

        def _model_of(x):
            # В списке — модель. Собственное имя (gostilici_sadik) здесь только
            # удлиняло строку: адрес и IP и так стоят в соседних столбцах.
            return core.device_label(x["model"], None, None, fallback=x["name"] or x["ip"])

        def order_of(x):
            if sort == "name":
                return _model_of(x).lower()
            if sort == "kind":
                return x["kind"]
            if sort == "addr":
                return (x["addr"] or "яя").lower()
            if sort == "ports":
                return x["ports"] or 0
            if sort == "onus":
                return x["onus"] or 0
            if sort == "macs":
                return x["macs"] or 0
            if sort == "state":
                return (not x["net_alive"], x["last_error"] or "")
            if sort == "poll":
                return x["last_try"] or ""
            return reg.ip_sort_key(x["ip"])

        rows_sorted = sorted(rows_g, key=order_of)
        if sort and (dr or "asc") == "desc":
            rows_sorted = list(reversed(rows_sorted))
        elif not sort:
            # без выбранной сортировки внутри группы сначала отказы — их и ищут
            rows_sorted = sorted(rows_g, key=lambda x: (bool(x["net_alive"]), reg.ip_sort_key(x["ip"])))

        out.append("<table><tr>" + "".join(cols) + "</tr>")
        # Молчащие — первыми, одной полосой. Остальной список — справочник, без второго заголовка.
        silent_n = 0
        if group == "none" and not sort and not status:
            silent_n = sum(1 for d in rows_sorted if not d["net_alive"])
            if silent_n >= len(rows_sorted):
                silent_n = 0
        for i, d in enumerate(rows_sorted):
            if silent_n and i == 0:
                out.append(f'<tr class="rowlab"><td colspan="{len(cols)}">'
                           f'Не в сети — {silent_n}</td></tr>')
            if silent_n and i == silent_n:
                out.append(f'<tr class="rowlab"><td colspan="{len(cols)}">'
                           f'В сети — {len(rows_sorted) - silent_n}</td></tr>')
            st_short = status_short(d["status"] if "status" in d.keys() else None, d["last_error"])
            # Строка списка: сначала «в сети ли» (слой живости, с временем проверки), а состояние
            # опроса SNMP — отдельной красной пометкой рядом. Устройство может быть в сети, а SNMP
            # молчать (пароль, ACL, выключен SNMP) — это не «не в сети».
            net_at = d["net_at"] if "net_at" in d.keys() else None
            if not d["net_alive"]:
                state = (f'<span class="bad" title="{esc(net_at or "")}">'
                         f'не в сети · {esc(fmt_dt(net_at) or "—")}</span>')
            elif d["snmp_ok"]:
                state = (f'<span class="ok" title="{esc(d["last_error"] or "опрос SNMP прошёл")}">'
                         f'в сети</span>')
            else:
                state = (f'<span class="ok">в сети</span> '
                         f'<span class="bad" title="{esc(d["last_error"] or "")}">'
                         f'SNMP: {esc(st_short)}</span>')
            _onu = (f"<div class='small'>{d['onus']} терминалов</div>" if d["onus"] else "")
            _nm = (d.get("sysname") or "").strip()
            _nm_line = (f"<div class='small'>{esc(_nm)}</div>"
                        if _nm and _nm.lower() not in _model_of(d).lower() else "")
            out.append(f"<tr><td class='model'>"
                       f"<a href='device?id={d['id']}'>{esc(_model_of(d))}</a>{_nm_line}{_onu}</td>"
                       f"<td class='mono'>{esc(d['ip'])}</td>"
                       f"<td class='small addr'>{esc(d['addr'] or '—')}</td>"
                       f"<td class='num'>{d['ports'] or ''}</td>"
                       f"<td class='num'>{d['macs'] or ''}</td><td>{state}</td>"
                       f"<td class='small mono nowrap'>{short_time(d['last_try'])}</td></tr>")
        out.append("</table>")
    if not items:
        out.append('<div class="card">Ничего не найдено — сбросьте фильтры.</div>')
    return "\n".join(out)


def login_html(message: str = "") -> bytes:
    err = f'<div class="card bad">{esc(message)}</div>' if message else ""
    body = f"""{err}
<div class="card" style="max-width:430px">
  <h2>Вход</h2>
  <p class="small" style="margin:0 0 12px">Справочник оборудования {esc(site_brand())}</p>
  <form method="post" action="login">
    <label>Логин<br><input type="text" name="username" autocomplete="username" autofocus></label>
    <label style="margin-top:10px">Пароль<br><input type="password" name="password" autocomplete="current-password"></label>
    <div class="row" style="margin-top:14px"><button>Войти</button></div>
  </form>
</div>"""
    return page("Вход", body, user="")


def mark_port_uplink(conn, device_id: int, if_index: int) -> None:
    """Помечает порт магистралью и снимает с него абонентские MAC."""
    n = conn.execute("SELECT COUNT(*) c FROM mac_seen WHERE device_id=? AND if_index=?",
                     (device_id, if_index)).fetchone()["c"]
    conn.execute("UPDATE ports SET usage='uplink', fdb_macs=?, updated_at=? WHERE device_id=? AND if_index=?",
                 (n, now(), device_id, if_index))
    conn.execute("""DELETE FROM mac_seen WHERE device_id=? AND if_index=?
                    AND REPLACE(REPLACE(UPPER(mac),':',''),'-','') NOT IN
                        (SELECT REPLACE(REPLACE(REPLACE(UPPER(base_mac),'0X',''),':',''),'-','')
                           FROM devices WHERE base_mac IS NOT NULL)""", (device_id, if_index))


class Handler(BaseHTTPRequestHandler):
    server_version = "equip/0.1"

    def log_message(self, fmt, *args):  # тише в логах
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    def _send(self, body: bytes, code: int = 200, ctype: str = "text/html; charset=utf-8"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        # Клиент мог закрыть страницу, пока страница считалась: это не ошибка сервиса,
        # и в журнале ей делать нечего — иначе в логах копится мусор, который мешает искать сбои.
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _send_frag(self, html: str):
        """Кусок страницы для модального окна: без шапки и меню."""
        raw = html.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(raw)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, obj, code: int = 200):
        self._send(json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8"),
                   code, "application/json; charset=utf-8")

    def static_file(self, name: str):
        """Отдать CSS из памяти: файлы читаются при старте, диск не трогаем, обход путей невозможен."""
        body = STATIC_CACHE.get(name)
        if not body:
            self.send_error(404, "no such static file")
            return
        data = body.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/css; charset=utf-8")
        # Адрес содержит версию по содержимому, поэтому держать копию можно долго.
        self.send_header("Cache-Control", "public, max-age=86400")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def session_user(self):
        for part in (self.headers.get("Cookie") or "").split(";"):
            key, _, val = part.strip().partition("=")
            if key == COOKIE and val:
                return parse_token(val)
        return None

    def _redirect(self, to: str, cookie: str | None = None):
        """Переход после формы. Адрес делаем абсолютным от корня с учётом /equip/.

        Нельзя отдавать относительный «device?id=5»: адрес формы — /device/poll, и
        браузер разрешает его от каталога /device/, получая /device/device?id=5 (404).
        Из-за этого кнопки опроса и сохранения выглядели «не работающими».
        """
        if not to.startswith(("http://", "https://", "/", "./", "../")):
            to = f"{mount_of(self.path, self.headers.get('X-Forwarded-Prefix'))}/{to}"
        self.send_response(302)
        self.send_header("Location", to)
        if cookie is not None:
            self.send_header("Set-Cookie", cookie)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        path = strip_prefix(path)
        length = int(self.headers.get("Content-Length") or 0)
        data = urllib.parse.parse_qs(self.rfile.read(length).decode("utf-8", "ignore"))
        # Вид страницы — до любых веток, включая отказ во входе: иначе отказ рисуется прежним
        # видом (или видом, оставшимся в этом потоке от прошлого запроса).
        _tls.pico = True
        _tls.hdr_search = False
        if path == "/login":
            _tls.bare = True
            username = (data.get("username") or [""])[0].strip()
            password = (data.get("password") or [""])[0]
            conn = connect()
            try:
                ensure_users(conn)
                row = conn.execute("SELECT pw_hash FROM users WHERE username=?", (username,)).fetchone()
            finally:
                conn.close()
            if row and check_pw(password, row["pw_hash"]):
                token = make_token(username)
                self._redirect("./", f"{COOKIE}={token}; Path=/; Max-Age={SESSION_TTL}; HttpOnly; SameSite=Lax")
            else:
                _tls.user = ""
                self._send(login_html("Неверный логин или пароль"), 401)
            return
        user = self.session_user()
        if user is None:
            self._redirect("login")
            return
        _tls.user = user
        _tls.nav, _tls.crumbs = _nav_of(path)
        conn = connect()
        try:
            ensure_users(conn)

            def field(key, default=""):
                v = data.get(key)
                return (v[0] if isinstance(v, list) else v) if v is not None else default

            if path == "/device/save":
                ok, err, did = save_device(conn, data)
                if not ok:
                    self._send(page("Изменение оборудования", device_form_html(conn, int(field("id", "0") or 0), err)), 400)
                    return
                self._redirect(f"device?id={did}")
                return

            if path == "/asset/save":
                ok, err, aid = reg.save_asset(conn, data)
                if not ok:
                    self._send(page("Изменение устройства справочника" if field("id", "0") != "0"
                                    else "Новое устройство справочника",
                                    reg.asset_form_html(conn, int(field("id", "0") or 0), err)), 400)
                    return
                self._redirect("assets?ok=" + urllib.parse.quote(
                    f'Сохранено: {field("ip")} {field("kind")}'.strip()))
                return

            if path == "/asset/delete":
                msg = reg.delete_asset(conn, int(field("id", "0") or 0))
                # Фильтры возвращаем в адресе: значение может быть русским («камера»), а в
                # заголовке Location не-ASCII быть не должно.
                back = urllib.parse.quote(field("back", ""), safe="?=&") or "assets"
                self._redirect(f'{back}{"&" if "?" in back else "?"}ok=' + urllib.parse.quote(msg))
                return

            if path in ("/client/refresh", "/client/poll"):
                mac = field("mac").strip()
                pid = field("params_id", "0") or "0"
                cid = field("customer_id", "0") or "0"
                aid = field("account_id", "0") or "0"
                dev_ids: list[int] = []
                if mac:
                    # Сначала точка подключения абонента (порт доступа), затем OLT с его ONU,
                    # и только потом всё остальное, где MAC просто виден транзитом.
                    prio: dict[int, int] = {}
                    for r in mac_locations(conn, mac):
                        if r["usage"] in ("abonent", "pon"):
                            score = 0
                        elif r["usage"] == "uplink":
                            score = 3
                        else:
                            score = 1 if (r["onu_mac"] or r["onu_serial"]) else 2
                        prio[r["device_id"]] = min(prio.get(r["device_id"], 9), score)
                    dev_ids = [d for d, _ in sorted(prio.items(), key=lambda kv: (kv[1], kv[0]))][:3]
                poll_ok = True
                for did in dev_ids:
                    # Дожидаемся сборщиков прямо здесь: страница уйдёт оператору уже с новыми
                    # данными (у коммутатора это секунды, у OLT — до двух минут).
                    ok_one, _tail = poll_now(did)
                    poll_ok = poll_ok and ok_one
                back = "client?" + urllib.parse.urlencode(
                    {k: v for k, v in (("params_id", pid), ("customer_id", cid), ("account_id", aid),
                                       ("mac", mac)) if v and v != "0"},
                    quote_via=urllib.parse.quote)
                back += ("&" if "?" in back else "?") + f"refreshed={len(dev_ids)}"
                if dev_ids:
                    back += f"&poll={'ok' if poll_ok else 'err'}"
                self._redirect(back)
                return

            if path == "/device/poll":
                did = int(field("id", "0") or 0)
                # Опрос здесь и сейчас: страница отдаётся уже с новыми данными (см. poll_now).
                ok_one, _tail = poll_now(did)
                self._redirect(f"device?id={did}&poll={'ok' if ok_one else 'err'}")
                return

            if path == "/bras/save":
                ok, err, bid = save_bras(conn, data)
                if not ok:
                    self._send(page("BRAS", bras_html(conn, err, bid)), 400)
                    return
                self._redirect("bras")
                return

            if path == "/bras/check":
                bid = int(field("id", "0") or 0)
                ok, detail = bras_check(conn, bid)
                back = "bras" if ok else "bras?" + urllib.parse.urlencode({"error": f"Связь не подтвердилась: {detail}"}, quote_via=urllib.parse.quote)
                self._redirect(back)
                return

            if path == "/monitor/uplinks":
                _n = 0
                for raw in (data.get("pick") or []):
                    try:
                        did, ifx = (int(x) for x in str(raw).split(":", 1))
                    except ValueError:
                        continue
                    mark_port_uplink(conn, did, ifx)
                    _n += 1
                conn.commit()
                self._redirect("monitor")
                return

            if path == "/port/save":
                did = int(field("device_id", "0") or 0)
                if_index = int(field("if_index", "0") or 0)
                usage = field("usage", "unknown") or "unknown"
                alias = field("if_alias").strip()
                if did and if_index:
                    conn.execute(
                        "UPDATE ports SET if_alias=?, usage=?, updated_at=? WHERE device_id=? AND if_index=?",
                        (alias or None, usage, now(), did, if_index))
                    # Порт стал аплинком — сразу убираем с него MAC-адреса абонентов (в базе их
                    # не держим, см. collect.py) и запоминаем числом, сколько их было.
                    if usage == "uplink":
                        n = conn.execute("SELECT COUNT(*) c FROM mac_seen WHERE device_id=? AND if_index=?",
                                         (did, if_index)).fetchone()["c"]
                        conn.execute("UPDATE ports SET fdb_macs=? WHERE device_id=? AND if_index=?",
                                     (n, did, if_index))
                        conn.execute("""DELETE FROM mac_seen WHERE device_id=? AND if_index=?
                                        AND REPLACE(REPLACE(UPPER(mac),':',''),'-','') NOT IN
                                            (SELECT REPLACE(REPLACE(REPLACE(UPPER(base_mac),'0X',''),':',''),'-','')
                                               FROM devices WHERE base_mac IS NOT NULL)""",
                                     (did, if_index))
                    conn.commit()
                self._redirect(f"device?id={did}")
                return

            if path == "/bootstrap/save":
                _keys = ("EQUIP_DB", "EQUIP_DATA", "EQUIP_LOG_DIR", "EQUIP_SCHEMA",
                         "EQUIP_SESSION_KEY", "EQUIP_ADDRESSES_MAP", "EQUIP_HOST",
                         "EQUIP_PORT", "EQUIP_PREFIX")
                _values = {k: field("b:" + k) for k in _keys}
                _err = _bootstrap_save(_values)
                if _err:
                    self._redirect("bootstrap?err=" + urllib.parse.quote(_err))
                else:
                    self._redirect("bootstrap?ok=" + urllib.parse.quote(
                        "Пути сохранены; сервис перезапускается"))
                    _restart_soon()
                return

            if path == "/settings/save":
                _values = {}
                for _spec in st.all_settings():
                    if _spec.readonly:
                        continue
                    if _spec.secret:
                        _raw = field("secret:" + _spec.key)
                        if not _raw:
                            continue
                    elif _spec.kind == "bool":
                        _raw = "1" if field("s:" + _spec.key) == "1" else "0"
                    else:
                        if ("s:" + _spec.key) not in data:
                            continue          # поле не пришло — не затираем значение
                        _raw = field("s:" + _spec.key)
                    _values[_spec.key] = _raw
                _ok, _errors, _saved = st.save_many(conn, _values)
                if not _ok:
                    self._redirect("settings?err=" + urllib.parse.quote("; ".join(_errors)))
                else:
                    self._redirect("settings?ok=" + urllib.parse.quote("Настройки сохранены"))
                return

            if path == "/service/save":
                # Срок хранения задаётся только на /settings; здесь — уборка по этому сроку.
                _days = core.mac_keep_days(conn)
                if field("action", "") == "prune":
                    _n = core.prune_mac_history(conn)
                    core.set_setting(conn, "mac_pruned_at", now())
                    core.set_setting(conn, "mac_pruned_rows", _n)
                    conn.commit()
                    _msg = f"Убрано записей старше {_days} дней: {_n}"
                else:
                    _msg = f"Срок хранения: {_days} дней"
                self._redirect("service?ok=" + urllib.parse.quote(_msg))
                return

            self._send(page("Не найдено", '<div class="card bad">Страница не найдена</div>'), 404)
        finally:
            conn.close()

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path, qs = parsed.path, urllib.parse.parse_qs(parsed.query)
        if len(path) > 1 and path.endswith("/"):
            path = path.rstrip("/")
        # сервис отдаётся и в корне (equip.vash-net.ru), и по пути /equip/ — префикс снимаем,
        # иначе под /equip/ не находились ни страницы, ни формы
        path = strip_prefix(path)
        if path.startswith("/static/"):
            self.static_file(path.rsplit("/", 1)[-1])
            return
        user = self.session_user()
        # Вид страницы задаём ДО ветки /login: страница входа тоже рисуется через page(),
        # а без этого она брала вид, оставшийся в этом же потоке от прошлого запроса.
        _tls.mount = mount_of(self.path, self.headers.get('X-Forwarded-Prefix'))
        _tls.pico = (qs.get("old") or [""])[0] != "1"
        # Поиск абонентов в шапке показываем только там, где своего поиска нет: на главной
        # и на выдаче стоит полная форма (ЛС, ФИО, телефон, MAC, IP, адрес), и поле в шапке
        # дублировало её вторым полем с тем же именем.
        _tls.hdr_search = path not in ("/", "/search", "/login")
        if path == "/login":
            _tls.user = ""
            _tls.bare = True
            self._send(login_html())
            return
        if path == "/logout":
            self._redirect("login", f"{COOKIE}=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax")
            return
        _tls.user = user
        # Активный раздел и хлебные крошки — из адреса, а не из заголовка страницы.
        _tls.nav, _tls.crumbs = _nav_of(path)
        # Страницы требуют входа. JSON-API оставлен без входа: его вызывает новый биллинг с сервера.
        if user is None and not (path.startswith("/api/") or path in ("/healthz", "/healthz/")):
            self._redirect("login")
            return
        conn = connect()
        try:
            ensure_users(conn)
            if path in ("/healthz",):
                # Сторож проверяет не «слушается ли порт», а работают ли данные: ответ ok без
                # запроса к базе ничего не значит (окно правки показало, как это выглядит).
                try:
                    row = conn.execute("SELECT COUNT(*) c, MAX(finished_at) f FROM runs").fetchone()
                    self._json({"ok": True, "db": "ok", "runs": row["c"],
                                "last_run": row["f"] or "нет данных"})
                except Exception as err:  # noqa: BLE001
                    self._json({"ok": False, "db": f"{type(err).__name__}: {err}"}, 503)
                return

            if path.startswith("/api/"):
                return self.api(conn, path, qs)

            if path == "/":
                # Никаких счётчиков и подсказок про ссылки из биллинга: страница — просто поиск.
                self._send(page("Поиск", search_html(conn)))
                return

            if path == "/search":
                def s_arg(name, default=""):
                    return (qs.get(name) or [default])[0].strip()

                def i_arg(name, default=1):
                    raw = (qs.get(name) or [""])[0].strip()
                    return int(raw) if raw.isdigit() and int(raw) > 0 else default

                self._send(page("Поиск", search_html(
                    conn, q=s_arg("q"), what=s_arg("what"), nasp=s_arg("nasp"),
                    street=s_arg("street"), house=s_arg("house"),
                    mount=getattr(_tls, "mount", "") or "",
                    page=i_arg("page"), per=i_arg("per", 50),
                    dpage=i_arg("dpage"), mpage=i_arg("mpage"), apage=i_arg("apage"),
                    sort=s_arg("sort"), dr=s_arg("dr"))))
                return

            if path == "/addr/options":
                nasp = (qs.get("nasp") or [""])[0].strip()
                street = (qs.get("street") or [""])[0].strip()
                payload = {"streets": addr_streets(conn, nasp or None),
                           "houses": addr_houses(conn, nasp or None, street or None)}
                self._send(json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                           ctype="application/json; charset=utf-8")
                return

            if path in ("/client", "/online_user.php", "/session.php"):
                pid = qs.get("accound_param_id") or qs.get("params_id")
                aid = qs.get("accoun_id") or qs.get("accound_id") or qs.get("account_id")
                cid = qs.get("customer_id")
                ls = (qs.get("ls") or [""])[0].strip()
                mac = (qs.get("mac") or [None])[0]
                params_id = int(pid[0]) if pid and str(pid[0]).isdigit() else None
                account_id = int(aid[0]) if aid and str(aid[0]).isdigit() else None
                customer_id = int(cid[0]) if cid and str(cid[0]).isdigit() else None
                title = "Сессия" if path == "/session.php" else "Диагностика абонента"
                _titles: list = []
                refreshed = (qs.get("refreshed") or [""])[0]
                poll_res = (qs.get("poll") or [""])[0]
                if refreshed and refreshed != "0":
                    where = "1 устройству" if refreshed == "1" else f"{esc(refreshed)} устройствам"
                    if poll_res == "ok":
                        body = (f'<div class="card ok">Опрос прошёл по {where}, где виден абонент.'
                                f' Данные обновлены.</div>')
                    else:
                        body = (f'<div class="card bad">Опрос по {where}, где виден абонент, '
                                f'завершился с ошибкой — подробности в журнале опросов '
                                f'оборудования.</div>')
                elif refreshed == "0" and mac:
                    body = ('<div class="card warn">Абонент пока ни на одном устройстве не виден — '
                            'обновлять нечего. Проверьте, что он онлайн и MAC совпадает.</div>')
                else:
                    body = ""
                body += client_card_html(conn, params_id=params_id, account_id=account_id,
                                         mac=mac, customer_id=customer_id, ls=ls or None,
                                         show_transit=(qs.get("transit") or [""])[0] == "1",
                                         title_out=_titles)
                if path != "/session.php" and _titles:
                    title = _titles[0]
                if path == "/session.php":
                    body += ('<p class="small">Сессии RADIUS и логи входа — позже; '
                             'ниже — оборудование и диагностика, как в карточке абонента.</p>')
                self._send(page(title, body))
                return

            if path == "/assets":
                def a_arg(name, default=""):
                    return (qs.get(name) or [default])[0]

                def a_int(name, default):
                    value = a_arg(name, "")
                    return int(value) if value.isdigit() else default

                self._send(page("Устройства сети", reg.assets_html(
                    conn,
                    q=a_arg("q"), kind=a_arg("kind"), nasp=a_arg("nasp"),
                    street=a_arg("street"), house=a_arg("house"),
                    page=a_int("page", 1), per=a_int("per", reg.PER_PAGE[0]),
                    ok=a_arg("ok"), mount=getattr(_tls, "mount", "") or "",
                    state=a_arg("state"), sort=a_arg("sort"), dr=a_arg("dr"))))
                return

            if path == "/asset/edit":
                aid = (qs.get("id") or ["0"])[0]
                aid = int(aid) if aid.isdigit() else 0
                frag = (qs.get("frag") or ["0"])[0] == "1"
                body_asset = reg.asset_form_html(conn, aid, frag=frag,
                                                 mount=getattr(_tls, "mount", "") or "")
                if frag:
                    self._send_frag(body_asset)
                    return
                self._send(page("Изменение устройства" if aid else "Новое устройство", body_asset))
                return

            if path == "/devices":
                self._send(page("Сетевое оборудование", devices_html(conn, q=(qs.get("q") or [""])[0].strip(),
                                                           status=(qs.get("status") or [""])[0],
                                                           group=(qs.get("group") or ["none"])[0],
                                                           kind=(qs.get("kind") or [""])[0],
                                                           nasp=(qs.get("nasp") or [""])[0].strip(),
                                                           street=(qs.get("street") or [""])[0].strip(),
                                                           house=(qs.get("house") or [""])[0].strip(),
                                                           sort=(qs.get("sort") or [""])[0].strip(),
                                                           dr=(qs.get("dir") or [""])[0].strip())))
                return

            if path == "/device/new":
                frag = (qs.get("frag") or ["0"])[0] == "1"
                body_dev = device_form_html(conn, 0, frag=frag)
                if frag:
                    self._send_frag(body_dev)
                    return
                self._send(page("Новое оборудование сети", body_dev))
                return

            if path == "/device/edit":
                did = (qs.get("id") or ["0"])[0]
                frag = (qs.get("frag") or ["0"])[0] == "1"
                body_dev = device_form_html(conn, int(did) if did.isdigit() else 0, frag=frag)
                if frag:
                    self._send_frag(body_dev)
                    return
                self._send(page("Изменение оборудования", body_dev))
                return

            if path == "/port":
                dev_id = int((qs.get("device") or ["0"])[0] or 0)
                if_idx = int((qs.get("if") or ["0"])[0] or 0)
                onu_idx = int((qs.get("onu") or ["0"])[0] or 0)
                if not dev_id:
                    self._send(page("Порт оборудования", '<div class="card bad">Не указан порт. '
                                    '<a href="devices">Вернуться к сетевому оборудованию</a>.</div>'))
                    return
                # Терминал открывается так же, как порт, но по индексу ONU: своего порта у него
                # может не быть, а адреса за ним нужно показать.
                # Порт и терминал открываются из карточки оборудования — пусть подсветка
                # стоит на «Оборудовании сети», а не на «Поиске абонентов».
                title_txt = port_page_title(conn, dev_id, if_idx, onu_idx)
                frag = (qs.get("frag") or ["0"])[0] == "1"
                body_html = (onu_macs_html(conn, dev_id, onu_idx, compact=frag) if onu_idx
                             else port_macs_html(conn, dev_id, if_idx, compact=frag))
                if frag:
                    self._send_frag(body_html)
                    return
                self._send(page(title_txt, body_html))
                return

            if path == "/device":
                did = (qs.get("id") or ["0"])[0]
                show_transit = (qs.get("transit") or ["0"])[0] == "1"
                flt = ((qs.get("onu") or qs.get("port") or [""])[0]).strip()
                dev_id = int(did) if did.isdigit() else 0
                # Опрос по кнопке шёл в самом запросе, данные уже новые: сообщаем только итог.
                poll_res = (qs.get("poll") or [""])[0]
                note = ""
                if poll_res == "ok":
                    note = '<div class="card ok">Опрос прошёл, данные обновлены.</div>'
                elif poll_res == "err":
                    note = ('<div class="card bad">Опрос завершился с ошибкой — подробности '
                            'в журнале опросов оборудования.</div>')
                self._send(page(device_page_title(conn, dev_id),
                                note + device_html(conn, dev_id, show_transit, flt)))
                return

            if path == "/service":
                _note = ((qs.get("ok") or [""])[0] or "").strip()
                self._send(page("Обслуживание", service_html(conn, _note)))
                return

            if path == "/modules":
                self._send(page("Модули", modules_html(conn)))
                return

            if path.startswith("/module/"):
                _code = path[len("/module/"):].strip("/")
                _body = module_html(conn, _code)
                if _body is None:
                    self._send(page("Не найдено", '<div class="card bad">Модуль не найден</div>'), 404)
                else:
                    _m = modreg.get(_code)
                    self._send(page(_m.title if _m else "Модуль", _body))
                return

            if path == "/bootstrap":
                _note = ((qs.get("ok") or [""])[0] or "").strip()
                _err = ((qs.get("err") or [""])[0] or "").strip()
                if _err and not _note:
                    _note = _err
                self._send(page("Пути установки", bootstrap_html(_note, bool(_err))))
                return

            if path == "/settings":
                _note = ((qs.get("ok") or [""])[0] or "").strip()
                _err = ((qs.get("err") or [""])[0] or "").strip()
                if _err and not _note:
                    _note = "Ошибка: " + _err
                self._send(page("Настройки", settings_html(conn, _note)))
                return

            if path == "/monitor":
                # Период списка незнакомых адресов и показ случайных адресов — из адреса
                # страницы: поддержка ищет по свежести, а нам нужен вид по умолчанию.
                _unk = ((qs.get("unk") or ["1"])[0] or "1").lower()
                _unk_days = 0 if _unk in ("all", "0", "всё", "все") else (int(_unk) if _unk.isdigit() else 1)
                _unk_rand = ((qs.get("unk_rand") or [""])[0] or "") in ("1", "on", "true")
                self._send(page("Мониторинг", monitor_html(conn, _unk_days, _unk_rand), refresh=60))
                return

            if path == "/journal":
                # Журнал читают сверху вниз от свежего к старому: отбор по периоду и типу,
                # а не сортировка столбцов.
                _jd = ((qs.get("days") or ["1"])[0] or "1").strip()
                _jk = ((qs.get("kind") or [""])[0] or "").strip()
                try:
                    _jp = int((qs.get("page") or ["1"])[0] or 1)
                except ValueError:
                    _jp = 1
                self._send(page("Журнал", journal_html(conn, _jd, _jk, _jp)))
                return

            if path == "/help":
                self._send(page("Справка", help_html()))
                return

            if path == "/profiles":
                self._send(page("Профили SNMP", profiles_html(conn)))
                return

            if path == "/profile":
                code = (qs.get("code") or [""])[0]
                self._send(page(f"Профиль {code}", profile_html(conn, code)))
                return

            if path == "/bras/api":
                # Живые данные для страницы диагностики: ответ отдаётся сразу в JSON,
                # в базу не пишется. Данные BRAS живут только в этом ответе.
                q = (lambda k, d="": (qs.get(k) or [d])[0])
                try:
                    cnt = int(q("count", "4") or 4)
                except ValueError:
                    cnt = 4
                try:
                    did = int(q("device_id", "0") or 0)
                    ifx = int(q("if_index", "0") or 0)
                except ValueError:
                    did = ifx = 0
                try:
                    secs = int(q("seconds", "2") or 2)
                except ValueError:
                    secs = 2
                data = bras_api(conn, q("action"), mac=q("mac"), ip=q("ip"), count=cnt,
                                device_id=did, if_index=ifx, seconds=secs, arp=q("arp"))
                body = json.dumps(data, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                try:
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError):
                    pass
                return

            if path == "/bras/diag":
                # Диагностика абонента живёт одной страницей — карточкой /client. Ссылки на
                # /bras/diag, которые уже есть в биллинге, переносим на неё с теми же
                # параметрами (адрес не удаляем). Без абонентских параметров страница остаётся
                # для диагностики по оборудованию: туда ведёт кнопка из раздела BRAS.
                if any(qs.get(k) for k in ("params_id", "accound_param_id", "account_id", "accoun_id",
                                           "accound_id", "customer_id", "ls")):
                    self._redirect("client" + (f"?{parsed.query}" if parsed.query else ""))
                    return
                # Страница диагностики: сама ничего не опрашивает, данные подтягивает по кнопкам,
                # чтобы поддержка видела, что происходит, и не ждала молча.
                q = (lambda k, d="": (qs.get(k) or [d])[0])
                # Заголовок отличаем от карточки абонента (/client): два адреса с одинаковым
                # названием оператор не различает ни во вкладках, ни в истории.
                self._send(page("Диагностика по оборудованию",
                                bras_diag_html(conn, mac=q("mac"), ip=q("ip"),
                                               params_id=q("params_id"), ls=q("ls"))))
                return

            if path == "/bras":
                edit = (qs.get("edit") or ["0"])[0]
                err = (qs.get("error") or [""])[0]
                self._send(page("BRAS", bras_html(conn, err, int(edit) if edit.isdigit() else 0)))
                return

            self._send(page("Не найдено", '<div class="card bad">Страница не найдена</div>'), 404)
        finally:
            conn.close()

    def api(self, conn, path: str, qs):
        if path == "/api/v1/lookup":
            mac = (qs.get("mac") or [None])[0]
            ip = (qs.get("ip") or [None])[0]
            ls = (qs.get("ls") or [None])[0]
            pid = (qs.get("params_id") or [None])[0]
            account = (qs.get("account_id") or [None])[0]
            params_id = int(pid) if pid and pid.isdigit() else None
            account_id = int(account) if account and account.isdigit() else None
            client = None
            if params_id:
                client = conn.execute("SELECT * FROM clients WHERE params_id=?", (params_id,)).fetchone()
            if client is None and account_id:
                client = conn.execute("SELECT * FROM clients WHERE account_id=? LIMIT 1", (account_id,)).fetchone()
            if client is None and ls:
                client = _client_by_ls(conn, ls)
            if client is None and mac:
                client = conn.execute("SELECT * FROM clients WHERE UPPER(mac)=UPPER(?) LIMIT 1", (mac,)).fetchone()
            if client is None and ip:
                client = conn.execute("SELECT * FROM clients WHERE ip=? LIMIT 1", (ip,)).fetchone()
            use_mac = (client["mac"] if client and client["mac"] else mac) or ""
            use_ip = (client["ip"] if client and client["ip"] else ip) or ""
            locs = mac_locations(conn, use_mac) if use_mac else []
            alive = None
            if use_ip:
                alive, _ = ping(use_ip, count=2)
            return self._json({
                "ok": True,
                "client": dict(client) if client else None,
                "mac": use_mac,
                "ip": use_ip,
                "alive": alive,
                "locations": [dict(r) for r in locs],
            })
        if path == "/api/v1/monitor":
            return self._json({
                "devices": conn.execute("SELECT COUNT(*) c FROM devices").fetchone()["c"],
                "devices_ok": conn.execute("SELECT COUNT(*) c FROM devices WHERE snmp_ok=1").fetchone()["c"],
                "macs": conn.execute("SELECT COUNT(*) c FROM mac_seen").fetchone()["c"],
                "clients": conn.execute("SELECT COUNT(*) c FROM clients").fetchone()["c"],
                "offline": [dict(r) for r in conn.execute(
                    "SELECT name, ip, last_ok, last_error FROM devices WHERE snmp_ok=0 AND last_try IS NOT NULL LIMIT 50")],
                "last_runs": [dict(r) for r in conn.execute("SELECT * FROM runs ORDER BY id DESC LIMIT 5")],
            })
        m = re.match(r"^/api/v1/device/(\d+)$", path)
        if m:
            did = int(m.group(1))
            d = conn.execute("SELECT * FROM devices WHERE id=?", (did,)).fetchone()
            if not d:
                return self._json({"ok": False, "error": "not found"}, 404)
            ports = conn.execute("SELECT * FROM ports WHERE device_id=? ORDER BY if_index", (did,)).fetchall()
            macs = conn.execute("SELECT * FROM mac_seen WHERE device_id=? ORDER BY last_seen DESC LIMIT 2000", (did,)).fetchall()
            return self._json({"ok": True, "device": dict(d),
                               "ports": [dict(p) for p in ports], "macs": [dict(x) for x in macs]})
        self._json({"ok": False, "error": "unknown api path"}, 404)


def main() -> int:
    # Таблица слоя живости (alive.py) нужна панели для чтения состояния объектов. Создаём её
    # при старте: панель схему не накатывает, а без таблицы запросы со слоем упадут.
    try:
        import alive as _alive
        _conn = core.connect()
        _alive.ensure_table(_conn)
        _conn.close()
    except Exception as _exc:  # noqa: BLE001 — панель должна подняться в любом случае
        print(f"слой живости недоступен: {type(_exc).__name__}: {_exc}", flush=True)
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"equip web: http://{HOST}:{PORT}/ (db={DB_PATH})", flush=True)
    srv.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
