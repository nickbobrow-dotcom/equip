#!/usr/bin/env python3
"""Разбор поискового запроса: один нормализатор на весь сервис.

Зачем: поиск сравнивал строку как есть, и от формата ввода зависел результат — «+7 921 953-16-71»
не находил абонента, «cc-2d-21-3b-d0-61» находил место на оборудовании, но не абонента,
«Медниково 42А» не находил ничего. Здесь запрос разбирается один раз и в трёх видах:

  * raw        — как ввели;
  * digits     — только цифры (телефон, лицевой счёт, часть адреса);
  * mac        — канонический MAC AA:BB:CC:DD:EE:FF, если запрос похож на MAC;
  * words      — слова запроса (адрес: «Медниково 42А» → «медниково», «42а»);
  * norm_*     — те же значения без разделителей, для сравнения «по-разному записано одно».

Правила намеренно простые: никаких догадок вроде «8 в начале телефона = +7» не делаем,
иначе запрос «8» начнёт находить чужие номера.
"""
from __future__ import annotations

import re

MAC_RE = re.compile(r"^[0-9a-fA-F]{2}([:-]?[0-9a-fA-F]{2}){5}$")
NON_WORD_RE = re.compile(r"[^0-9a-zA-Zа-яА-ЯёЁ]+")
PHONE_JUNK_RE = re.compile(r"[^0-9]")


def norm_mac(value: str) -> str:
    """MAC к виду AA:BB:CC:DD:EE:FF; пустая строка — запрос на MAC не похож."""
    text = re.sub(r"[^0-9A-Fa-f]", "", value or "")
    if len(text) != 12:
        return ""
    return ":".join(text[i:i + 2] for i in range(0, 12, 2)).upper()


def mac_key(value: str) -> str:
    """MAC без разделителей — сравнивать «12:34:56» и «123456» одним значением."""
    import equip_core as core
    return core.mac_key_value(value)


def norm_phone(value: str) -> str:
    """Цифры запроса: «+7 921 953-16-71» → «79219531671»."""
    return PHONE_JUNK_RE.sub("", value or "")


def norm_ls(value: str) -> str:
    """Лицевой счёт: буквы и цифры без разделителей, без ведущих нулей в номере.

    «ЮЛ-1602» → «ЮЛ1602», «0016524» → «16524»: у юрлиц и ИП свой префикс, поэтому счёт
    физлица «1602» не должен совпадать со счётом организации «ЮЛ-1602».
    """
    text = "".join(ch for ch in str(value or "").upper() if ch.isalnum())
    m = re.match(r"^([А-ЯЁ]*)(\d+)$", text)
    if m:
        return m.group(1) + (m.group(2).lstrip("0") or m.group(2))
    return text


def words(value: str) -> list[str]:
    """Слова запроса в нижнем регистре: «д. Медниково, 42А» → ['д', 'медниково', '42а']."""
    return [w for w in NON_WORD_RE.split((value or "").lower()) if w]


def norm_text(value: str) -> str:
    """Текст без разделителей и регистра — сравнение «по-разному записано одно»."""
    return "".join(words(value))


def looks_like_address(value: str) -> bool:
    """В запросе больше одного слова и есть буквы — похоже, вводят адрес одной строкой."""
    w = words(value)
    return len(w) > 1 and any(ch.isalpha() for ch in value or "")


def phone_forms(digits: str) -> list[str]:
    """Варианты одного и того же номера: как в базе он лежит без кода страны.

    В биллинге телефоны хранятся в национальном виде («9219531671»), а диктуют и вводят
    их и как «+7 921 953-16-71», и как «8 921 953-16-71». Поэтому к запросу добавляем
    те же цифры без ведущих 7 или 8.
    """
    out = [digits]
    if len(digits) == 11 and digits[0] in "78":
        out.append(digits[1:])
    return out


def parse(value: str) -> dict:
    """Разобранный запрос."""
    raw = (value or "").strip()
    digits = norm_phone(raw)
    return {
        "raw": raw,
        "lower": raw.lower(),
        "digits": digits,
        "phone_forms": phone_forms(digits),
        "digits_nolead": norm_ls(raw),
        "mac": norm_mac(raw),
        "mac_key": mac_key(raw),
        "words": words(raw),
        "norm_text": norm_text(raw),
        "empty": not raw,
    }


def phone_hit(query: dict, phone: str | None) -> bool:
    """Совпадает ли телефон абонента с запросом (в любом написании, но по цифрам)."""
    digits = norm_phone(phone or "")
    if not digits:
        return False
    for form in query.get("phone_forms") or [query["digits"]]:
        if not form:
            continue
        if form == digits:
            return True
        # хвост номера: «9531671» должен находить «+7 921 953-16-71»
        if len(form) >= 5 and (digits.endswith(form) or form.endswith(digits)):
            return True
    return False


def ls_hit(query: dict, ls: str | None) -> bool:
    """Совпадает ли лицевой счёт (с префиксом ЮЛ/ИП, ведущими нулями и без)."""
    have = norm_ls(str(ls or ""))
    q = query["digits_nolead"]
    return bool(q) and q == have


def text_hit(query: dict, *values: str | None) -> bool:
    """Есть ли в значениях запрос как подстрока (нормализованно, без учёта разделителей)."""
    q = query["norm_text"]
    if not q:
        return False
    hay = norm_text(" ".join(str(v or "") for v in values))
    return q in hay


def words_hit(query: dict, *values: str | None) -> bool:
    """Все слова запроса присутствуют в значениях — «Медниково 42А» находит «д. Медниково, д. 42А»."""
    q = query["words"]
    if not q:
        return False
    hay = norm_text(" ".join(str(v or "") for v in values))
    return all(w in hay for w in q)
