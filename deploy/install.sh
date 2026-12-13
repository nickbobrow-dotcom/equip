#!/usr/bin/env bash
# Установка equip на чистый Linux-сервер (bare metal, без Docker).
# Запуск: sudo ./deploy/install.sh [--cron|--systemd] [--prefix /equip]
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="${EQUIP_ROOT:-$(cd "$SCRIPT_DIR/.." && pwd)}"
DATA="${EQUIP_DATA:-/var/lib/equip}"
CONF="${EQUIP_CONFIG:-/etc/equip}"
PYTHON="${PYTHON:-python3}"
SCHEDULER="${EQUIP_SCHEDULER:-systemd}"
PREFIX="${EQUIP_PREFIX:-}"
ADMIN_PASSWORD="${EQUIP_ADMIN_PASSWORD:-}"
NO_SERVICE=0

while [ $# -gt 0 ]; do
  case "$1" in
    --cron) SCHEDULER=cron ;;
    --systemd) SCHEDULER=systemd ;;
    --prefix) PREFIX="${2:-}"; shift ;;
    --no-service) NO_SERVICE=1 ;;
    --admin-password) ADMIN_PASSWORD="${2:-}"; shift ;;
    *) echo "неизвестный аргумент: $1" >&2; exit 2 ;;
  esac
  shift
done

if [ "$(id -u)" != "0" ]; then
  echo "нужен root: sudo $0" >&2
  exit 1
fi
if ! command -v "$PYTHON" >/dev/null 2>&1; then
  echo "не найден $PYTHON (нужен Python 3.10+)" >&2
  exit 1
fi
"$PYTHON" - <<'PY'
import sys
if sys.version_info < (3, 10):
    raise SystemExit("нужен Python 3.10+, найден %s" % sys.version.split()[0])
PY

install -d -m 0755 "$DATA" "$DATA/bill" "$DATA/configs_backup" "$DATA/reports" "$CONF"
install -d -m 0755 "$DATA/backups"
if [ ! -d "$ROOT/.venv" ]; then
  "$PYTHON" -m venv "$ROOT/.venv"
fi
"$ROOT/.venv/bin/python" -m pip install --upgrade pip >/dev/null
"$ROOT/.venv/bin/pip" install -r "$ROOT/requirements.txt"

if [ ! -f "$ROOT/.env" ]; then
  cat > "$ROOT/.env" <<EOF
# Создано install.sh. Секреты и локальные пути — только здесь.
EQUIP_HOST=127.0.0.1
EQUIP_PORT=9200
EQUIP_PREFIX=$PREFIX
EQUIP_DB=$DATA/equip.sqlite3
EQUIP_SCHEMA=$ROOT/schema.sql
EOF
  chmod 600 "$ROOT/.env"
fi
# shellcheck disable=SC1091
set -a
. "$ROOT/.env"
set +a

if [ -n "$ADMIN_PASSWORD" ]; then
  "$ROOT/equipctl" --db "$EQUIP_DB" init --schema "$EQUIP_SCHEMA" --admin-password "$ADMIN_PASSWORD"
else
  "$ROOT/equipctl" --db "$EQUIP_DB" init --schema "$EQUIP_SCHEMA"
fi

if [ "$NO_SERVICE" = 1 ]; then
  echo "сервис не устанавливался (--no-service)"
  exit 0
fi

if [ "$SCHEDULER" = systemd ] && command -v systemctl >/dev/null 2>&1; then
  "$ROOT/equipctl" schedule render --format systemd --root "$ROOT" \
    --python "$ROOT/.venv/bin/python" --data "$DATA" --prefix "$PREFIX" \
    --out /etc/systemd/system >/dev/null
  systemctl daemon-reload
  systemctl enable --now equip-web.service
  for timer in /etc/systemd/system/equip-*.timer; do
    systemctl enable --now "$(basename "$timer")"
  done
else
  tmp="$(mktemp)"
  "$ROOT/equipctl" schedule render --format cron --root "$ROOT" \
    --python "$ROOT/.venv/bin/python" --data "$DATA" --prefix "$PREFIX" > "$tmp"
  install -m 0644 "$tmp" /etc/cron.d/equip
  rm -f "$tmp"
  (cd "$ROOT" && setsid env EQUIP_PREFIX="$PREFIX" "$ROOT/.venv/bin/python" web/app.py \
     >> "$DATA/web.log" 2>&1 &)
fi

for _ in $(seq 1 30); do
  if curl -fsS -m 3 "http://127.0.0.1:${EQUIP_PORT:-9200}/healthz" >/dev/null 2>&1; then
    echo "веб отвечает: http://127.0.0.1:${EQUIP_PORT:-9200}/healthz"
    break
  fi
  sleep 2
done

cat <<EOF

Установка завершена.
  проект: $ROOT
  данные: $DATA
  env:    $ROOT/.env
  запуск: $SCHEDULER

Nginx/TLS:
  пример — $ROOT/deploy/nginx/equip.conf.example
  скопируйте его в sites-available, замените домен и сертификаты.

Проверка:
  $ROOT/equipctl doctor
EOF
