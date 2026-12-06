#!/usr/bin/env bash
# Перше встановлення Coupon Bot на сервер (Ubuntu 22.04/24.04, Debian 12).
#
# Запуск від root:
#   sudo bash setup_server.sh                          # код береться з GitHub
#   sudo bash setup_server.sh /root/coupon-bot.tar     # код з tar-архіву (git archive)
#   DRY_RUN=1 bash setup_server.sh /tmp/coupon-bot.tar # лише показати команди
#
# Що робить: пакети → сервісний користувач → код → venv + залежності → .env →
# права → systemd → чотири самоперевірки → запуск сервісу. Скрипт ідемпотентний:
# повторний запуск нічого не псує (.env, база даних і venv залишаються).
set -euo pipefail

APP_USER="couponbot"
APP_DIR="/opt/coupon-bot"
SERVICE="coupon-bot"
REPO="https://github.com/IQpendak/coupon-bot.git"
LOG_DIR="/var/log/${SERVICE}"
TAR="${1:-}"
DRY_RUN="${DRY_RUN:-0}"

# Обгортка для всього, що щось змінює: DRY_RUN=1 лише друкує команду.
run() {
  if [ "${DRY_RUN}" = "1" ]; then
    printf '    [dry-run] %s\n' "$*"
    return 0
  fi
  "$@"
}

as_app() {
  if [ "${DRY_RUN}" = "1" ]; then
    printf '    [dry-run] sudo -u %s %s\n' "${APP_USER}" "$*"
    return 0
  fi
  if command -v runuser >/dev/null 2>&1; then
    runuser -u "${APP_USER}" -- "$@"
  else
    su -s /bin/sh "${APP_USER}" -c "$*"
  fi
}

if [ "${DRY_RUN}" != "1" ] && [ "$(id -u)" -ne 0 ]; then
  echo "Запускай від root: sudo bash setup_server.sh" >&2
  exit 1
fi

echo "==> Пакети"
export DEBIAN_FRONTEND=noninteractive
run apt-get update -y </dev/null
run apt-get install -y python3 python3-venv python3-pip git rsync </dev/null

echo "==> Сервісний користувач ${APP_USER}"
if ! id -u "${APP_USER}" >/dev/null 2>&1; then
  run useradd --system --create-home --home-dir "${APP_DIR}" --shell /usr/sbin/nologin "${APP_USER}"
else
  echo "    користувач уже існує"
fi
run mkdir -p "${APP_DIR}" "${LOG_DIR}"

echo "==> Код"
if [ -n "${TAR}" ] && [ -f "${TAR}" ]; then
  run tar -xf "${TAR}" -C "${APP_DIR}"
  echo "    джерело: ${TAR}"
elif [ -d "${APP_DIR}/.git" ]; then
  run git -C "${APP_DIR}" pull --ff-only
  echo "    джерело: git pull ${REPO}"
else
  run git clone "${REPO}" "${APP_DIR}" </dev/null
  echo "    джерело: git clone ${REPO}"
fi

PIP="${APP_DIR}/.venv/bin/pip"
PY="${APP_DIR}/.venv/bin/python"

echo "==> Віртуальне середовище"
if [ ! -d "${APP_DIR}/.venv" ]; then
  run python3 -m venv "${APP_DIR}/.venv"
fi
run "${PIP}" install --upgrade pip </dev/null
run "${PIP}" install -r "${APP_DIR}/requirements.txt" </dev/null

echo "==> .env (секрети лиш тут, у git їх немає)"
if [ ! -f "${APP_DIR}/.env" ]; then
  run cp "${APP_DIR}/.env.example" "${APP_DIR}/.env"
  echo "    !!! створено ${APP_DIR}/.env із плейсхолдерами:"
  echo "    !!! заповни BOT_TOKEN, ADMIN_IDS, ADMITAD_*, VIP_PRICE_* і перезапусти сервіс"
else
  echo "    .env уже є — не чіпаю"
fi

# Секрети можна привезти файлом поза git: scp ~/server.env на сервер — скрипт
# перенесе непорожні ключі в .env (значення з server.env мають пріоритет).
# Пошук: явний ENV_SRC → $HOME/server.env → домашня папка SUDO_USER → каталог
# самого tar-архіву. Важливо: якщо root запускає скрипт ще й через `sudo`,
# SUDO_USER стає root, тому каталог архіву — надійний запасний варіант.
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
if [ -n "${ENV_SRC:-}" ] && [ -f "${ENV_SRC}" ]; then
  echo "    переносю значення з ${ENV_SRC}"
  run python3 - "${APP_DIR}/.env" "${ENV_SRC}" <<'PY'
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
run chmod 600 "${APP_DIR}/.env"

echo "==> Права"
run chown -R "${APP_USER}:${APP_USER}" "${APP_DIR}" "${LOG_DIR}"

echo "==> systemd"
run cp "${APP_DIR}/deploy/coupon-bot.service" "/etc/systemd/system/${SERVICE}.service"
run systemctl daemon-reload

