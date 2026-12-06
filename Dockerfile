# syntax=docker/dockerfile:1
# Coupon Bot — образ для запуску в Docker.
#
# Навіщо: на сервері, де немає пароля sudo, Docker (користувач у групі docker)
# дає продакшн-запуск з перезапуском після перезавантаження без root-доступу.
#
# Збірка і запуск (у каталозі репозиторію, поруч має бути .env):
#   APP_UID=$(id -u) APP_GID=$(id -g) docker compose build
#   docker compose up -d
# Логи:            docker compose logs -f --tail=100
# Самоперевірки:   docker compose run --rm bot python check_db.py
#
# Важливо: .env НЕ копіюється в образ (.dockerignore) — секрети потрапляють
# тільки через env_file / mount. База SQLite — у томі ./data.

FROM python:3.12-slim

# UID/GID співпадають із користувачем на хості, щоб bind-mount ./data
# був записуваним без chmod у контейнері чи на хості.
ARG APP_UID=1000
ARG APP_GID=1000

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    TZ=Europe/Kyiv

# tzdata потрібен zoneinfo ("Europe/Kyiv") для APScheduler
RUN apt-get update \
    && apt-get install -y --no-install-recommends tzdata \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Спершу залежності: цей шар кешується, код змінюється частіше за requirements.txt
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# Код проєкту
COPY . .

# Непривілейований користувач: застосунок не працює від root
RUN groupadd --system --gid "${APP_GID}" couponbot \
    && useradd --system --uid "${APP_UID}" --gid "${APP_GID}" \
         --home-dir /app --shell /usr/sbin/nologin couponbot \
    && mkdir -p /app/data \
    && chown -R "${APP_UID}:${APP_GID}" /app

USER "${APP_UID}:${APP_GID}"

# База в томі: дані переживають перебудову образу та оновлення коду
ENV DATABASE_URL=sqlite+aiosqlite:////app/data/coupon_bot.db

# Справжній liveness: getMe через Telegram Bot API. Якщо BOT_TOKEN не валідний —
# контейнер стає unhealthy, а не «працює й мовчить».
HEALTHCHECK --interval=60s --timeout=15s --start-period=45s --retries=3 \
    CMD ["python", "-c", "import os, urllib.request as u; t = os.environ['BOT_TOKEN']; u.urlopen('https://api.telegram.org/bot' + t + '/getMe', timeout=10)"]

CMD ["python", "main.py"]
