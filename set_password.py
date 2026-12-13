#!/usr/bin/env python3
"""Смена пароля входа в веб-сервис «Справочник оборудования».

  set_password.py                     — показать логины
  set_password.py admin новыйпароль    — сменить пароль
Пароль в открытом виде нигде не хранится (pbkdf2-sha256 в /var/lib/equip/equip.sqlite3).
"""
from __future__ import annotations

import os
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "web"))

import app as webapp  # noqa: E402


def main() -> int:
    conn = webapp.connect()
    webapp.ensure_users(conn)
    args = sys.argv[1:]
    if len(args) < 2:
        names = [r["username"] for r in conn.execute("SELECT username FROM users ORDER BY username")]
        print("логины:", ", ".join(names))
        print("использование: set_password.py <логин> <новый пароль>")
        return 0
    webapp.set_user_password(conn, args[0], args[1])
    print(f"пароль обновлён для «{args[0]}»")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
