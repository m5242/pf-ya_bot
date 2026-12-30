#!/usr/bin/env bash
# Установка pf-ya_bot в docker прямо на сервере.
# Запуск: bash deploy/install.sh  (или одной строкой сырым URL из README)
set -euo pipefail

REPO="https://github.com/m5242/pf-ya_bot.git"
ARCHIVE="https://github.com/m5242/pf-ya_bot/archive/refs/heads/main.tar.gz"
DIR="$HOME/pf-ya-bot"

echo ">>> [1/5] Docker"
if ! command -v docker >/dev/null 2>&1; then
  echo "Docker не найден, ставлю через get.docker.com (нужен sudo)..."
  curl -fsSL https://get.docker.com | sudo sh
  sudo usermod -aG docker "$USER" 2>/dev/null || true
fi
DOCKER="docker"
docker info >/dev/null 2>&1 || DOCKER="sudo docker"
$DOCKER --version

echo ">>> [2/5] Код"
if command -v git >/dev/null 2>&1; then
  if [ -d "$DIR/.git" ]; then git -C "$DIR" pull; else git clone "$REPO" "$DIR"; fi
else
  command -v curl >/dev/null 2>&1 || { echo "Нужен curl или git"; exit 1; }
  mkdir -p "$DIR"
  curl -fsSL "$ARCHIVE" | tar -xz --strip-components=1 -C "$DIR"
fi
cd "$DIR"
mkdir -p data

echo ">>> [3/5] .env"
if [ -f "$HOME/.env" ]; then
  cp "$HOME/.env" .env && echo "взят из ~/.env"
elif [ -s .env ]; then
  echo "уже существует, оставляю"
else
  if [ ! -r /dev/tty ]; then
    echo "Нет терминала (tty) для ввода. Скачайте скрипт и запустите: curl -fsSL <url> -o install.sh && bash install.sh"
    exit 1
  fi
  echo "Введите значения для .env:"
  read -rp "YANDEX_BOT_API_KEY: " YK < /dev/tty
  read -rp "PLANFIX_ACCOUNT [infars]: " PA < /dev/tty; PA=${PA:-infars}
  read -rp "PLANFIX_TOKEN: " PT < /dev/tty
  read -rp "WEB_PORT [8085]: " WP < /dev/tty; WP=${WP:-8085}
  read -rp "PUBLIC_URL (внешний URL для webhook): " PURL < /dev/tty
  printf 'YANDEX_BOT_API_KEY=%s\nPLANFIX_ACCOUNT=%s\nPLANFIX_TOKEN=%s\nWEB_HOST=0.0.0.0\nWEB_PORT=%s\nPUBLIC_URL=%s\n' \
    "$YK" "$PA" "$PT" "$WP" "$PURL" > .env
  chmod 600 .env
fi

echo ">>> [4/5] База bot.db"
for cand in "$HOME/bot.db" "$HOME/pf-ya-bot.db" "$HOME/pf-ya_bot.db" "$OLDPWD/bot.db"; do
  if [ -f "$cand" ] && [ ! -f data/bot.db ]; then
    cp "$cand" data/bot.db && echo "скопирована: $cand"
  fi
done
[ -f data/bot.db ] || echo "bot.db не найден — стартует с чистой базы (треды привяжутся заново)"

WP=$(grep -m1 -E '^WEB_PORT=[0-9]+' .env | cut -d= -f2 | tr -dc '0-9'); WP=${WP:-8085}

echo ">>> [5/5] Сборка и запуск (порт $WP)"
$DOCKER build -t pf-ya-bot:latest .
$DOCKER rm -f pf-ya-bot >/dev/null 2>&1 || true
$DOCKER run -d --name pf-ya-bot --restart unless-stopped \
  --env-file "$DIR/.env" -p "${WP}:${WP}" -v "$DIR/data:/app/data" \
  -e DATABASE=/app/data/bot.db pf-ya-bot:latest

sleep 8
$DOCKER ps --filter name=pf-ya-bot --format '{{.Names}} {{.Status}} {{.Ports}}'
$DOCKER logs --tail 20 pf-ya-bot || true
cat <<EOF

Готово. Проверка: curl http://127.0.0.1:${WP}/health
Не забудьте открыть порт ${WP} в файрволе хостера —
сценарии Planfix должны достучаться до http://<IP>:${WP}/pf/event
EOF
