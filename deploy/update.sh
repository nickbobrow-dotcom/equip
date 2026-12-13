#!/usr/bin/env bash
# Обновление до тега. Запуск: sudo ./deploy/update.sh v0.2.0
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="${EQUIP_ROOT:-$(cd "$SCRIPT_DIR/.." && pwd)}"
DATA="${EQUIP_DATA:-/var/lib/equip}"
TARGET="${1:-}"

if [ "$(id -u)" != "0" ]; then
  echo "нужен root: sudo $0 <тег>" >&2
  exit 1
fi
if [ ! -d "$ROOT/.git" ]; then
  echo "$ROOT не git-репозиторий" >&2
  exit 1
fi
if [ -n "$(git -C "$ROOT" status --porcelain)" ]; then
  echo "в рабочей копии есть незакоммиченные изменения — обновление остановлено" >&2
  git -C "$ROOT" status --short
  exit 1
fi
if [ -z "$TARGET" ]; then
  TARGET="$(git -C "$ROOT" describe --tags --abbrev=0 2>/dev/null || true)"
fi
if [ -z "$TARGET" ]; then
  echo "укажите тег: $0 v0.2.0" >&2
  exit 1
fi

echo "── копия базы и .env"
"$ROOT/equipctl" backup --out "$DATA/backups"

echo "── git: $TARGET"
git -C "$ROOT" fetch --tags
git -C "$ROOT" checkout "$TARGET"

echo "── зависимости"
"$ROOT/.venv/bin/pip" install -r "$ROOT/requirements.txt"

echo "── схема (идемпотентно, без смены пользователей)"
"$ROOT/equipctl" init --no-admin --schema "$ROOT/schema.sql"

echo "── перезапуск"
if [ -f "$ROOT/.env" ]; then
  # shellcheck disable=SC1091
  set -a
  . "$ROOT/.env"
  set +a
fi
if command -v systemctl >/dev/null 2>&1 && systemctl list-unit-files equip-web.service >/dev/null 2>&1; then
  systemctl restart equip-web.service
else
  pid="$(pgrep -f "^$ROOT/.venv/bin/python .*web/app.py" || true)"
  if [ -n "$pid" ]; then
    kill $pid
    echo "веб остановлен; cron-сторож поднимет его в течение двух минут"
  else
    echo "процесс веба не найден — проверьте запуск вручную"
  fi
fi

ok=0
for _ in $(seq 1 40); do
  if curl -fsS -m 3 "http://127.0.0.1:${EQUIP_PORT:-9200}/healthz" >/dev/null 2>&1; then ok=1; break; fi
  sleep 2
done
if [ "$ok" = 1 ]; then
  echo "обновление завершено: $TARGET"
else
  echo "healthz не отвечает. Откат: git -C $ROOT checkout <прошлый тег>, затем восстановите базу из $DATA/backups." >&2
  exit 1
fi
