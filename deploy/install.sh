#!/usr/bin/env bash
# Установка pf-ya_bot в docker прямо на сервере.
# Запуск:
#   bash deploy/install.sh --yandex-token ТОКЕН --planfix-token ТОКЕН \
#       --account infars --web-port 8085 --public-url https://pf.example.com
# Переданные флаги не спрашиваются интерактивно; ~/.env или готовый .env
# в ~/pf-ya-bot имеют приоритет над флагами.
set -euo pipefail

REPO="https://github.com/m5242/pf-ya_bot.git"
ARCHIVE="https://github.com/m5242/pf-ya_bot/archive/refs/heads/main.tar.gz"
DIR="$HOME/pf-ya-bot"

YK=""; PA=""; PT=""; WPF=""; PURL=""
while [ $# -gt 0 ]; do
  case "$1" in
    --yandex-token) YK="$2"; shift 2;;
    --planfix-token) PT="$2"; shift 2;;
    --account) PA="$2"; shift 2;;
    --web-port) WPF="$2"; shift 2;;
    --public-url) PURL="$2"; shift 2;;
    *) echo "Неизвестный аргумент: $1"; exit 1;;
  esac
done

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
  PA=${PA:-infars}; WPF=${WPF:-8085}
  missing=""
  [ -z "$YK" ] && missing="$missing --yandex-token"
  [ -z "$PT" ] && missing="$missing --planfix-token"
  if [ -n "$missing" ]; then
    if [ ! -r /dev/tty ]; then
      echo "Не хватает обязательных параметров:$missing"
      echo "Пример: bash install.sh --yandex-token ... --planfix-token ... --account infars --web-port 8085 --public-url https://..."
      exit 1
    fi
    echo "Введите значения для .env (переданные флаги подставлены, Enter — оставить):"
    def() { [ -n "$1" ] && echo " [$1]"; }
    printf 'YANDEX_BOT_API_KEY%s: ' "$(def "$YK")"; read -r tmp < /dev/tty; YK=${tmp:-$YK}
    printf 'PLANFIX_ACCOUNT%s: ' "$(def "$PA")"; read -r tmp < /dev/tty; PA=${tmp:-$PA}
    printf 'PLANFIX_TOKEN%s: ' "$(def "$PT")"; read -r tmp < /dev/tty; PT=${tmp:-$PT}
    printf 'WEB_PORT%s: ' "$(def "$WPF")"; read -r tmp < /dev/tty; WPF=${tmp:-$WPF}
    printf 'PUBLIC_URL%s: ' "$(def "$PURL")"; read -r tmp < /dev/tty; PURL=${tmp:-$PURL}
  fi
  [ -n "$YK" ] && [ -n "$PT" ] || { echo "Нужны YANDEX_BOT_API_KEY и PLANFIX_TOKEN"; exit 1; }
  printf 'YANDEX_BOT_API_KEY=%s\nPLANFIX_ACCOUNT=%s\nPLANFIX_TOKEN=%s\nWEB_HOST=0.0.0.0\nWEB_PORT=%s\nPUBLIC_URL=%s\n' \
    "$YK" "$PA" "$PT" "$WPF" "$PURL" > .env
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
