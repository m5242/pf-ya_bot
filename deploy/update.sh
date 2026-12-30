#!/usr/bin/env bash
# Обновление уже установленного pf-ya_bot: git pull -> build -> restart.
# Запуск на сервере:   bash ~/pf-ya-bot/deploy/update.sh
# Или с локальной машины:   ssh pf-ya-bot 'bash ~/pf-ya-bot/deploy/update.sh'
set -euo pipefail

DIR="$HOME/pf-ya-bot"
cd "$DIR"

[ -f .env ] || { echo "Нет $DIR/.env — сначала выполните install.sh"; exit 1; }

DOCKER="docker"
docker info >/dev/null 2>&1 || DOCKER="sudo docker"

echo ">>> git pull"
git pull

WP=$(grep -m1 -E '^WEB_PORT=[0-9]+' .env | cut -d= -f2 | tr -dc '0-9'); WP=${WP:-8085}

echo ">>> build"
$DOCKER build -t pf-ya-bot:latest .

echo ">>> restart"
$DOCKER rm -f pf-ya-bot >/dev/null 2>&1 || true
$DOCKER run -d --name pf-ya-bot --restart unless-stopped \
  --env-file "$DIR/.env" -p "${WP}:${WP}" -v "$DIR/data:/app/data" \
  -e DATABASE=/app/data/bot.db pf-ya-bot:latest

sleep 8
$DOCKER ps --filter name=pf-ya-bot --format '{{.Names}} {{.Status}} {{.Ports}}'
curl -s "http://127.0.0.1:${WP}/health" && echo " <- health OK" || echo "health не отвечает, смотрите логи:"
$DOCKER logs --tail 15 pf-ya-bot || true
