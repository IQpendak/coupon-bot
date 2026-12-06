"""Скрипт самотестування шару бази даних (крок 1 проєкту).

Запуск::

    python check_db.py

Скрипт створює окрему файлову БД ``_selftest.db`` (не чіпає бойову), піднімає
схему та проганяє всі основні CRUD-операції з ``database/requests.py``:
реєстрацію юзерів, VIP-логіку, upsert купонів із "сирої" відповіді Admitad,
пошук, платежі та адмін-статистику. Код виходу 0 — якщо всі перевірки пройшли.
"""

from __future__ import annotations

import asyncio
import os
import sys
from datetime import timedelta
from typing import Any


def _ensure_env_for_selftest() -> None:
    """Мінімальні змінні оточення, щоб прогнати перевірку без реального .env."""
    # BOT_ENV_FILE=/dev/null — config не читає робочий .env: його значення
    # (напр. неповні ADMITAD_*) не повинні ламати самоперевірку.
    os.environ.setdefault("BOT_ENV_FILE", os.devnull)
    os.environ.setdefault("BOT_TOKEN", "123456789:SELFTEST-0000000000000000000000000")
    os.environ.setdefault("ADMIN_IDS", "11111,22222")
    os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///./_selftest.db")


_ensure_env_for_selftest()

from config import get_settings  # noqa: E402
from database import dispose_engine, init_db, session_scope  # noqa: E402
from database.models import Coupon, VipPlan, utcnow  # noqa: E402
from database.requests import (  # noqa: E402
    count_coupons,
    count_payments,
    count_users,
    count_vip_users,
    create_payment,
    deactivate_expired_coupons,
    deactivate_expired_vip,
    delete_expired_coupons,
    get_admin_stats,
    get_coupon_by_admitad_id,
    get_or_register_user,
    get_random_coupon,
    get_user_by_tg_id,
    grant_vip,
    list_brands,
    list_categories,
    list_user_payments,
    refresh_vip_status,
    revoke_vip,
    search_coupons,
    set_coupon_active,
    set_vip,
    sum_stars,
    update_coupon,
    upsert_coupons,
)

FAILURES: list[str] = []

# Windows-консоль працює у кодовій сторінці CP866/CP1251, тому примусово
# переводимо stdout у UTF-8 — інакше кирилиця виводиться "кракозябрами".
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")


def check(condition: bool, label: str) -> None:
    """Фіксує результат перевірки та виводить його в консоль."""
    if condition:
        print(f"  [OK]   {label}")
    else:
        FAILURES.append(label)
        print(f"  [FAIL] {label}")


# --------------------------------------------------------------- вхідні дані
RAW_COUPONS: list[dict[str, Any]] = [
    {
        "id": 10001,
        "brand_name": "Rozetka",
        "category_name": "Electronics",
        "name": "Знижка 10% на всю електроніку",
        "description": "Промокод діє на все, крім smartphones",
        "code": "ROZETKA10",
        "discount": "10%",
        "url": "https://rozetka.com.ua/ua/promo/rozetka10/",
        "date_end": "2099-12-31 23:59:59",
    },
    {
        "id": 10002,
        "brand_name": "Модниця",  # кирилиця — перевіряємо регістронезалежний пошук
        "category_name": "Одяг",
        "name": "Знижка 25% на нову колекцію",
        "coupon_code": "MODNYTSIA25",
        "url": "https://modnytsia.ua/",
        "date_end": 4102444800,  # unix-timestamp (2100 рік)
    },
    {
        "id": 10003,
        "brand_name": "AliExpress",
        "category_name": "Electronics",
        "name": "Ексклюзив для VIP: -$5",
        "code": "VIP5USD",
        "url": "https://aliexpress.com/",
        "date_end": "2099-01-01",
        "is_vip": "1",
    },
    {
        # "сміттєвий" запис: без посилання — має бути пропущений
        "id": 10004,
        "brand_name": "Broken",
        "name": "Купон без посилання",
        "code": "BROKEN",
    },
]


def _reset_selftest_database() -> None:
    """Видаляє файл тестової БД, щоб перевірка завжди починалася з чистої."""
    path = get_settings().DATABASE_URL.split(":///")[-1]
    for suffix in ("", "-shm", "-wal"):
        try:
            os.remove(path + suffix)
        except FileNotFoundError:
            pass


