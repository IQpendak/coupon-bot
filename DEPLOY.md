# 🚀 Деплой Coupon Bot

Бот працює за довгим polling’ом (`getUpdates`), тому йому не потрібні публічний
URL, webhook і reverse-proxy — достатньо одного процесу на VPS і `systemd`
для автозапуску. Секрети живуть лише в `.env` на сервері, у git вони не потрапляють.

## 1. Вимоги до сервера

| Компонент | Мінімально |
| --- | --- |
| ОС | Ubuntu 22.04 / Debian 12 (інша Linux також підходить) |
| Python | 3.11+ (перевірено на 3.12) |
| RAM | ~120 МБ на процес |
| Диск | < 100 МБ + база SQLite (росте разом з кількістю купонів) |
| Мережа | вихід у `api.telegram.org` та `api.admitad.com` |

## 2. Перше встановлення

> 🚀 **Найшвидше — однією командою з Windows:** `.\deploy\deploy.ps1 -FirstInstall`
> (він же ставить `python3-venv`, користувача, venv, `.env`, systemd і запускає
> чотири самоперевірки — деталі в розділі 10). Нижче — ручний варіант, щоб було
> зрозуміло, що саме відбувається.
>
> 🐳 **Якщо на сервері немає пароля sudo, але є Docker** — розділ 11: той самий код
> запускається в контейнері з автозапуском і без root-права.

```bash
# 1. залежності системи
sudo apt update && sudo apt install -y python3-venv python3-pip git

# 2. сервісний користувач без пароля і без shell-входу
sudo useradd --system --create-home --home-dir /opt/coupon-bot --shell /usr/sbin/nologin couponbot

# 3. код
sudo git clone https://github.com/IQpendak/coupon-bot.git /opt/coupon-bot
cd /opt/coupon-bot
sudo -u couponbot python3 -m venv .venv
sudo -u couponbot .venv/bin/pip install --upgrade pip
sudo -u couponbot .venv/bin/pip install -r requirements.txt

# 4. конфігурація (права тільки для власника!)
sudo -u couponbot cp .env.example .env
sudo -u couponbot chmod 600 .env
sudo nano /opt/coupon-bot/.env     # BOT_TOKEN, ADMIN_IDS, ADMITAD_*, VIP_PRICE_*

# 5. перевірка, що все на місці (працює без інтернету і без реальних креденшелів)
sudo -u couponbot .venv/bin/python check_db.py
sudo -u couponbot .venv/bin/python check_services.py
sudo -u couponbot .venv/bin/python check_ui.py
sudo -u couponbot .venv/bin/python check_admin.py

# 6. пробний запуск у консолі
sudo -u couponbot .venv/bin/python main.py     # Ctrl+C для зупинки
```

## 3. Автозапуск через systemd

```bash
sudo cp /opt/coupon-bot/deploy/coupon-bot.service /etc/systemd/system/coupon-bot.service
sudo systemctl daemon-reload
sudo systemctl enable --now coupon-bot
systemctl status coupon-bot --no-pager
```

Корисні команди:

```bash
journalctl -u coupon-bot -f                 # логи в реальному часі
journalctl -u coupon-bot --since "1 hour ago"
sudo systemctl restart coupon-bot           # після правки .env
sudo systemctl stop coupon-bot
```

Якщо нужно змінити шлях, користувача або інтерпретатор — правте
`/etc/systemd/system/coupon-bot.service` і виконайте `daemon-reload`.

## 4. Оновлення

```bash
cd /opt/coupon-bot
sudo -u couponbot git pull --ff-only
sudo -u couponbot .venv/bin/pip install -r requirements.txt
sudo -u couponbot .venv/bin/python check_db.py   # швидка перевірка перед рестартом
sudo systemctl restart coupon-bot
```

Схема БД створюється автоматично при старті (`init_db()`). Колонок **ручно**
додавати не треба, але при великих змінах схеми в проєкті закладено лише
«м’який» шлях: нові таблиці створюються, а зміну типів краще робити міграцією
(Alembic) або першим запуском на порожній БД + повторна синхронізація Admitad.

## 5. Бекап і відновлення SQLite

```bash
# бекап (WAL-режим: знімок саме через .backup або копіювання при зупиненому сервісі)
sudo systemctl stop coupon-bot
sudo -u couponbot tar -czf /root/coupon_bot-$(date +%F).tgz -C /opt/coupon-bot coupon_bot.db
sudo systemctl start coupon-bot

# або «гарячий» бекап без зупинки
sudo -u couponbot .venv/bin/python -c "import sqlite3;sqlite3.connect('/opt/coupon-bot/coupon_bot.db').backup(sqlite3.connect('/root/coupon_bot-hot.db'))"
```

