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
run apt-get update -y
run apt-get install -y python3 python3-venv python3-pip git rsync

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
  run git clone "${REPO}" "${APP_DIR}"
  echo "    джерело: git clone ${REPO}"
fi

PIP="${APP_DIR}/.venv/bin/pip"
PY="${APP_DIR}/.venv/bin/python"

echo "==> Віртуальне середовище"
if [ ! -d "${APP_DIR}/.venv" ]; then
  run python3 -m venv "${APP_DIR}/.venv"
fi
run "${PIP}" install --upgrade pip
run "${PIP}" install -r "${APP_DIR}/requirements.txt"

echo "==> .env (секрети лиш тут, у git їх немає)"
if [ ! -f "${APP_DIR}/.env" ]; then
  run cp "${APP_DIR}/.env.example" "${APP_DIR}/.env"
  echo "    !!! створено ${APP_DIR}/.env із плейсхолдерами:"
  echo "    !!! заповни BOT_TOKEN, ADMIN_IDS, ADMITAD_*, VIP_PRICE_* і перезапусти сервіс"
else
  echo "    .env уже є — не чіпаю"
fi
run chmod 600 "${APP_DIR}/.env"

echo "==> Права"
run chown -R "${APP_USER}:${APP_USER}" "${APP_DIR}" "${LOG_DIR}"

echo "==> systemd"
run cp "${APP_DIR}/deploy/coupon-bot.service" "/etc/systemd/system/${SERVICE}.service"
run systemctl daemon-reload

echo "==> Самоперевірки (працюють без інтернету і без реальних секретів)"
FAILED=0
for check in check_db.py check_services.py check_ui.py check_admin.py; do
  if as_app "${PY}" "${APP_DIR}/${check}" >/dev/null 2>&1; then
    echo "    [OK]   ${check}"
  else
    echo "    [FAIL] ${check}"
    FAILED=$((FAILED + 1))
  fi
done
if [ "${FAILED}" -ne 0 ] && [ "${DRY_RUN}" != "1" ]; then
  echo "!!! ${FAILED} самоперевірок не пройшли — сервіс НЕ запускається." >&2
  echo "!!! Діагностика: cd ${APP_DIR} && sudo -u ${APP_USER} ${PY} check_db.py" >&2
  exit 1
fi

echo "==> Запуск сервісу"
run rm -f "${APP_DIR}/_db_report.txt" "${APP_DIR}/_svc_report.txt" \
  "${APP_DIR}/_ui_report.txt" "${APP_DIR}/_admin_report.txt"
run systemctl enable --now "${SERVICE}"
if [ "${DRY_RUN}" != "1" ]; then
  sleep 3
  systemctl --no-pager -l status "${SERVICE}" || true
fi

echo
echo "Готово. Дальші кроки:"
echo "  1) заповни секрети:      sudo nano ${APP_DIR}/.env"
echo "  2) sudo systemctl restart ${SERVICE}"
echo "  3) логи:                 journalctl -u ${SERVICE} -f"
echo "  4) увімкни Telegram Stars у @BotFather, інакше send_invoice не спрацює"