echo "==> Самоперевірки (працюють без інтернету і без реальних секретів)"
# Ізольоване середовище тестів: власні BOT_TOKEN/ADMIN_IDS і окрема БД, щоб
# перевірки не читали робочий .env і не писали у робочу базу. Каталоги для
# тимчасових звітів — теж у APP_DIR, бо домашня папка сервісного користувача
# налаштована як nologin і для запису не призначена.
#
# !!! `</dev/null` принципово важливий: скрипт часто запускають потоком stdin
# (`ssh host 'sudo -S bash -s' < setup_server.sh`). Якщо дочірній Python
# успадкує stdin, він дочитує решту скрипту — і наступні команди «зникають».
# Виведення перевірок — у лог, а не в /dev/null, щоб провал можна було діагностувати.
CHECK_ENV="BOT_TOKEN=123456789:SELFTEST-0000000000000000000000000 ADMIN_IDS=11111"
CHECK_ENV="${CHECK_ENV} DATABASE_URL=sqlite+aiosqlite:///./_selftest_deploy.db"
CHECK_ENV="${CHECK_ENV} BOT_ENV_FILE=/dev/null"
CHECK_LOG_DIR="${LOG_DIR}"
FAILED=0
for check in check_db.py check_services.py check_ui.py check_admin.py; do
  if as_app sh -c "cd '${APP_DIR}' && env ${CHECK_ENV} '${PY}' '${APP_DIR}/${check}'" \
      </dev/null >"${CHECK_LOG_DIR}/selfcheck-${check%.py}.log" 2>&1; then
    echo "    [OK]   ${check}"
  else
    echo "    [FAIL] ${check} (докладно: ${CHECK_LOG_DIR}/selfcheck-${check%.py}.log)"
    tail -6 "${CHECK_LOG_DIR}/selfcheck-${check%.py}.log" 2>/dev/null || true
    FAILED=$((FAILED + 1))
  fi
done
if [ "${FAILED}" -ne 0 ] && [ "${DRY_RUN}" != "1" ]; then
  echo "!!! ${FAILED} самоперевірок не пройшли — сервіс НЕ запускається." >&2
  echo "!!! Діагностика: cd ${APP_DIR} && sudo -u ${APP_USER} ${PY} check_db.py" >&2
  exit 1
fi

# Сервіс із плейсхолдером у BOT_TOKEN лише крутиться в crash-loop, тому старт
# робимо лише коли токен схожий на справжній (<digits>:<30+ символів>).
# sed, а не tr: `tr -d '"[:space:]'` сприймає клас [:space:] як набір окремих
# символів і з'їдає двокрапку та літери a,c,e,p,s з токена.
read_token() {
  grep -E '^[[:space:]]*BOT_TOKEN[[:space:]]*=' "${APP_DIR}/.env" 2>/dev/null \
    | tail -1 \
    | cut -d= -f2- \
    | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//' \
          -e 's/^"\(.*\)"$/\1/' -e "s/^'\(.*\)'\$/\1/"
}
TOKEN="$(read_token || true)"
looks_real=1
if ! printf '%s' "${TOKEN}" | grep -Eq '^[0-9]{6,}:[A-Za-z0-9_-]{30,}$'; then
  looks_real=0
fi
if printf '%s' "${TOKEN}" | grep -Eq '0{8}|x{6,}|X{6,}|A{10,}|your|placeholder|sample|changeme'; then
  looks_real=0
fi

echo "==> Запуск сервісу"
run rm -f "${APP_DIR}/_db_report.txt" "${APP_DIR}/_svc_report.txt" \
  "${APP_DIR}/_ui_report.txt" "${APP_DIR}/_admin_report.txt"

if [ "${DRY_RUN}" = "1" ] || [ "${looks_real}" = "1" ]; then
  run systemctl enable --now "${SERVICE}"
  if [ "${DRY_RUN}" != "1" ]; then
    sleep 3
    systemctl --no-pager -l status "${SERVICE}" || true
  fi
else
  run systemctl enable "${SERVICE}"
  echo "    !!! BOT_TOKEN у ${APP_DIR}/.env не схожий на справжній -> сервіс увімкнено, але не запущено"
  echo "    !!! заповни .env і виконай: sudo systemctl restart ${SERVICE}"
fi

echo
if [ "${looks_real}" = "1" ]; then
  echo "Готово. Сервіс запущено. Далі:"
  echo "  1) логи:                 journalctl -u ${SERVICE} -f"
  echo "  2) оновлення:            sudo /usr/local/bin/coupon-bot-update ~/coupon-bot.tar"
  echo "  3) увімкни Telegram Stars у @BotFather, інакше send_invoice не спрацює"
else
  echo "Готово. Дальші кроки:"
  echo "  1) заповни секрети:      sudo nano ${APP_DIR}/.env   (або scp ~/server.env і повтори скрипт)"
  echo "  2) sudo systemctl restart ${SERVICE}"
  echo "  3) логи:                 journalctl -u ${SERVICE} -f"
  echo "  4) увімкни Telegram Stars у @BotFather, інакше send_invoice не спрацює"
fi

# Маркер успішного встановлення: за ним стежить зовнішній драйвер/CI.
echo "INSTALL_DONE"
