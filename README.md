# 🎟️ Coupon Bot — промокоди з Admitad та VIP за Telegram Stars

<p align="center">
  <img alt="CI" src="https://github.com/IQpendak/coupon-bot/actions/workflows/ci.yml/badge.svg">
  <img alt="Python" src="https://img.shields.io/badge/python-3.11%20%7C%203.12-blue?logo=python&logoColor=white">
  <img alt="aiogram" src="https://img.shields.io/badge/aiogram-3.34-blueviolet?logo=telegram">
  <img alt="SQLAlchemy" src="https://img.shields.io/badge/SQLAlchemy-2.0%20async-red">
  <img alt="Checks" src="https://img.shields.io/badge/self--checks-404-brightgreen">
  <img alt="License" src="https://img.shields.io/badge/license-MIT-green">
</p>

Асинхронний Telegram-бот, який збирає **промокоди з Admitad Marketing API**, показує
їх за брендом і категорією, а найвигідніші («ексклюзивні») ховає за **VIP-підписку**.
Оплата — **Telegram Stars (XTR)**, без зовнішніх платіжок і еквайєрингу.

> ✅ Працює без налаштування Admitad: бот показує те, що вже є в БД, а купони
> з'являться після заповнення `ADMITAD_*` у `.env`.
>
> ✅ 404 самоперевірки проходять **без інтернету й без секретів**:
> `python check_db.py && python check_services.py && python check_ui.py && python check_admin.py`

---

## ✨ Можливості

| Модуль | Опис |
| --- | --- |
| **Синхронізація Admitad** | OAuth2 (`client_credentials`/`refresh_token`), кеш токена з оновленням заздалегідь і по `401`, пагінація `offset/limit`, повтори на `429/5xx` з `Retry-After`, upsert купонів, м'яке приховування тих, що зникли з API |
| **Авто-VIP** | купон стає ексклюзивним, якщо знижка ≥ `VIP_MIN_DISCOUNT_PERCENT` (типово 30%) **або** у назві/описі є слово з `VIP_KEYWORDS` (`ексклюзив`, `exclusive`, …) |
| **Пошук і категорії** | `🔍 Пошук бренду` через FSM (`iHerb`, `Foxtrot`, кирилиця теж працює), `📂 Категорії` з унікальних значень БД, універсальна inline-пагінація `⬅️ \| стор. X/Y \| Вперед ➡️` |
| **Картка купона** | для VIP — промокод у `<code>…</code>` (копіювання у 1 клік) + посилання й url-кнопка; для без-VIP — 🔒-заголовок, **код і посилання не виводяться взагалі**, натомість кнопка «⭐ Купити VIP для доступу» |
| **VIP за Stars** | тарифи 1 міс / 3 міс / назавжди, `send_invoice` у `XTR` з `provider_token=""`, підтвердження `pre_checkout_query`, видача й **накопичення** днів, захист від повторної видачі по `telegram_payment_charge_id` |
| **Фонові задачі** | `AsyncIOScheduler`: купони кожні 3 год, щогодинна перевірка прострочених VIP із повідомленням юзеру **рівно один раз** |
| **Адмін-панель** | `/admin` зі статистикою (юзери, VIP, купони, **сума Stars**), кнопка ручної синхронізації Admitad із звітом, масова розсилка текстом/фото через `copyMessage` з обробкою блокувань і флуд-контролю |
| **Безпечність** | HTML-екранування всіх зовнішніх даних, url-кнопки лише `http/https`, токен Admitad не потрапляє в логи, `.env` поза git |

## 🧱 Стек

- **Python 3.11+** (перевірено на 3.12), повністю async
- **aiogram 3.34** — long polling, FSM, `CallbackData`-фабрики, `DefaultBotProperties(parse_mode=HTML)`
- **SQLAlchemy 2.0 (async) + aiosqlite** — SQLite для MVP, міграція на PostgreSQL = змінити `DATABASE_URL`
- **aiohttp** — HTTP-клієнт Admitad і локальний фейковий сервер у тестах
- **APScheduler 3.11** — `AsyncIOScheduler` з `IntervalTrigger`
- **pydantic v2 + pydantic-settings** — конфигурація з `.env` і валідація на старті

