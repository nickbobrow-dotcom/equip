#!/usr/bin/env python3
"""Расписание задач установки: cron и systemd из одного списка.

Список задач — единственное место, где задано, что и с какой периодичностью
запускается. `equipctl schedule render` печатает cron-файл или раскладывает
systemd-юниты; установщик только вызывает его.
"""
from __future__ import annotations

import os
import shlex
from dataclasses import dataclass

import modules.registry as modreg


@dataclass(frozen=True)
class Job:
    key: str
    title: str
    script: str
    args: str
    cron: str
    calendar: str
    lock: str
    log: str
    wait: int = 0


JOBS: tuple[Job, ...] = (
    Job("collect-1", "Сбор MAC (1/2)", "collect.py",
        "--all --portion 1/2 --concurrency 4 --note cron-1",
        "*/7 * * * *", "*-*-* *:0/7:00", "collect1.lock", "collect.log"),
    Job("collect-2", "Сбор MAC (2/2)", "collect.py",
        "--all --portion 2/2 --concurrency 4 --note cron-2",
        "*/7 * * * *", "*-*-* *:0/7:00", "collect2.lock", "collect.log"),
    Job("olt", "Сбор PON", "olt.py", "--all --concurrency 4 --note cron",
        "*/10 * * * *", "*-*-* *:0/10:00", "olt.lock", "olt.log"),
    Job("bill", "Сбор из биллинга", "bill_pull.py", "",
        "*/30 * * * *", "*-*-* *:0/30:00", "bill.lock", "bill.log"),
    Job("bill-addresses", "Справочник адресов", "bill_pull.py", "--addresses",
        "10 4 * * *", "*-*-* 04:10:00", "addr.lock", "addr.log"),
    Job("alive", "Проверка доступности", "alive.py", "--all",
        "*/2 * * * *", "*-*-* *:0/2:00", "alive.lock", "alive.log"),
    Job("shaper-check", "Сверка шейпера", "olt_shaper.py", "--check",
        "*/5 * * * *", "*-*-* *:0/5:00", "shaper.lock", "olt_shaper.log"),
    Job("shaper-hourly", "Сверка головы", "olt_shaper_check.py", "--fix",
        "30 * * * *", "*-*-* *:30:00", "shaper.lock", "olt_shaper_check.log", 900),
    Job("shaper-daily", "Глубокая сверка головы", "olt_shaper_check.py", "--fix",
        "40 4 * * *", "*-*-* 04:40:00", "shaper.lock", "olt_shaper_check.log", 900),
    Job("dhcp82", "Аренды option82", "dhcp82.py", "",
        "*/5 * * * *", "*-*-* *:0/5:00", "dhcp82.lock", "dhcp82.log"),
)


def all_jobs() -> tuple[Job, ...]:
    """Штатные задачи плюс задачи зарегистрированных модулей."""
    extra = tuple(job for module in modreg.all_modules() for job in module.jobs)
    jobs = JOBS + extra
    seen: set[str] = set()
    for job in jobs:
        if job.key in seen:
            raise ValueError(f"повтор ключа задачи: {job.key}")
        seen.add(job.key)
    return jobs


def _q(value: str) -> str:
    return shlex.quote(value)


def render_cron(root: str, python: str, data: str, prefix: str = "",
                host: str = "127.0.0.1", port: int = 9200, log_dir: str = "") -> str:
    """Текст для /etc/cron.d/equip. Пути и аргументы экранируются."""
    web = f"{_q(python)} {_q(os.path.join(root, 'web/app.py'))}"
    env = f"env EQUIP_PREFIX={_q(prefix)} " if prefix else ""
    health = f"http://{host}:{port}/healthz"
    log_base = log_dir or data
    lines = [
        "SHELL=/bin/bash",
        "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
        "HOME=/root",
        "",
        "# Веб-сервис: запуск после загрузки и сторож раз в две минуты.",
        f"@reboot root cd {_q(root)} && setsid {env}{web} >> {_q(data + '/web.log')} 2>&1",
        f"*/2 * * * * root curl -fsS -m 6 {_q(health)} >/dev/null 2>&1 || "
        f"(cd {_q(root)} && setsid {env}{web} >> {_q(data + '/web.log')} 2>&1 &)",
        "",
    ]
    for job in all_jobs():
        cmd = f"{_q(python)} {_q(os.path.join(root, job.script))} {job.args}".rstrip()
        lock = os.path.join(data, job.lock)
        log = job.log if os.path.isabs(job.log) else os.path.join(log_base, job.log)
        flock = f"flock -w {job.wait}" if job.wait else "flock -n"
        lines.append(f"# {job.title}")
        lines.append(f"{job.cron} root {flock} {_q(lock)} {cmd} >> {_q(log)} 2>&1")
    return "\n".join(lines) + "\n"


def render_systemd(root: str, python: str, data: str, out: str,
                   prefix: str = "") -> list[str]:
    """Раскладывает unit/timer-файлы, возвращает список созданных путей."""
    os.makedirs(out, exist_ok=True)
    made: list[str] = []
    env_file = os.path.join(root, ".env")

    def write(name: str, text: str) -> None:
        path = os.path.join(out, name)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        made.append(path)

    web = f'''[Unit]
Description=equip web panel
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory={root}
EnvironmentFile=-{env_file}
{f'Environment=EQUIP_PREFIX={prefix}' if prefix else ''}
ExecStart={python} {os.path.join(root, "web/app.py")}
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
'''
    write("equip-web.service", web)

    for job in all_jobs():
        unit = f"equip-{job.key}"
        service = f'''[Unit]
Description=equip: {job.title}
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
WorkingDirectory={root}
EnvironmentFile=-{env_file}
ExecStart=/usr/bin/flock {'-w ' + str(job.wait) if job.wait else '-n'} {os.path.join(data, job.lock)} {python} {os.path.join(root, job.script)} {job.args}
Nice=10
'''
        timer = f'''[Unit]
Description=equip timer: {job.title}

[Timer]
OnCalendar={job.calendar}
Persistent=true
RandomizedDelaySec=20

[Install]
WantedBy=timers.target
'''
        write(f"{unit}.service", service)
        write(f"{unit}.timer", timer)
    return made
