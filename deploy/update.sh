#!/usr/bin/env bash
# Щоразове оновлення Coupon Bot на сервері.
#
# Спочатку встановити цей скрипт і дозвіл sudo без пароля (один раз):
#   sudo install -o root -g root -m 755 update.sh /usr/local/bin/coupon-bot-update
#   echo 'green128 ALL=(ALL) NOPASSWD: /usr/local/bin/coupon-bot-update' \
#     | sudo tee /etc/sudoers.d/coupon-bot-deploy
#   sudo chmod 440 /etc/sudoers.d/coupon-bot-deploy && sudo visudo -c -f /etc/sudoers.d/coupon-bot-deploy
#
# Далі без пароля:
#   sudo /usr/local/bin/coupon-bot-update /home/green128/coupon-bot.tar
#   DRY_RUN=1 bash update.sh /tmp/coupon-bot.tar     # лише показати команди
set -euo pipefail

TAR="${1:?Вкажи шлях до tar-архіву, напр. /home/green128/coupon-bot.tar}"
APP=/opt/coupon-bot
U=couponbot
SERVICE=coupon-bot
LOG_DIR=/var/log/coupon-bot
DRY_RUN="${DRY_RUN:-0}"

run() {
  if [ "${DRY_RUN}" = "1" ]; then
    printf '    [dry-run] %s\n' "$*"
    return 0
  fi
  "$@"
}

as_app() {
  if [ "${DRY_RUN}" = "1" ]; then
    printf '    [dry-run] sudo -u %s %s\n' "${U}" "$*"
    return 0
  fi
  if command -v runuser >/dev/null 2>&1; then
    runuser -u "${U}" -- "$@"
  else
    su -s /bin/sh "${U}" -c "$*"
  fi
}

if [ ! -f "${TAR}" ]; then
  echo "Архів не знайдено: ${TAR}" >&2
  exit 1
fi

echo "[1/7] зупиняю сервіс"
run systemctl stop "${SERVICE}"

echo "[2/7] розпаковую код (.env, .venv і *.db не чіпаю)"
run mkdir -p "${APP}" "${LOG_DIR}"
run tar -xf "${TAR}" -C "${APP}"
run rm -f "${TAR}"

echo "[3/7] залежності"
if [ ! -d "${APP}/.venv" ]; then
  run python3 -m venv "${APP}/.venv"
fi
run "${APP}/.venv/bin/pip" install -q --upgrade pip </dev/null
run "${APP}/.venv/bin/pip" install -q -r "${APP}/requirements.txt" </dev/null

echo "[4/7] .env + права"
if [ ! -f "${APP}/.env" ]; then
  run cp "${APP}/.env.example" "${APP}/.env"
  echo "    !!! ${APP}/.env створено з .env.example — заповни секрети"
fi

# Секрети можна покласти у ~/server.env (поза git) — скрипт перенесе непорожні
# ключі в .env. Пошук: явний ENV_SRC → $HOME/server.env → домашня папка
# SUDO_USER → каталог tar-архіву (при повторному sudo від root SUDO_USER=root).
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
  run python3 - "${APP}/.env" "${ENV_SRC}" <<'PY'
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

run chmod 600 "${APP}/.env"
run chown -R "${U}:${U}" "${APP}" "${LOG_DIR}"

echo "[5/7] systemd-юніт"
run cp "${APP}/deploy/coupon-bot.service" "/etc/systemd/system/${SERVICE}.service"
run systemctl daemon-reload

echo "[6/7] швидка перевірка БД перед стартом"
CHECK_ENV="BOT_TOKEN=123456789:SELFTEST-0000000000000000000000000 ADMIN_IDS=11111"
CHECK_ENV="${CHECK_ENV} DATABASE_URL=sqlite+aiosqlite:///./_selftest_deploy.db"
CHECK_ENV="${CHECK_ENV} BOT_ENV_FILE=/dev/null"
# </dev/null — дочірній Python не повинен «з'їсти» решту скрипту, якщо його
# запустили потоком stdin (ssh 'sudo -S bash -s' < update.sh).
if as_app sh -c "cd '${APP}' && env ${CHECK_ENV} '${APP}/.venv/bin/python' '${APP}/check_db.py'" \
    </dev/null >"${LOG_DIR}/selfcheck-check_db.log" 2>&1; then
  echo "    check_db.py: OK"
else
  echo "    !!! check_db.py не пройшов — сервіс все одно стартує, докладно: ${LOG_DIR}/selfcheck-check_db.log"
fi
run rm -f "${APP}/_db_report.txt" "${APP}/_svc_report.txt" "${APP}/_ui_report.txt" "${APP}/_admin_report.txt"

echo "[7/7] старт"
run systemctl start "${SERVICE}"
if [ "${DRY_RUN}" != "1" ]; then
  sleep 3
  systemctl --no-pager -l status "${SERVICE}" || true
fi
echo
echo "Логи: journalctl -u ${SERVICE} -f"
# Маркер успішного оновлення для зовнішнього драйвера/CI.
echo "UPDATE_DONE"