У `.env` можна увімкнути `SQL_ECHO=true` для локальної відладки — на продакшені
тримати `false`.

## 6. Перехід на PostgreSQL

1. `pip install asyncpg` (і додати в `requirements.txt`).
2. `DATABASE_URL=postgresql+asyncpg://user:pass@localhost/coupon_bot`.
3. Моделі й запити не змінюються; пошук по бренду краще перевести на
   `ilike`/повнотекстовий індекс (зараз використовується сумісний із SQLite
   варіант `_contains_any`).

## 7. Налаштування бота в Telegram

- Токен — від [@BotFather](https://t.me/BotFather), рядок `BOT_TOKEN`.
- `ADMIN_IDS` — числові Telegram ID адміністраторів через кому
  (у @userinfobot); без них адмін-панель недоступна.
- **Щоб працювала оплата:** у @BotFather → `/bots` → *Bot Settings* →
  *Payments* → увімкнути **Telegram Stars**. Без цього `send_invoice`
  повертає `TelegramBadRequest` (бот це логує й показує юзеру пояснення).
- Команди меню реєструються автоматично при старті: загальні для всіх і
  адмінські (`/admin`, `/stats`, `/sync`, `/broadcast`, `/cancel`) — per-chat.

## 8. Часті проблеми

| Симптом | Причина / що робити |
| --- | --- |
| старт падає з `ValidationError: BOT_TOKEN` | `.env` відсутній або не заповнений; права `600`, файл має бути в корені проєкту |
| `TelegramUnauthorizedError` | невірний `BOT_TOKEN` або бота зупинив/видалив власник |
| у бота 0 купонів | не заповнено `ADMITAD_CLIENT_ID/SECRET/WEBSITE_ID`; після заповнення — `/sync` або рестарт |
| `Admitad повернув HTTP 401` | креденшели Marketing API недійсні або немає права `coupons` |
| купони «не оновлюються» | планувальник не запущений? у логах має бути `Планувальник запущено (tz=…)` і дві задачі |
| юзери не отримали розсилку | вони заблокували бота — дивіться звіт `⛔ Заблокували бота: N` |

### 8.1 Купонів мало чи немає: що саме видає Admitad

Бот читає купони з `ADMITAD_COUPONS_PATH`. Запасний
`ADMITAD_FALLBACK_COUPONS_PATH` (наприклад, `/coupons/`) вимкнений за
замовчуванням, бо загальна стрічка може містити пропозиції, не схвалені для
вашого майданчика. Якщо його явно налаштовано, перехід на fallback буде видно в
лозі. Коли сайтова стрічка успішно порожня і fallback вимкнений, старі числові
ID купонів Admitad приховуються, а записи лишаються в історії БД.

Щоб побачити, що реально доступно акаунту, виконай на сервері:

```bash
cd /opt/coupon-bot && sudo -u couponbot BOT_ENV_FILE=/opt/coupon-bot/.env \
  .venv/bin/python - <<'PY'
import asyncio, os
from config import get_settings
from services.admitad_api import AdmitadAPIError, AdmitadClient

async def main():
    s = get_settings()
    c = AdmitadClient(s)
    for label, url in (("основний", s.admitad_coupons_url),
                       ("запасний", s.admitad_fallback_coupons_url)):
        if not url:
            continue
        try:
            raw, pages = await c._fetch_pages(url, {"limit": 100, "offset": 0, "format": "json"}, 100)
            with_code = sum(1 for r in raw if r.get("coupon") or r.get("code"))
            print(f"{label:9} {url}\n          записів={len(raw)} сторінок={pages} з кодом={with_code}")
        except AdmitadAPIError as e:
            print(f"{label:9} {url}\n          HTTP {e.status}: {e.payload}")
    await c.close()

asyncio.run(main())
PY
```

Інтерпретація:

| Результат | Що це означає |
| --- | --- |
| `403 insufficient scope: coupons_for_website` | у `ADMITAD_SCOPE` не вистачає `coupons_for_website` — випиши його (типовий `ADMITAD_SCOPE` вже містить) |
| `404` на основному | `ADMITAD_WEBSITE_ID` не числовий/невірний — візьми `PID…` з кабінету Admitad |
| `записів=0` на основному, `>0` на запасному | загальна стрічка має пропозиції поза сайтом; бот використовує їх лише якщо fallback задано в `.env` |
| `з кодом=0` у запасній стрічці | так і має бути: `/coupons/` не містить тексту промокода (`is_tracking_promo_code: false`). Коди дає лише ендпоінт майданчика |

Тобто якщо хочеш, щоб у боті були **саме промокоди**, а не лише «знижка за
посиланням», потрібно в кабінеті Admitad додати сайт/майданчик і подати заявку
на купони для нього — тоді `/coupons/website/{PID}/` почне віддавати записи з
полем `coupon`, і бот підхопить їх без змін у коді.

## 9. Доступ до репозиторію (git)

Репозиторій: <https://github.com/IQpendak/coupon-bot>, гілка `main`, реліз —
тег `v0.1.0`. Локально налаштовано два remote-и:

| Remote | Адреса | Для чого |
| --- | --- | --- |
| `origin` | `https://github.com/IQpendak/coupon-bot.git` | щоденні `git pull` / `git push` (автентифікація через `gh` або Git Credential Manager) |
| `deploy-ssh` | `git@github.com:IQpendak/coupon-bot.git` | пуш змін у `.github/workflows/**` |

Чому два: OAuth-токен `gh` має scopes `repo, read:org, gist`, а GitHub
забороняє такому токену створювати/змінювати файли в `.github/workflows/`
(потрібен scope `workflow`). Тому CI-конфіг заходить через SSH **deploy-ключ**
`~/.ssh/coupon_bot_deploy` (з `write_access=true`), а все інше — звичайним
HTTPS. У `~/.ssh/config` додано блок:

```sshconfig
Host github.com
  HostName github.com
  User git
  IdentityFile "~/.ssh/coupon_bot_deploy"
  IdentityFile "~/.ssh/discount_bot_deploy"
```

```bash
# звичайний пуш
git push origin main

# пуш, якщо чіпляли .github/workflows/ci.yml
git push deploy-ssh main
git push deploy-ssh --tags

# клон на сервері (публічний репозиторій, ключ не потрібен)
git clone https://github.com/IQpendak/coupon-bot.git
```

Альтернатива без SSH-ключа — один раз видати токену scope `workflow`, після
чого `deploy-ssh` не знадобиться:

```bash
gh auth refresh --scopes workflow
git remote remove deploy-ssh
```

Видалити deploy-ключ, якщо він більше не потрібен:

```bash
gh api -X DELETE repos/IQpendak/coupon-bot/keys/172274999
```

## 10. Автоматизація: `deploy/deploy.ps1` (оновлення однією командою)

У репозиторії три допоміжні файли:

| Файл | Призначення |
| --- | --- |
| `deploy/setup_server.sh` | **перше** встановлення: пакети → сервісний користувач → код → venv → залежності → `.env` → права → systemd → 4 самоперевірки → запуск. Ідемпотентний, `.env`/БД не чіпає |
| `deploy/update.sh` | **щоразове** оновлення: зупинка → розпакування tar → залежності → права → юніт → `check_db.py` → старт. Встановлюється як `/usr/local/bin/coupon-bot-update` |
| `deploy/docker-deploy.sh` | те саме в **Docker без sudo**: розпакування → `.env` → `docker compose build` → 4 самоперевірки в контейнері → `up -d` (розділ 11) |
| `deploy/deploy.ps1` | обгортка з Windows: `git archive HEAD` → `scp` → `sudo coupon-bot-update` → статус сервісу |

### 10.1 Перший запуск на новій машині

```powershell
cd d:\Mої проекти\Боти\coupon_bot
.\deploy\deploy.ps1 -FirstInstall                      # 192.168.0.103 / green128
.\deploy\deploy.ps1 -FirstInstall -ServerIp 1.2.3.4 -User deploy -Port 22
```

Скрипти вміють `DRY_RUN=1`, тому логіку можна переглянути без змін на сервері:

```bash
ssh green128@192.168.0.103
DRY_RUN=1 sudo bash ~/setup_server.sh ~/coupon-bot.tar
```

### 10.2 Дозвіл оновлювати бота без пароля (зроби один раз)

```bash
sudo install -o root -g root -m 755 /opt/coupon-bot/deploy/update.sh /usr/local/bin/coupon-bot-update
echo 'green128 ALL=(ALL) NOPASSWD: /usr/local/bin/coupon-bot-update' | sudo tee /etc/sudoers.d/coupon-bot-deploy
sudo chmod 440 /etc/sudoers.d/coupon-bot-deploy && sudo visudo -c -f /etc/sudoers.d/coupon-bot-deploy
```

### 10.3 Щоразове оновлення

```powershell
.\deploy\deploy.ps1                    # код з актуального HEAD
.\deploy\deploy.ps1 -WithEnv           # разом з локальним .env (обережно: перезаписе .env на сервері)
```

Якщо `git archive` архівує лише закомічений стан, то правки «в робочому дереві»
на сервер не потраплять — спершу `git commit`.

Обидва скрипти (`setup_server.sh` і `update.sh`) підхоплюють і секрети: якщо в
домашньому каталозі є `~/server.env` (поза git), непорожні ключі з нього
переносяться в `/opt/coupon-bot/.env`, тому `nano` на сервері не потрібен:

```powershell
scp -i "$env:USERPROFILE\.ssh\discount_bot_deploy" server.env green128@192.168.0.103:
.\deploy\deploy.ps1 -FirstInstall
```

Якщо `BOT_TOKEN` у `.env` — плейсхолдер, `setup_server.sh` увімкне сервіс
(`systemctl enable`), але **не запустить**, щоб не крутити crash-loop: достатньо
заповнити `.env` і зробити `sudo systemctl restart coupon-bot`.

### 10.4 Ключі й доступ

`deploy.ps1` типово використовує `~/.ssh/discount_bot_deploy` (той самий ключ,
що й для discount-бота — він уже в `authorized_keys`). Для окремого ключа:

```powershell
ssh-keygen -t ed25519 -f "$env:USERPROFILE\.ssh\coupon_bot_server" -C "coupon-bot-server"
type "$env:USERPROFILE\.ssh\coupon_bot_server.pub" | ssh green128@192.168.0.103 "cat >> ~/.ssh/authorized_keys"
.\deploy\deploy.ps1 -KeyPath "$env:USERPROFILE\.ssh\coupon_bot_server"
```

## 11. Варіант без root: Docker 🐳

Коли це доречно: на сервері є Docker і користувач у групі `docker`, але **немає
пароля sudo** (типово для керованих VPS, де дають лише непривілейований акаунт).
`docker compose` дає те саме, що й systemd — автозапуск після перезавантаження,
перезапуск при падінні, логи, — але без `/etc/systemd/system` і без root.

Обидва варіанти використовують той самий код, той самий `.env` і той самий
SQLite; перемикатися між ними можна в будь-який момент.

### 11.1 Файли

| Файл | Що робить |
| --- | --- |
| `Dockerfile` | `python:3.12-slim` → `pip install -r requirements.txt` → non-root користувач (UID/GID = хостові, build-arg `APP_UID`/`APP_GID`) → `CMD python main.py`; `HEALTHCHECK` робить `getMe` |
| `docker-compose.yml` | образ + контейнер: `env_file: .env`, том `./data:/app/data`, `restart: unless-stopped`, логи `json-file` 3×10 МБ, `no-new-privileges`, `mem_limit: 512m`, `cpus: 1.0` |
| `.dockerignore` | `.env`, `*.db`, `.git`, `.venv`, кеші й тимчасові файли — у образ **не** потрапляють |
| `deploy/docker-deploy.sh` | розпакування tar → `.env` (якщо немає) → `docker compose build` → 4 самоперевірки в контейнері → запуск; `RESET_DB=1` — з чистою базою |

### 11.2 Перше встановлення

З Windows (те саме, що й для systemd-варіанту, лише скрипт інший):

```powershell
git archive --format=tar -o coupon-bot.tar HEAD
scp -i "$env:USERPROFILE\.ssh\discount_bot_deploy" coupon-bot.tar green128@192.168.0.103:
ssh  -i "$env:USERPROFILE\.ssh\discount_bot_deploy" green128@192.168.0.103 "mkdir -p ~/coupon-bot; tar -xf ~/coupon-bot.tar -C ~/coupon-bot"
ssh  -i "$env:USERPROFILE\.ssh\discount_bot_deploy" green128@192.168.0.103 "cd ~/coupon-bot && nohup bash deploy/docker-deploy.sh ~/coupon-bot.tar > ~/deploy.log 2>&1 & sleep 5; tail -5 ~/deploy.log"
```

Вручну на сервері — прозоро, крок за кроком:

```bash
cd ~/coupon-bot
cp .env.example .env && chmod 600 .env
nano .env                     # BOT_TOKEN, ADMIN_IDS, ADMITAD_*, VIP_PRICE_*

APP_UID=$(id -u) APP_GID=$(id -g) docker compose build
docker compose up -d
docker compose ps             # STATUS: Up (healthy)
```

Секрети можна не вводити вручну: тримай локально файл `server.env` (він у
`.gitignore`) з потрібними ключами, відправ на сервер і скрипт перенесе
непорожні значення в `.env`:

```powershell
scp -i "$env:USERPROFILE\.ssh\discount_bot_deploy" server.env green128@192.168.0.103:
ssh  -i "$env:USERPROFILE\.ssh\discount_bot_deploy" green128@192.168.0.103 "cd ~/coupon-bot && bash deploy/docker-deploy.sh ~/coupon-bot.tar"
# або інший файл: ENV_SRC=~/prod.env bash deploy/docker-deploy.sh ~/coupon-bot.tar
```

Самоперевірки всередині образу (інтернет і креденшели не потрібні). Важливо
перевизначити `ADMIN_IDS` і `DATABASE_URL`, щоб тести не читали робочий `.env`
і не писали у робочу базу:

```bash
docker compose run --rm --no-deps \
  -e BOT_TOKEN=123456789:SELFTEST-0000000000000000000000000 -e ADMIN_IDS=11111 \
  -e DATABASE_URL=sqlite+aiosqlite:///./_selftest.db \
  bot python check_db.py       # так само check_services.py / check_ui.py / check_admin.py
```

### 11.3 Щоденні команди

```bash
cd ~/coupon-bot
docker compose ps                              # стан + healthy
docker compose logs -f --tail=100              # логи
docker compose restart                         # після правки .env
docker compose stop ; docker compose up -d     # зупинка / старт
docker compose down                            # видалити контейнер (дані в ./data лишаються)
docker compose exec bot ls -l /app/data        # що всередині тому
```

### 11.4 Оновлення

```powershell
# з Windows: той самий цикл archive → scp → скрипт
git archive --format=tar -o coupon-bot.tar HEAD
scp -i "$env:USERPROFILE\.ssh\discount_bot_deploy" coupon-bot.tar green128@192.168.0.103:
ssh  -i "$env:USERPROFILE\.ssh\discount_bot_deploy" green128@192.168.0.103 "cd ~/coupon-bot && bash deploy/docker-deploy.sh ~/coupon-bot.tar"
```

Образ перебудовується швидко: шар `pip install` кешується, поки не зміниться
`requirements.txt`. `RESET_DB=1 bash deploy/docker-deploy.sh ~/coupon-bot.tar`
— оновлення з чистою базою (купони підтягнуться з Admitad повторно).

### 11.5 Особливості, про які варто знати

- **Секрети не в образі.** `.env` виключено в `.dockerignore`; значення
  потрапляють лише через `env_file` під час запуску. Образ можна викладати в
  registry без ризику витоків.
- **БД у томі.** `DATABASE_URL` у `docker-compose.yml` завжди
  `sqlite+aiosqlite:////app/data/coupon_bot.db`, тому файл живе в `./data` і
  переживає `down`, перебудову й оновлення коду. Бекап — копія цього файлу.
- **UID/GID контейнера = UID/GID хоста** (build-arg), через що том записуваний
  без `chmod`. Якщо змінюєте користувача — перездійте образ з потрібними
  `APP_UID`/`APP_GID`.
- **`healthcheck` = `getMe`.** `Up (healthy)` означає, що `BOT_TOKEN` валідний і
  до `api.telegram.org` є доступ; `unhealthy` — одразу видно проблему в
  `docker compose ps`.
- **Бот не стартує з пустим `BOT_TOKEN`:** `docker-deploy.sh` збереже образ і
  результати перевірок, але запуск відкладе й напише, що саме доповнити в `.env`.
- **Обмеження ресурсів** (`512 МБ`, `1 CPU`) — лише захист від витоків: реально
  бот із SQLite використовує ~120 МБ.

### 11.6 Що обрати: systemd чи Docker

| | systemd (розділи 2–4, 10) | Docker (цей розділ) |
| --- | --- | --- |
| Потрібен root/sudo | так | ні (група `docker`) |
| Ізоляція залежностей | venv у `/opt/coupon-bot` | образ, без впливу на систему |
| Логи | `journalctl -u coupon-bot` | `docker compose logs` |
| Автозапуск | `systemctl enable --now` | `restart: unless-stopped` |
| Оновлення | `deploy.ps1` → `coupon-bot-update` | `docker-deploy.sh` (або `docker compose build && up -d`) |
| Дані | `/opt/coupon-bot/coupon_bot.db` | `~/coupon-bot/data/coupon_bot.db` |
| Перехід на PostgreSQL | змінити `DATABASE_URL` | + сервіс `postgres` у compose |