## 📂 Структура

```
coupon_bot/
├── main.py                    # запуск: БД → Bot(HTML) → роутери → scheduler → polling
├── config.py                  # Settings з .env (pydantic-settings) + get_settings()
├── requirements.txt           # зафіксовані версії
├── .env.example               # шаблон змінних середовища (копіювати у .env)
├── Dockerfile                 # образ python:3.12-slim, non-root, healthcheck через getMe
├── docker-compose.yml         # запуск у контейнері: том ./data, лиміти, restart
├── .dockerignore              # .env, БД і кеші не потрапляють в образ
├── DEPLOY.md                  # VPS + systemd або Docker: встановлення, оновлення, бекап
├── CHANGELOG.md               # історія змін
├── database/
│   ├── models.py              # User, Coupon, Payment, VipPlan, UTCDateTime
│   ├── session.py             # async engine, session_scope(), init_db(), SQLite-прагми
│   └── requests.py            # ~50 async CRUD-функцій (пошук, upsert, статистика)
├── keyboards/
│   └── builders.py            # Reply-меню, inline-клавіатури, Pagination, callback-фабрики
├── handlers/
│   ├── common.py              # load_user(), HTML-екранування, edit_or_answer()
│   ├── user_handlers.py       # /start, категорії, пошук (FSM), топ VIP, картки купонів
│   ├── vip_handlers.py        # тарифи, інвойс XTR, pre_checkout, successful_payment
│   └── admin_handlers.py      # /admin, статистика, ручна синхронізація, розсилка
├── services/
│   ├── admitad_api.py         # AdmitadClient + fetch_and_sync_coupons()
│   └── scheduler.py           # coupon_sync_job + vip_expiry_job
├── deploy/
│   ├── coupon-bot.service     # systemd-юніт з автозапуском
│   ├── setup_server.sh        # перше встановлення на VPS (ідемпотентне)
│   ├── update.sh              # оновлення = /usr/local/bin/coupon-bot-update
│   ├── docker-deploy.sh       # встановлення/оновлення в Docker, БЕЗ sudo
│   └── deploy.ps1             # деплой з Windows: git archive → scp → sudo update
├── .github/workflows/ci.yml   # прогон усіх самоперевірок на 3.11 і 3.12
└── check_*.py                 # самоперевірки (без інтернету), див. нижче
```

## 🚀 Локальний запуск

```powershell
# 1. Віртуальне середовище (Python 3.11+)
python -m venv .venv
.\.venv\Scripts\Activate.ps1        # Linux/macOS: source .venv/bin/activate

# 2. Залежності
python -m pip install --upgrade pip
pip install -r requirements.txt

# 3. Конфігурація
Copy-Item .env.example .env         # Linux/macOS: cp .env.example .env
# заповни BOT_TOKEN, ADMIN_IDS, ADMITAD_*, VIP_PRICE_*

# 4. Перевірка, що все працює (інтернет і реальні креденшели не потрібні)
python check_db.py
python check_services.py
python check_ui.py
python check_admin.py

# 5. Запуск бота (зупинка — Ctrl+C)
python main.py
```

При старті бот сам: створює таблиці, завантажує купони з Admitad **якщо база порожня**,
запускає планувальник і реєструє меню команд (для адмінів — окреме).

## ⚙️ Змінні середовища

**Telegram**

