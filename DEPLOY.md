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

### 10.4 Ключі й доступ

`deploy.ps1` типово використовує `~/.ssh/discount_bot_deploy` (той самий ключ,
що й для discount-бота — він уже в `authorized_keys`). Для окремого ключа:

```powershell
ssh-keygen -t ed25519 -f "$env:USERPROFILE\.ssh\coupon_bot_server" -C "coupon-bot-server"
type "$env:USERPROFILE\.ssh\coupon_bot_server.pub" | ssh green128@192.168.0.103 "cat >> ~/.ssh/authorized_keys"
.\deploy\deploy.ps1 -KeyPath "$env:USERPROFILE\.ssh\coupon_bot_server"
```


