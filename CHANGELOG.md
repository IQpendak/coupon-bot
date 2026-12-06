# Changelog

Усі значущі зміни в проєкті документуються тут у форматі
[Keep a Changelog](https://keepachangelog.com/uk/1.1.0/),
проєкт дотримується [Semantic Versioning](https://semver.org/lang/uk/).

## [Unreleased]

### Added

- **Деплой однією командою** — `deploy/setup_server.sh` (перше встановлення:
  пакети → сервісний користувач → код → venv → залежності → `.env` → права →
  systemd → 4 самоперевірки → запуск), `deploy/update.sh` (як
  `/usr/local/bin/coupon-bot-update` з NOPASSWD-sudoers) і `deploy/deploy.ps1`
  (Windows: `git archive HEAD` → `scp` → `sudo coupon-bot-update` → статус).
  Скрипти ідемпотентні, підтримують `DRY_RUN=1`, авто-визначають passwordless
  sudo і мають безпечний фолбек `sudo -S`.
- **Docker-варіант без root** — `Dockerfile` (`python:3.12-slim`, non-root з
  UID/GID хоста, `HEALTHCHECK` через `getMe`), `docker-compose.yml` (том
  `./data:/app/data`, `restart: unless-stopped`, `env_file: .env`, логи 3×10 МБ,
  `no-new-privileges`, 512 МБ / 1 CPU), `.dockerignore` (`.env` і БД не в образі)
  та `deploy/docker-deploy.sh` (розпакування → `.env` → build → 4 самоперевірки
  в контейнері → запуск; `RESET_DB=1` для чистої бази; запуск відкладається, якщо
  `BOT_TOKEN` схожий на плейсхолдер).
- **Розділ 11 у `DEPLOY.md`** — Docker: встановлення, щоденні команди, оновлення,
  бекап тому і таблиця «systemd чи Docker».

## [0.1.0] — 2026-12-06

Перший робочий реліз: бот повністю функціональний «від Admitad до оплати».

### Added

- **Шар БД (`database/`)** — асинхронні моделі SQLAlchemy 2.0 `User`, `Coupon`,
  `Payment`, тип `UTCDateTime` (усі дати в UTC з `tzinfo`), `session_scope()`,
  `init_db()`, ~50 CRUD-функцій: реєстрація юзера, `grant_vip()` з накопиченням
  днів, `refresh_vip_status()`, upsert купонів чанками, пошук `_contains_any`
  (регістронезалежний для кирилиці), `list_categories()`, `get_admin_stats()`,
  `create_payment()` з унікальністю `telegram_payment_charge_id`.
- **Інтеграція Admitad (`services/admitad_api.py`)** — `AdmitadClient` на `aiohttp`:
  OAuth2 (`client_credentials` / `refresh_token`), кеш токена з оновленням
  заздалегідь і по `401/403`, пагінація `offset/limit` зі стелею сторінок,
  повтори на `429/5xx` з `Retry-After`, нормалізація вкладених `brand`/`category`,
  фільтрація прострочених і відхилених модерaцією, правило авто-VIP
  (знижка ≥ 30% або ключове слово), м'яке приховування купонів, що зникли з API.
- **Фонові задачі (`services/scheduler.py`)** — `AsyncIOScheduler`: синхронізація
  купонів кожні 3 год, щогодинна перевірка прострочених VIP із розсилкою
  повідомлення **рівно один раз**; `max_instances=1`, `coalesce=True`,
  обробка `EVENT_JOB_ERROR` / `EVENT_JOB_MISSED`.
- **Інтерфейс (`keyboards/`, `handlers/user_handlers.py`)** — Reply-меню,
  категорії з БД, пошук бренду через FSM, «Топ VIP-купони», універсальна
  inline-пагінація `⬅️ | стор. X/Y | Вперед ➡️`, картка купона з `<code>`-промокодом
  або 🔒-заглушкою для без-VIP.
- **Монетизація (`handlers/vip_handlers.py`)** — тарифи 1 міс / 3 міс / назавжди,
  `answer_invoice(currency="XTR", provider_token="")`, `pre_checkout_query`
  (валідація валюти, payload і суми), `successful_payment` → запис платежу +
  активація/продовження VIP, ідемпотентність за `charge_id`.
- **Адмін-панель (`handlers/admin_handlers.py`)** — root-фільтр `IsAdmin`,
  `/admin` зі статистикою юзерів/VIP/купонів/Stars, кнопка ручної синхронізації
  Admitad із звітом, масова розсилка через FSM (`copyMessage`, обробка
  блокувань і флуд-контролю, прогрес у повідомленні).
- **Точка входу `main.py`** — `parse_mode=HTML`, черга роутерів
  `admin → vip → user`, `init_db()` і первинна синхронізація купонів на порожній
  базі, запуск/зупинка планувальника, реєстрація команд (окремі для адмінів),
  коректне завершення по Ctrl+C.
- **Самоперевірки без інтернету** — `check_db.py` (43), `check_services.py` (52,
  локальний фейковий Admitad API на `aiohttp.web`), `check_ui.py` (194, реальний
  `Dispatcher` + сесія-«записувач» Bot API), `check_admin.py` (80) — **369 перевірок**.
- **Інфраструктура** — `.env.example`, `.gitignore`, `.gitattributes`, `LICENSE` (MIT),
  `DEPLOY.md`, `deploy/coupon-bot.service`, GitHub Actions workflow із прогонгом
  усіх самоперевірок на Python 3.11 і 3.12.

### Security

- `.env` із секретами виключено з git; токен Admitad не потрапляє в логи (`repr()`),
  у логах бота токен показаний замаскованим (`123456789:********`).
- HTML-екранування всіх зовнішніх даних (назви брендів з Admitad) перед
  вставкою в HTML-повідомлення; url-кнопки лише `http/https` (`safe_http_url`).

[0.1.0]: https://github.com/IQpendak/coupon-bot/releases/tag/v0.1.0