| Змінна | Опис |
| --- | --- |
| `BOT_TOKEN` | токен бота від [@BotFather](https://t.me/BotFather) |
| `ADMIN_IDS` | Telegram ID адміністраторів через кому (див. @userinfobot); без них `/admin` недоступний |

**Admitad Marketing API**

| Змінна | Опис |
| --- | --- |
| `ADMITAD_CLIENT_ID`, `ADMITAD_CLIENT_SECRET` | креденшели з кабінету Admitad → API |
| `ADMITAD_WEBSITE_ID` | ID майданчика (у кабінеті — `PID…`); потрібен для `/coupons/website/{website_id}/` |
| `ADMITAD_GRANT_TYPE` | `client_credentials` (типово) або `refresh_token` |
| `ADMITAD_REFRESH_TOKEN` | потрібен лише для `refresh_token` |
| `ADMITAD_SCOPE` | права токена, типово `coupons coupons_for_website advcampaigns_for_website` (без `coupons_for_website` ендпоінт майданчика дає 403) |
| `ADMITAD_COUPONS_PATH` | основний ендпоінт купонів, типово `/coupons/website/{website_id}/` |
| `ADMITAD_FALLBACK_COUPONS_PATH` | необов'язковий запасний ендпоінт; типово вимкнений (задайте `/coupons/` лише якщо потрібні загальні пропозиції) |
| `ADMITAD_REGION` | необов'язковий регіон акцій (`UA`, `PL`, …) |
| `ADMITAD_LANG` | мова відповідей API (`uk`) |
| `ADMITAD_PAGE_SIZE`, `ADMITAD_MAX_PAGES` | розмір і максимальна кількість сторінок пагінації |
| `ADMITAD_MAX_RETRIES`, `ADMITAD_RETRY_BACKOFF`, `ADMITAD_REQUEST_TIMEOUT` | повтори запитів і таймаут |
| `ADMITAD_TOKEN_SAFETY_MARGIN` | за скільки секунд до кінця терміну оновлювати токен |

**VIP і Telegram Stars**

| Змінна | Опис |
| --- | --- |
| `VIP_PRICE_1M`, `VIP_PRICE_3M`, `VIP_PRICE_FOREVER` | ціна тарифу **у Stars (XTR)**, цілі ≥ 1 |
| `VIP_DAYS_1M`, `VIP_DAYS_3M` | тривалість тарифів у днях (для `forever` не використовується) |
| `VIP_MIN_DISCOUNT_PERCENT` | від яких знижок купон вважається VIP-ексклюзивом |
| `VIP_KEYWORDS` | ключові слова через кому, які теж роблять купон VIP |

**База й службове**

| Змінна | Опис |
| --- | --- |
| `DATABASE_URL` | `sqlite+aiosqlite:///./coupon_bot.db` або PostgreSQL DSN |
| `SQL_ECHO` | `true` — логувати всі SQL-запити (лише для розробки) |
| `COUPON_SYNC_INTERVAL_MINUTES` | період синхронізації купонів (типово 180) |
| `VIP_EXPIRY_CHECK_INTERVAL_MINUTES` | період перевірки прострочених VIP (типово 60) |
| `RUN_COUPON_SYNC_ON_START` | запускати синхронізацію одразу після старту |
| `COUPON_DELETE_GRACE_DAYS` | через скільки днів після закінчення терміну купон видаляється остаточно (`0` — не видаляти) |
| `TIMEZONE` | часовий пояс планувальника й дати в адмін-статистиці |
| `LOG_LEVEL` | `DEBUG` \| `INFO` \| `WARNING` \| `ERROR` |

## 🗄️ Схема БД

- `users` — `tg_id` (унікальний), `username`, `full_name`, `is_vip`,
  `vip_expires_at` (`NULL` = безстроковий VIP), `created_at`
- `coupons` — `admitad_id` (унікальний), `brand_name`, `category`, `title`,
  `description`, `promocode`, `discount`, `goto_link`, `date_end`,
  `is_vip` (ексклюзив), `is_active` (м'яке приховування), `created_at`, `updated_at`
- `payments` — `user_id` → `users.id`, `amount_stars`, `payload`
  (`vip_1m` / `vip_3m` / `vip_forever`), `telegram_payment_charge_id`
  (унікальний — захист від повторної видачі), `created_at`

Усі дати зберігаються в **UTC** і повертаються як `datetime` із `tzinfo`
(тип-декоратор `UTCDateTime`), тому терміни VIP не залежать від локального часу сервера.

## 🧪 Самоперевірка замість юніт-тестів

Замість класичного pytest у проєкті чотири самодостатні скрипти: вони запускають
**реальний код** (роутери, БД, HTTP) у ізольованому середовищі й нічого не
«мокають» на рівні логіки. Кожен використовує власну тестову базу
`_selftest_*.db`, тому бойову не чіпає.

| Скрипт | Перевірок | Що перевіряє |
| --- | --- | --- |
| `check_db.py` | 43 | схеми, реєстрацію юзера, `grant_vip()` і накопичення днів, upsert купонів, пошук (у т.ч. кирилицею), категорії, статистику, платіжі й унікальність `charge_id` |
| `check_services.py` | 87 | реальний HTTP до **локального фейкового Admitad** (`aiohttp.web`): OAuth2, кеш токена й повтор на `401`, пагінацію `offset`/`limit`, обидва ендпоінти (`/coupons/website/{id}/` і `/coupons/` з `_meta`+`results`), fallback лише за явного налаштування, мапінг `campaign.name`/`categories[]`/`exclusive`, фільтрацію прострочених/неактивних, правило авто-VIP, приховування й видалення, налаштування планувальника |
| `check_ui.py` | 194 | справжній `Dispatcher` + `Bot` із сесією-«записувачем»: тексти, клавіатури, пагінацію, FSM пошуку, картки VIP/без-VIP, параметри інвойса (`provider_token == ""`, `XTR`, один `LabeledPrice`), `pre_checkout_query`, нарахування VIP, дублі платежів |
| `check_admin.py` | 80 | фільтр `IsAdmin`, статистику на реальних даних, ручну синхронізацію (успіх/помилка API/нештатна помилка), розсилку на 33 юзерів з блокуваннями та `Retry-After`, скасування, а також збірку `main.py` |

Разом **404 перевірки**, у CI проганяються на Python 3.11 і 3.12.

## 🔑 Як підключити Admitad API

1. Кабінет Admitad → **Інструменти → API / інтеграції** → створити додаток.
   Потрібні права `coupons`, **`coupons_for_website`** та
   `advcampaigns_for_website` — саме їх запитує типовий `ADMITAD_SCOPE`.
   Без `coupons_for_website` ендпоінт майданчика відповідає
   `403 {"error_description": "insufficient scope: coupons_for_website"}`.
2. Скопіювати `client_id` / `client_secret` і **ID майданчика** (у кабінеті
   підписаний як `PID…`) у `.env`: `ADMITAD_CLIENT_ID`,
   `ADMITAD_CLIENT_SECRET`, `ADMITAD_WEBSITE_ID`.
3. Перезапустити бота (або натиснути `🔄 Оновити базу Admitad зараз` в `/admin`).

### Два джерела купонів і чому вони різняться

| Ендпоінт | Що містить | Умова |
| --- | --- | --- |
| `/coupons/website/{website_id}/` | купони, схвалені **для вашого майданчика**; тільки вони несуть **текст промокода** (`coupon`/`code`) | `ADMITAD_WEBSITE_ID` + scope `coupons_for_website`; поки Admitad нічого не схвалив — `count: 0` |
| `/coupons/` | загальна стрічка акцій акаунта: бренд, знижка, посилання | scope `coupons`; полів `coupon`/`code` **немає** (`is_tracking_promo_code: false`) |

Бот спершу питає основний ендпоінт (`ADMITAD_COUPONS_PATH`), а якщо той поверне
**0 записів**, переходить на запасний лише якщо `ADMITAD_FALLBACK_COUPONS_PATH`
задано явно. За замовчуванням загальна стрічка вимкнена, бо її пропозиції можуть
бути не схвалені для майданчика. Якщо сайтова стрічка успішно повернула 0 записів
і fallback вимкнено, старі числові ID купонів Admitad ховаються, але лишаються в
історії. Щоб бот показував загальні акції, явно задай `/coupons/` у fallback.

Що робить бот під час синхронізації:

```
POST /token/                     → access_token (кешується, оновлюється заздалегідь і по 401)
GET  ADMITAD_COUPONS_PATH        → пагінація offset/limit (ADMITAD_PAGE_SIZE × ADMITAD_MAX_PAGES)
   ↓ 0 записів → fallback лише якщо ADMITAD_FALLBACK_COUPONS_PATH задано
   ↓ нормалізація: brand.name / campaign.name → brand_name, categories[] → category,
     campaign.site_url → goto_link, exclusive → is_vip, відсікання неактивних status/flags
   ↓ фільтр: date_end < now → не зберігаємо
   ↓ авто-VIP: знижка ≥ VIP_MIN_DISCOUNT_PERCENT або ключове слово
upsert: нові — вставляються, наявні — оновлюються (is_active модерації не чіпається)
приховування: чого немає у видачі API → is_active = False (історія лишається)
видалення: прострочені давніше за COUPON_DELETE_GRACE_DAYS
```

> Якщо API-помилка сталася або пагінацію не вдалося завершити, синхронізація
> зупиняється без масового приховування. Успішна порожня сайтова стрічка з
> вимкненим fallback навмисно ховає старі купони Admitad; ручні/non-numeric записи
> не зачіпаються.

## ⭐ Оплата через Telegram Stars

У @BotFather: `/bots` → *Bot Settings* → *Payments* → увімкнути **Telegram Stars**.
Ціни у `.env` — **кількість Stars**, тобто `VIP_PRICE_1M=250` = 250 ⭐.

| Крок | Що відбувається |
| --- | --- |
| `⭐ Мій VIP-статус` / `/vip` | статус («безстроково» / «активний до дати, залишилось N дн.» / «підписки немає») + тарифи |
| кнопка тарифу | `answer_invoice(currency="XTR", provider_token="", payload="vip_1m", prices=[LabeledPrice(...)])` |
| `pre_checkout_query` | `answer(ok=True)`: відмова лише для валюти ≠ `XTR`, невідомого `payload` або некоректної суми (відповідь обов'язкова — Telegram чекає ≤ 10 с) |
| `successful_payment` | запис у `payments` → `grant_vip()` (дні **накопичуються** до чинної дати) → повідомлення про активацію |

Гарантії: `telegram_payment_charge_id` унікальний, тому повторна доставка того самого
апдейта не нараховує VIP вдругу; невідомий `payload` чи не `XTR` — платіж усе одно
записується (щоб не «загубити» гроші), але VIP не активується.

## 🛠 Адмін-панель (лише `ADMIN_IDS`)

| Команда / кнопка | Дія |
| --- | --- |
| `/admin`, `/stats` | юзери (всього / нові за 24 год / за тиждень), VIP (активні, безстрокові, прострочені), купони, топ-5 брендів, **Stars: усього, за тиждень, кількість платежів** |
| `🔄 Оновити базу Admitad зараз` / `/sync` | ручна синхронізація + звіт: отримано, додано, оновлено, позначено VIP, приховано, видалено, час |
| `📢 Зробити розсилку` / `/broadcast` | FSM: надішли текст або фото → `copyMessage` усім юзерам; звіт «доставлено / заблокували / помилки», прогрес оновлюється під час розсилки |
| `❌ Скасувати` / `/cancel` | вихід із режиму розсилки |

Доступ реалізовано root-фільтром роутера (`IsAdmin`): подія не-адміна взагалі не
долітає до адмін-хендлерів, тому «виток» команд неможливий.

## ⏱ Фонові задачі

| Задача | Період | Дія |
| --- | --- | --- |
| `admitad_coupon_sync` | `COUPON_SYNC_INTERVAL_MINUTES` (3 год) | завантаження й upsert купонів |
| `vip_expiry_check` | `VIP_EXPIRY_CHECK_INTERVAL_MINUTES` (1 год) | юзерам із `vip_expires_at <= now` спочатку надсилається повідомлення, і лише потім вимикається `is_vip` — тому повідомлення приходить **рівно один раз** |

Обидві задачі перехоплюють винятки (планувальник не падає), `max_instances=1`
і `coalesce=True` захищають від паралельних і «накопичених» запусків.

## 🧭 Ключові рішення

- **Всі дати в UTC** — `UTCDateTime` (`TypeDecorator`) повертає `datetime` із `tzinfo`.
- **Безстроковий VIP** — `is_vip = True` і `vip_expires_at IS NULL`.
- **Продовження накопичується** — `grant_vip()` додає дні до чинної дати, а не з нуля.
- **Ідемпотентність платежів** — унікальний `charge_id` + перехоплення `IntegrityError`.
- **Пошук без урахування регістру для кирилиці** — у SQLite `LIKE` ігнорує регістр
  лише для ASCII, тому `_contains_any()` порівнює колонку з кількома варіантами слова.
- **SQLite прагми** — `journal_mode=WAL`, `foreign_keys=ON`, `busy_timeout=5000`
  проставляються в події `connect`.
- **`callback_data` ≤ 64 байти** — категорії кодуються індексом, довгий пошуковий
  запит живе у FSM, а не в кнопках; фабрики `CallbackData` кидають `ValueError`
  задовго до відправки.
- **М'яке видалення купонів** — `is_active = False` замість втрати історії.
- **Токен Admitad не светиться в логах** — `__repr__` замінений на `***`,
  а запит за токеном захищений `asyncio.Lock` (паралельні корутини не отримують його двічі).
- **Старт не падає через зовнішні сервіси** — помилки Admitad, `delete_webhook`
  і `set_my_commands` лише логиуються.

## 🚢 Деплой

Два варіанти — з `sudo` і без нього (той самий код, той самий `.env`):

```powershell
# A) systemd (потрібен sudo на сервері)
.\deploy\deploy.ps1 -FirstInstall    # пакети → користувач → код → venv → .env → systemd → самоперевірки → запуск
.\deploy\deploy.ps1                  # щоразове оновлення
```

```bash
# B) Docker — якщо sudo немає, а Docker є (користувач у групі docker)
git archive --format=tar -o coupon-bot.tar HEAD
scp coupon-bot.tar user@server:
ssh user@server "mkdir -p ~/coupon-bot; tar -xf ~/coupon-bot.tar -C ~/coupon-bot"
ssh user@server "cd ~/coupon-bot && bash deploy/docker-deploy.sh ~/coupon-bot.tar"
docker compose ps ; docker compose logs -f --tail=100
```

Ручний шлях, `systemd`-юніт [`deploy/coupon-bot.service`](deploy/coupon-bot.service),
`Dockerfile` + [`docker-compose.yml`](docker-compose.yml), бекап SQLite, перехід на
PostgreSQL і налаштування доступу (deploy-ключі, sudoers) — у [`DEPLOY.md`](DEPLOY.md).
Боту не потрібен публічний URL: він працює за довгим polling'ом.

## 🗺 Дорожна карта

- [ ] Повернення Stars (`refund_star_payment`) + обробка chargeback
- [ ] Адмін-керування купонами: `/add_coupon`, `/hide_coupon`, `/givevip`
- [ ] Middleware реєстрації юзера для кожного апдейта
- [ ] Webhook-режим поруч із polling
- [ ] PostgreSQL + повнотекстовий пошук замість `LIKE`
- [ ] `RedisStorage` для FSM, якщо бот працює у кількох процесах

## 📄 Ліцензія

MIT — див. [`LICENSE`](LICENSE). Користування, зміни й поширення — вільні,
з умовою збереження зазначення авторства.


