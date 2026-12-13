#!/usr/bin/env python3
"""Совместимость: 11-я серия теперь обслуживается общим шейпером.

    olt_shaper_11.py --olt N              → полный проход по голове
    olt_shaper_11.py --olt N --dry-run    → показать план, ничего не менять
    olt_shaper_11.py --olt N --check      → сверка с самой головой (чтение конфига)

Оставлено, чтобы старые команды, записи и привычки не ломались. Вся логика — в общем
`olt_shaper.py` и в движке `cdata_epon11.py`.
"""

from __future__ import annotations

import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
PY = os.path.join(ROOT, ".venv/bin/python")


def main() -> int:
    args = sys.argv[1:]
    if "--olt" not in args:
        print(__doc__)
        return 2
    head = args[args.index("--olt") + 1]
    if "--check" in args:
        cmd = [PY, os.path.join(ROOT, "olt_shaper_check.py"), "--olt", head]
    elif "--dry-run" in args:
        cmd = [PY, os.path.join(ROOT, "olt_shaper.py"), "--olt", head, "--dry-run"]
    else:
        cmd = [PY, os.path.join(ROOT, "olt_shaper.py"), "--olt", head]
    return subprocess.call(cmd)


if __name__ == "__main__":
    raise SystemExit(main())
