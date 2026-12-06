#!/usr/bin/env bash
# Встановлення / оновлення Coupon Bot у Docker БЕЗ sudo.
#
# Призначення: сервери, де є Docker (користувач у групі docker), але немає
# пароля sudo. Дані (SQLite) і секрети (.env) живуть у каталозі проєкту на
# хості, тому оновлення коду чи перебудова образу нічого не знищують.
#
# Локально (Windows/Linux) готуємо архів і відправляємо:
#   git archive --format=tar -o coupon-bot.tar HEAD
#   scp coupon-bot.tar deploy/docker-deploy.sh user@server:
# На сервері:
#   bash docker-deploy.sh                 # встановить у ~/coupon-bot
#   APP_DIR=/opt-docker/coupon-bot bash docker-deploy.sh /path/to/coupon-bot.tar
#
# Аргумент: шлях до tar-архіву (за замовчуванням ~/coupon-bot.tar).
set -euo pipefail

APP_DIR="${APP_DIR:-$HOME/coupon-bot}"
TAR="${1:-$HOME/coupon-bot.tar}"
SELF="$(cd "$(dirname "$0")" && pwd)/$(basename "$0")"

echo "[1/6] каталог проєкту: ${APP_DIR}"
mkdir -p "${APP_DIR}"

if [ -f "${TAR}" ]; then
  echo "[2/6] розпаковую код (.env і ./data не чіпаю)"
  tar -xf "${TAR}" -C "${APP_DIR}"
else
  echo "[2/6] архіву немає (${TAR}) — використовую те, що вже лежить у ${APP_DIR}"
  if [ ! -f "${APP_DIR}/docker-compose.yml" ]; then
    echo "    !!! немає ні архіву, ні коду в ${APP_DIR}" >&2
    exit 1
  fi
fi

cd "${APP_DIR}"

# якщо всередині архіву був deploy/docker-deploy.sh — синхронізуємо сам скрипт
if [ -f "${APP_DIR}/deploy/docker-deploy.sh" ] && [ "${APP_DIR}/deploy/docker-deploy.sh" != "${SELF}" ]; then
  cp -f "${APP_DIR}/deploy/docker-deploy.sh" "${SELF}" 2>/dev/null || true
fi

echo "[3/6] .env (секрети лиш у git-ігнорованому файлі)"
if [ ! -f "${APP_DIR}/.env" ]; then
  cp "${APP_DIR}/.env.example" "${APP_DIR}/.env"
  echo "    створено ${APP_DIR}/.env із плейсхолдерами — заповни BOT_TOKEN, ADMIN_IDS, ADMITAD_*"
fi
chmod 600 "${APP_DIR}/.env"
mkdir -p "${APP_DIR}/data"

# Секрети можна привезти файлом поза git: scp ~/server.env на сервер і скрипт
# перенесе непорожні ключі в .env (значення з server.env мають пріоритет).
# Пошук: явний ENV_SRC → $HOME/server.env → домашня папка SUDO_USER → каталог
# tar-архіву.
if [ -z "${ENV_SRC:-}" ]; then
  for candidate in \
      "$HOME/server.env" \
      "/home/${SUDO_USER:-}/server.env" \
      "/root/server.env" \
      "$(dirname -- "${TAR:-/nonexistent}")/server.env"; do
    if [ -n "${candidate}" ] && [ -f "${candidate}" ]; then
      ENV_SRC="${candidate}"
      break
    fi
  done
fi
if [ -f "${ENV_SRC:-/nonexistent}" ]; then
  echo "    переносю значення з ${ENV_SRC}"
  python3 - "${APP_DIR}/.env" "${ENV_SRC}" <<'PY'
import pathlib
import sys

target, source = map(pathlib.Path, sys.argv[1:3])
lines = target.read_text(encoding="utf-8").splitlines()

updates: dict[str, str] = {}
for raw in source.read_text(encoding="utf-8").splitlines():
    line = raw.strip()
    if not line or line.startswith("#") or "=" not in line:
        continue
    key, _, value = line.partition("=")
    key, value = key.strip(), value.strip().strip('"').strip("'")
    if key and value:
        updates[key] = value

merged, seen = [], set()
for line in lines:
    key = line.split("=", 1)[0].strip()
    if key in updates:
        merged.append(f"{key}={updates[key]}")
        seen.add(key)
    else:
        merged.append(line)
merged += [f"{key}={value}" for key, value in updates.items() if key not in seen]
target.write_text("\n".join(merged) + "\n", encoding="utf-8")
print(f"    перенесено ключів: {len(updates)} (оновлено наявних: {len(seen)})")
PY
fi

