# Обновление equip

Рабочая копия обновляется **до тега**, а не до `main`. `.env` и база не входят
в git и остаются на месте; перед обновлением делается копия.

```bash
cd /var/www/equip
sudo ./deploy/update.sh v0.2.0
```

Что делает скрипт:

1. проверяет, что рабочая копия чистая;
2. `equipctl backup` — копия базы и `.env` в `/var/lib/equip/backups`;
3. `git fetch --tags` и `git checkout <тег>`;
4. ставит `requirements.txt`;
5. идемпотентно применяет `schema.sql` (`equipctl init --no-admin`);
6. прогоняет `migrate_*.py` через `equipctl migrate`;
7. перерендеривает cron/systemd из `scheduler.py`;
8. перезапускает `equip-web` и ждёт `/healthz` до 120 с.

Если healthz не поднялся, скрипт печатает путь к копиям. Откат:

```bash
git checkout <прошлый тег>
# при необходимости: остановить сервис и восстановить
# /var/lib/equip/backups/equip-YYYYmmdd-HHMMSS.sqlite3
```

Автоматического `git pull` на проде нет: миграции и рестарт должны быть
осознанным действием.
