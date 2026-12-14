# equip

Сервис учёта сетевого оборудования и диагностики абонентов ВН-Телеком.

- `web/app.py` — панель (стандартная библиотека, SQLite).
- `equip_core.py` — профили оборудования, разбор SNMP, общие функции.
- `collect.py`, `olt.py`, `alive.py` — сбор MAC/портов, PON/ONU и слой живости.
- `bill_pull.py`, `olt_shaper.py`, `dhcp82.py` — интеграция с Felix 3, шейпер и option82.
- `assets.py`, `bras.py`, `access.py` — справочник устройств, BRAS и доступ к оборудованию.
- `schema.sql` — схема базы; миграции лежат отдельными `migrate_*.py`.

База и секреты в репозиторий не входят: `.env`, `*.sqlite3`, логи и резервные копии
исключены через `.gitignore`. На боевом сервере рабочая копия — `/var/www/equip`, база — `/var/lib/equip/equip.sqlite3`, настройки — `/etc/equip` (эти пути заданы в боевом `.env` и переопределяются `EQUIP_DATA`/`EQUIP_CONFIG`). Установщик на чистом сервере по умолчанию создаёт `data/` и `config/` рядом с проектом; для боевых путей задайте `EQUIP_DATA` и `EQUIP_CONFIG` при установке.

Настройки установки — `/settings` (вход через «Обслуживание»): реестр в
`settings_schema.py`, секреты — в `.env` (шаблон `.env.example`), CLI — `equipctl`.
Переносимая установка: `deploy/install.sh` (systemd или cron), обновление —
`deploy/update.sh` до тега; подробности в `docs/INSTALL.md` и `docs/UPDATE.md`.
Новые функции подключаются модулями: контракт `modules/base.py`, обзор —
`docs/ARCHITECTURE.md`.