# RESET_DB=1 bash docker-deploy.sh — чиста початкова база (напр. після тестового запуску)
if [ "${RESET_DB:-0}" = "1" ]; then
  echo "    !!! RESET_DB=1 -> видаляю ${APP_DIR}/data/*.db*"
  rm -f "${APP_DIR}"/data/*.db "${APP_DIR}"/data/*.db-shm "${APP_DIR}"/data/*.db-wal
fi

command -v docker >/dev/null 2>&1 || { echo "    !!! docker не знайдено" >&2; exit 1; }
docker compose version >/dev/null 2>&1 || { echo "    !!! немає плагіна 'docker compose' (v2)" >&2; exit 1; }

echo "[4/6] збірка образу (UID=$(id -u), GID=$(id -g))"
APP_UID="$(id -u)" APP_GID="$(id -g)" docker compose build

echo "[5/6] самоперевірки в контейнері (працюють без інтернету і секретів)"
# Самоперевірки мають детерміноване середовище: власні тестові BOT_TOKEN/ADMIN_IDS
# та окрему БД, щоб не читати ADMIN_IDS з робочого .env і не писати в робочу базу.
CHECK_ENV=(
  -e "BOT_TOKEN=123456789:SELFTEST-0000000000000000000000000"
  -e "ADMIN_IDS=11111"
  -e "DATABASE_URL=sqlite+aiosqlite:///./_selftest_deploy.db"
)
checks_failed=0
for check in check_db.py check_services.py check_ui.py check_admin.py; do
  if docker compose run --rm --no-deps "${CHECK_ENV[@]}" bot "python" "${check}" >/tmp/coupon-bot-check.log 2>&1; then
    echo "    [OK]   ${check} ($(grep -c '\[OK\]' /tmp/coupon-bot-check.log || true) перевірок)"
  else
    checks_failed=$((checks_failed + 1))
    echo "    [FAIL] ${check} — останні 15 рядків:"
    tail -15 /tmp/coupon-bot-check.log
  fi
done
if [ "${checks_failed}" -ne 0 ]; then
  echo "    !!! самоперевірок з помилками: ${checks_failed} — сервіс не стартував" >&2
  exit 1
fi

# BOT_TOKEN у .env — без нього бот не стартує, тому не crash-имо контейнер.
# sed, а не tr: `tr -d '"[:space:]'` сприймає [:space:] як набір окремих
# символів і знищує двокрапку та літери a,c,e,p,s з токена.
read_token() {
  grep -E '^[[:space:]]*BOT_TOKEN[[:space:]]*=' "${APP_DIR}/.env" 2>/dev/null \
    | tail -1 \
    | cut -d= -f2- \
    | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//' \
          -e 's/^"\(.*\)"$/\1/' -e "s/^'\(.*\)'\$/\1/"
}
TOKEN="$(read_token || true)"
looks_real=1
# формальна форма: "<digits>:<30+ символів>"
if ! printf '%s' "${TOKEN}" | grep -Eq '^[0-9]{6,}:[A-Za-z0-9_-]{30,}$'; then
  looks_real=0
fi
# відверті плейсхолдери з .env.example: 1234567890:AAH000…, xxx…, your_token_here
if printf '%s' "${TOKEN}" | grep -Eq '0{8}|x{6,}|X{6,}|A{10,}|your|placeholder|sample|changeme'; then
  looks_real=0
fi

if [ "${looks_real}" != "1" ]; then
  echo "[6/6] BOT_TOKEN у .env не схожий на справжній -> запуск відкладено"
  echo
  echo "  1) nano ${APP_DIR}/.env      # BOT_TOKEN, ADMIN_IDS, ADMITAD_*, VIP_PRICE_*"
  echo "  2) docker compose up -d"
  echo "  3) docker compose logs -f --tail=100"
  echo "DOCKER_READY (образ зібрано, перевірки пройдені, запуск не виконано)"
  exit 0
fi

echo "[6/6] запуск"
docker compose up -d
sleep 6
docker compose ps
state="$(docker inspect -f '{{.State.Status}}' coupon-bot 2>/dev/null || echo unknown)"
if [ "${state}" != "running" ]; then
  echo "    !!! контейнер не працює (стан: ${state}) — логи:" >&2
  docker compose logs --tail=25 >&2
  exit 1
fi
echo "--- логи (останні 20 рядків) ---"
docker compose logs --tail=20
echo
echo "Логи далі:            docker compose logs -f --tail=100"
echo "Статус/перезапуск:    docker compose ps ; docker compose restart"
echo "Оновлення:            git archive + scp + bash docker-deploy.sh"
echo "UPDATE_DONE"
