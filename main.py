"""Точка входу бота: база даних, ``Bot``, ``Dispatcher`` і фонові задачі.

Порядок старту::

    get_settings()            # валідація .env; без BOT_TOKEN бот не стартує
      -> configure_logging()
      -> create_bot()         # DefaultBotProperties(parse_mode=HTML)
      -> create_dispatcher()  # admin_router -> vip_router -> user_router
      -> start_polling()
             startup: init_db() -> первинна синхронізація Admitad, якщо база
                      порожня -> start_scheduler() -> реєстрація команд
             polling: обробка оновлень
             shutdown: shutdown_scheduler() -> dispose_engine()

Первинна синхронізація виконується синхронно лише на порожній базі й лише коли
заповнені креденшели Admitad. Якщо вона відбулась, планувальник не запускає
свою чергову задачу одразу — інакше купони завантажувалися б двічі.

Запуск: ``python main.py`` (або ``python -m main``). Зупинка — Ctrl+C.
"""

from __future__ import annotations

import asyncio
import logging
import sys
from dataclasses import dataclass, field
from typing import Any

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.dispatcher.router import Router
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramAPIError
from aiogram.types import BotCommand, BotCommandScopeChat
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from pydantic import ValidationError

from config import Settings, get_settings
from database import dispose_engine, init_db
from database.requests import count_coupons
from database.session import session_scope
from handlers import admin_router, user_router, vip_router
from services.admitad_api import SyncReport, run_coupon_sync
from services.scheduler import shutdown_scheduler, start_scheduler

logger = logging.getLogger("coupon_bot.main")

__all__ = [
    "Application",
    "configure_logging",
    "create_bot",
    "create_dispatcher",
    "main",
    "on_shutdown",
    "on_startup",
    "run",
    "sync_coupons_if_empty",
]

#: команди, які бачить звичайний користувач у меню Telegram
USER_COMMANDS: tuple[tuple[str, str], ...] = (
    ("start", "Головне меню бота"),
    ("menu", "Показати головне меню"),
    ("search", "Пошук бренду"),
    ("vip", "Мій VIP-статус і тарифи"),
    ("help", "Довідка"),
)

#: додаткові команди для адміністраторів
ADMIN_COMMANDS: tuple[tuple[str, str], ...] = (
    ("admin", "Адмін-панель"),
    ("stats", "Статистика бота"),
    ("sync", "Оновити купони з Admitad"),
    ("broadcast", "Масова розсилка"),
    ("cancel", "Скасувати активну дію"),
)

#: логи, які без того дуже балакучі
_NOISY_LOGGERS: tuple[str, ...] = (
    "aiogram.event",
    "aiogram.dispatcher",
    "apscheduler.executors.default",
    "apscheduler.scheduler",
    "aiosqlite",
    "asyncio",
)


# --------------------------------------------------------------------------- #
#  Логування
# --------------------------------------------------------------------------- #

def configure_logging(settings: Settings) -> None:
    """Налаштовує кореневий логгер: рівень з ``LOG_LEVEL``, формат з часом."""
    level = getattr(logging, str(settings.LOG_LEVEL).upper(), None)
    if not isinstance(level, int):
        level = logging.INFO

    logging.basicConfig(
        level=level,
        stream=sys.stdout,
        format="%(asctime)s | %(levelname)-8s | %(name)-24s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        force=True,
    )
    # події та запуски задач пишемо тише, але помилки — завжди видно
    for name in _NOISY_LOGGERS:
        logging.getLogger(name).setLevel(max(level, logging.WARNING))
    logging.getLogger("aiogram").setLevel(max(level, logging.INFO))
    logger.info("Рівень логування: %s", logging.getLevelName(level))


# --------------------------------------------------------------------------- #
#  Компоненти застосунку
# --------------------------------------------------------------------------- #