async def main() -> int:
    settings = get_settings()
    print("=" * 74)
    print("Самоперевірка шару БД: SQLAlchemy 2.0 async + aiosqlite")
    print("=" * 74)
    print(f"BOT_TOKEN      : {settings.bot_token_masked}")
    print(f"ADMIN_IDS      : {sorted(settings.admin_ids)}")
    print(f"DATABASE_URL   : {settings.DATABASE_URL}")
    print(f"VIP tariffs    : 1m={settings.VIP_PRICE_1M}XTR/{settings.VIP_DAYS_1M}д, "
          f"3m={settings.VIP_PRICE_3M}XTR/{settings.VIP_DAYS_3M}д, "
          f"forever={settings.VIP_PRICE_FOREVER}XTR")
    check(settings.is_admin(11111) and not settings.is_admin(999), "is_admin() розпізнає адмінів")
    check(settings.resolve_plan("vip_3m") is VipPlan.THREE_MONTHS, "resolve_plan('vip_3m')")

    await init_db()
    now = utcnow()

    async with session_scope() as session:
        print("\n[1] Юзери")
        user, created = await get_or_register_user(session, 777001, "cool_user", "Іван Петренко")
        check(created and user.id is not None, "реєстрація нового юзера")
        same_user, created_again = await get_or_register_user(session, 777001, "cool_user2", "Іван П.")
        check(not created_again and same_user.id == user.id, "повторна реєстрація => існуючий юзер")
        check(same_user.username == "cool_user2", "оновлення username")
        check(await count_users(session) == 1, "count_users() == 1")
        loaded = await get_user_by_tg_id(session, 777001)
        check(loaded is not None and loaded.display_name.startswith("Іван"),
              "get_user_by_tg_id + display_name")

        print("\n[2] VIP-підписка")
        await grant_vip(session, user, VipPlan.ONE_MONTH, now=now)
        expected_expiry = now + timedelta(days=settings.VIP_DAYS_1M)
        check(user.has_active_vip(now), "grant_vip(1m) активує VIP")
        check(user.vip_expires_at is not None
              and abs((user.vip_expires_at - expected_expiry).total_seconds()) < 5,
              "тривалість відповідає VIP_DAYS_1M")
        await grant_vip(session, user, "vip_1m", now=now)
        check(user.vip_expires_at is not None and user.vip_expires_at > expected_expiry,
              "повторне продлення накопичується")
        await grant_vip(session, user, VipPlan.FOREVER, now=now)
        check(user.vip_expires_at is None and user.vip_is_unlimited, "тариф forever => безстроковий VIP")
        check(user.created_at.tzinfo is not None, "дати повертаються timezone-aware")
        expired_user, _ = await get_or_register_user(session, 777002, "expired_user", "Petro Ivanov")
        await set_vip(session, expired_user, now - timedelta(days=1), is_vip=True)
        check(not expired_user.has_active_vip(now), "прострочений VIP не вважається активним")
        await refresh_vip_status(session, expired_user, now=now)
        check(expired_user.is_vip is False, "refresh_vip_status() знімає прапорець VIP")
        other_user, _ = await get_or_register_user(session, 777003, "other_user", "Ivan Petrov")
        await set_vip(session, other_user, now - timedelta(hours=1), is_vip=True)
        deactivated = await deactivate_expired_vip(session, now=now)
        check(deactivated == 1, f"deactivate_expired_vip() == 1 (фактично {deactivated})")
        check(await count_vip_users(session, now=now) == 1, "count_vip_users() => лише безстроковий")
        await revoke_vip(session, user)
        check(await count_vip_users(session, now=now) == 0, "revoke_vip() знімає VIP")
        await grant_vip(session, user, VipPlan.FOREVER, now=now)

        print("\n[3] Купони: upsert із відповіді Admitad")
        first_sync = await upsert_coupons(session, RAW_COUPONS, now=now)
        check(first_sync.inserted == 3 and first_sync.skipped == 1,
              f"перша синхронізація: {first_sync.summary()}")
        second_sync = await upsert_coupons(session, RAW_COUPONS, now=now)
        check(second_sync.inserted == 0 and second_sync.updated == 3,
              f"друга синхронізація: {second_sync.summary()}")
        stored = await get_coupon_by_admitad_id(session, "10002")
        check(stored is not None and stored.promocode == "MODNYTSIA25", "поля-альтернативи (coupon_code)")
        check(stored is not None and stored.date_end is not None and stored.date_end.year == 2100,
              "unix-timestamp у date_end розібрано")

        print("\n[4] Пошук і фільтри")
        cyrillic = await search_coupons(session, text="модниця")
        check(len(cyrillic) == 1 and cyrillic[0].brand_name == "Модниця",
              "пошук кирилицею без урахування регістру")
        check(len(await search_coupons(session, text="rozetka10")) == 1, "пошук за промокодом")
        check(len(await search_coupons(session, allow_vip=False)) == 2,
              "звичайний юзер не бачить VIP-ексклюзиви")
        vip_only = await search_coupons(session, vip_only=True)
        check(len(vip_only) == 1 and vip_only[0].is_vip, "вибірка лише VIP-купонів")
        check(len(await search_coupons(session, category="elec")) == 2, "пошук за категорією")
        check(await count_coupons(session) == 3, "count_coupons() == 3")
        random_coupon = await get_random_coupon(session, user_is_vip=False)
        check(random_coupon is not None and not random_coupon.is_vip, "get_random_coupon()")
        brands = await list_brands(session)
        categories = await list_categories(session)
        check(len(brands) == 3 and len(categories) == 2,
              f"list_brands / list_categories: {brands} | {categories}")

        print("\n[5] Модерація та прострочені купони")
        edited = await update_coupon(session, int(stored.id), is_active=False, discount="30%")
        check(edited is not None and edited.is_active is False and edited.discount == "30%",
              "update_coupon() редагує дозволені поля")
        check(await count_coupons(session) == 2, "прихований купон не потрапляє у видачу")
        await set_coupon_active(session, int(stored.id), True)
        check(await count_coupons(session) == 3, "set_coupon_active() повертає купон")

        stale = Coupon(
            admitad_id="99999",
            brand_name="ExpiredShop",
            title="Минулорічна акція",
            promocode="OLD",
            goto_link="https://example.com/old",
            date_end=now - timedelta(days=2),
            is_vip=False,
            is_active=True,
        )
        session.add(stale)
        await session.commit()
        check(await count_coupons(session) == 3, "прострочений купон прихований за замовчуванням")
        check(await count_coupons(session, include_expired=True) == 4, "include_expired=True")
        check(await deactivate_expired_coupons(session, now=now) == 1, "deactivate_expired_coupons()")
        check(await delete_expired_coupons(session, grace_days=0, now=now) == 1, "delete_expired_coupons()")

        print("\n[6] Платежі у Telegram Stars")
        charge_id = "eqAAAselftest001"
        payment = await create_payment(
            session,
            user_id=user.id,
            amount_stars=settings.VIP_PRICE_1M,
            payload=VipPlan.ONE_MONTH.payload,
            telegram_payment_charge_id=charge_id,
        )
        duplicate = await create_payment(
            session,
            user_id=user.id,
            amount_stars=999999,
            payload=VipPlan.ONE_MONTH.payload,
            telegram_payment_charge_id=charge_id,
        )
        check(payment.id == duplicate.id and duplicate.amount_stars == settings.VIP_PRICE_1M,
              "ідемпотентність create_payment() за charge_id")
        await create_payment(
            session,
            user_id=expired_user.id,
            amount_stars=settings.VIP_PRICE_FOREVER,
            payload=VipPlan.FOREVER.payload,
            telegram_payment_charge_id="eqAAAselftest002",
        )
        check(await count_payments(session) == 2, "count_payments() == 2")
        check(await sum_stars(session) == settings.VIP_PRICE_1M + settings.VIP_PRICE_FOREVER, "sum_stars()")
        check(len(await list_user_payments(session, user.id)) == 1, "list_user_payments()")

        print("\n[7] Адмін-статистика")
        stats = await get_admin_stats(session, now=now, window_days=7)
        for key, value in stats.items():
            if key != "collected_at":
                print(f"    {key:<22} = {value}")
        check(stats["users_total"] == 3 and stats["payments_total"] == 2, "статистика коректна")
        check(stats["vip_active"] == 1 and stats["vip_unlimited"] == 1, "VIP-лічильники коректні")
        check(len(stats["top_brands"]) == 3, "top_brands заповнений")

    await dispose_engine()
    print("\n" + "=" * 74)
    if FAILURES:
        print(f"ПРОВАЛЕНО ПЕРЕВІРОК: {len(FAILURES)}")
        for label in FAILURES:
            print(f"  - {label}")
        return 1
    print("САМОПЕРЕВІРКА ПРОЙШЛА УСПІШНО")
    return 0


if __name__ == "__main__":
    _reset_selftest_database()
    raise SystemExit(asyncio.run(main()))