def create_bot(settings: Settings) -> Bot:
    """Створює ``Bot`` із глобальним ``parse_mode=HTML``.

    Усі тексти в проєкті формуються з HTML-тегами та обов'язковим
    ``escape_html()`` для зовнішніх даних (назви брендів з Admitad API).
    """
    return Bot(
        token=settings.BOT_TOKEN,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )


def _detach_router(router: Router) -> None:
    """Від'єднує роутер від попереднього батька.

    Роутери в проєкті — модульні сінглтони (``router = Router()`` у кожному
    хендлері). aiogram забороняє прикріпити роутер двічі, тому перед
    ``include_router`` ми «відстібаємо» його від старого ``Dispatcher``.
    Це робить ``create_dispatcher()`` повторновикористовуваним: кілька
    ``Dispatcher`` в одному процесі (тести, кілька ботів) працюють коректно.
    """
    parent = router.parent_router
    if parent is None:
        return
    try:
        parent.sub_routers.remove(router)
    except ValueError:  # прапор батька вже «зрізали» — лишаємо лише локальний прапорець
        pass
    router._parent_router = None  # noqa: SLF001 - інший спосіб від'єднати не передбачено


def create_dispatcher(settings: Settings) -> Dispatcher:
    """Створює ``Dispatcher`` і підключає роутери у правильному порядку."""
    dispatcher = Dispatcher()
    for child in (admin_router, vip_router, user_router):
        _detach_router(child)
        dispatcher.include_router(child)
    # порядок: admin (обмежено IsAdmin) -> vip (тарифи, інвойси, платежі) -> user (меню, фолбеки)
    # значення доступне всім хендлерам, фільтрам та хукам як workflow_data
    dispatcher["settings"] = settings
    return dispatcher


@dataclass(slots=True)
class Application:
    """Живі об'єкти застосунку, які передаються хукам старту/зупинки."""

    settings: Settings
    bot: Bot
    dispatcher: Dispatcher
    scheduler: AsyncIOScheduler | None = None
    initial_sync: SyncReport | None = field(default=None, repr=False)


async def register_bot_commands(bot: Bot, settings: Settings) -> None:
    """Реєструє меню команд Telegram: загальне та адмінське (per-chat scope)."""
    try:
        await bot.set_my_commands(
            [BotCommand(command=name, description=help_text) for name, help_text in USER_COMMANDS]
        )
        if settings.ADMIN_IDS:
            admin_commands = [
                BotCommand(command=name, description=help_text)
                for name, help_text in ADMIN_COMMANDS
            ]
            for admin_id in settings.ADMIN_IDS:
                await bot.set_my_commands(admin_commands, scope=BotCommandScopeChat(chat_id=admin_id))
    except TelegramAPIError as exc:
        # команди — лише зручність: без них бот працює як раніше
        logger.warning("Не вдалося зареєструвати меню команд: %s", exc)


# --------------------------------------------------------------------------- #
#  Первинна синхронізація купонів
# --------------------------------------------------------------------------- #

async def sync_coupons_if_empty(settings: Settings | None = None) -> SyncReport | None:
    """Завантажує купони з Admitad, якщо в базі немає <b>жодного</b> запису.

    Повертає ``None``, коли синхронізація не потрібна (база вже наповнена) або
    неможлива (немає креденшелів) — в обох випадках з поясненням у логах.
    """
    config = settings or get_settings()

    async with session_scope() as session:
        stored = await count_coupons(session, only_active=False, include_expired=True)
    if stored:
        logger.info("У базі вже є %s купонів — первинне завантаження не потрібне", stored)
        return None

    if not config.admitad_is_configured:
        logger.warning(
            "База порожня, але ADMITAD_* не заповнені: купони з'являться "
            "після налаштування API"
        )
        return None

    logger.info("База порожня — завантажую купони з Admitad (перший запуск)…")
    try:
        report = await run_coupon_sync(config)
    except Exception as exc:  # noqa: BLE001 — старт бота не повинен падати через API
        logger.error("Первинна синхронізація не вдалася: %s: %s", type(exc).__name__, exc)
        return None

    if report is None:
        logger.warning("Admitad не повернув даних — база лишається порожньою")
        return None

    async with session_scope() as session:
        active = await count_coupons(session)
    logger.info("Первинна синхронізація: %s (активних купонів: %s)", report.summary(), active)
    return report


# --------------------------------------------------------------------------- #
#  Хуки старту та зупинки
# --------------------------------------------------------------------------- #

async def on_startup(app: Application, bot: Bot | None = None) -> None:
    """Готує БД, купони та планувальник перед початком polling."""
    settings = app.settings
    active_bot = bot or app.bot

    await init_db()
    logger.info("Таблиці БД готові: %s", settings.DATABASE_URL)

    app.initial_sync = await sync_coupons_if_empty(settings)

    # якщо щойно самі завантажили купони — планувальник не робить це вдруге
    run_now = bool(
        settings.RUN_COUPON_SYNC_ON_START
        and settings.admitad_is_configured
        and app.initial_sync is None
    )
    app.scheduler = start_scheduler(active_bot, settings, run_sync_immediately=run_now)
    await register_bot_commands(active_bot, settings)

    logger.info(
        "Бот готовий: токен=%s, адміністраторів=%s, тарифи VIP=%s",
        settings.bot_token_masked,
        len(settings.ADMIN_IDS),
        settings.vip_prices,
    )


async def on_shutdown(app: Application) -> None:
    """Зупиняє планувальник і закриває пул з'єднань БД."""
    await shutdown_scheduler(app.scheduler)
    app.scheduler = None
    await dispose_engine()
    logger.info("Бот коректно зупинений")


# --------------------------------------------------------------------------- #
#  Запуск
# --------------------------------------------------------------------------- #

async def run(settings: Settings | None = None) -> int:
    """Збирає застосунок і запускає long polling. Повертає код виходу."""
    config = settings or get_settings()
    app = Application(
        settings=config,
        bot=create_bot(config),
        dispatcher=create_dispatcher(config),
    )

    app.dispatcher.startup.register(on_startup)
    app.dispatcher.shutdown.register(on_shutdown)

    try:
        # polling не повинен обробляти «хвіст» оновлень, що накопичився без бота
        await app.bot.delete_webhook(drop_pending_updates=True)
    except TelegramAPIError as exc:
        logger.warning("delete_webhook не вдався (%s) — продовжуємо за polling", exc)

    await app.dispatcher.start_polling(
        app.bot,
        app=app,
        allowed_updates=app.dispatcher.resolve_used_update_types(),
    )
    return 0


def main() -> int:
    """Консольна точка входу: читає ``.env``, запускає бота, ловить Ctrl+C."""
    try:
        settings = get_settings()
    except ValidationError as exc:
        print("❌ Налаштування бота некоректні:", file=sys.stderr)
        for error in exc.errors(include_url=False):
            location = ".".join(str(part) for part in error.get("loc", ())) or "-"
            print(f"   • {location}: {error.get('msg')}", file=sys.stderr)
        print("\nСтворіть .env на основі .env.example і заповніть BOT_TOKEN.", file=sys.stderr)
        return 2

    configure_logging(settings)
    logger.info(
        "Стартуємо: БД=%s, пояс=%s, купони=%s хв, VIP=%s хв",
        settings.DATABASE_URL,
        settings.TIMEZONE,
        settings.COUPON_SYNC_INTERVAL_MINUTES,
        settings.VIP_EXPIRY_CHECK_INTERVAL_MINUTES,
    )

    try:
        return asyncio.run(run(settings))
    except KeyboardInterrupt:
        print("\n👋 Бота зупинено (Ctrl+C)")
        return 0
    except TelegramAPIError as exc:
        logger.error("Помилка Telegram API: %s: %s", type(exc).__name__, exc)
        logger.error("Перевірте BOT_TOKEN у .env та чи не заблоковано бота.")
        return 1
    except Exception:  # noqa: BLE001
        logger.exception("Фатальна помилка застосунку")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
