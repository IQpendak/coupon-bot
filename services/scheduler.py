"""Фонові задачі бота: синхронізація купонів Admitad та закінчення VIP-підписок.

Дві задачі ``AsyncIOScheduler``:
    1. ``coupon_sync_job`` — кожні ``COUPON_SYNC_INTERVAL_MINUTES`` (180 = 3 год):
       завантаження промокодів з Admitad і оновлення бази даних.
    2. ``vip_expiry_job`` — кожні ``VIP_EXPIRY_CHECK_INTERVAL_MINUTES`` (60 хв):
       юзери з ``vip_expires_at <= now`` отримують повідомлення про закінчення
       підписки, після чого ``is_vip`` вимикається одним запитом.

Фонове завдання ніколи не повинно «кладати» планувальник, тому всі винятки
перехоплюються всередині job-функцій і потрапляють у лог.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime
from typing import Any

from aiogram import Bot
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramRetryAfter,
)
from apscheduler.events import EVENT_JOB_ERROR, EVENT_JOB_MISSED
from apscheduler.schedulers import SchedulerNotRunningError
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.interval import IntervalTrigger

from config import Settings, get_settings
from database.models import User, utcnow
from database.requests import deactivate_expired_vip, list_expired_vip_users
from database.session import session_scope
from services.admitad_api import AdmitadAPIError, SyncReport, run_coupon_sync

logger = logging.getLogger(__name__)

__all__ = [
    "VIP_EXPIRED_MESSAGE",
    "check_vip_expirations",
    "coupon_sync_job",
    "create_scheduler",
    "notify_vip_expired",
    "shutdown_scheduler",
    "start_scheduler",
    "vip_expiry_job",
]

VIP_EXPIRED_MESSAGE = (
    "⛔️ Ваша VIP-підписка завершилася\n\n"
    "Ексклюзивні промокоди та найбільші знижки знову недоступні. "
    "Продовжити підписку чи обрати інший тариф можна командою /vip."
)

# скільки прострочених юзерів обробляємо за один прохід задачі
_VIP_BATCH_SIZE = 500


# --------------------------------------------------------------------------- #
#  Завдання №1 — синхронізація купонів
# --------------------------------------------------------------------------- #

async def coupon_sync_job(settings: Settings | None = None) -> SyncReport | None:
    """Оновлює купони з Admitad. Повертає ``None``, якщо синхронізація не потрібна
    (немає креденшелів) або сталася помилка — планувальник через це не падає.
    """
    config = settings or get_settings()
    try:
        report = await run_coupon_sync(config)
    except AdmitadAPIError as exc:
        logger.error("Синхронізація Admitad завершилася помилкою: %s", exc)
        return None
    except Exception:  # noqa: BLE001 — фонове завдання не має валити scheduler
        logger.exception("Неочікувана помилка під час синхронізації купонів")
        return None

    if report is not None:
        logger.info("Синхронізація купонів завершена: %s", report.summary())
    return report


# --------------------------------------------------------------------------- #
#  Завдання №2 — закінчення VIP-підписок
# --------------------------------------------------------------------------- #

async def notify_vip_expired(bot: Bot, user: User, *, text: str = VIP_EXPIRED_MESSAGE) -> bool:
    """Надсилає повідомлення про закінчення підписки; ``True`` — якщо доставлено."""
    for attempt in (1, 2):
        try:
            await bot.send_message(chat_id=user.tg_id, text=text)
            return True
        except TelegramForbiddenError:
            logger.info("Юзер %s заблокував бота — повідомлення не надіслано", user.tg_id)
            break
        except TelegramRetryAfter as exc:
            logger.warning(
                "Rate limit Telegram (%s с) для юзера %s (спроба %d)",
                exc.retry_after,
                user.tg_id,
                attempt,
            )
            if attempt == 1:
                await asyncio.sleep(min(float(exc.retry_after or 1), 30.0))
                continue
        except (TelegramBadRequest, TelegramAPIError) as exc:
            logger.warning("Не вдалося надіслати повідомлення юзеру %s: %s", user.tg_id, exc)
            break
    return False


async def check_vip_expirations(
    bot: Bot,
    settings: Settings | None = None,
    *,
    now: datetime | None = None,
    batch_size: int = _VIP_BATCH_SIZE,
) -> dict[str, int]:
    """Повідомляє юзерів із простроченим VIP і вимикає їм статус.

    Порядок принциповий: спочатку читаємо прострочених і надсилаємо повідомлення,
    і лише потім одним запитом знімаємо ``is_vip``. Щойно прапорець знятий, юзер
    більше не потрапляє у вибірку — тож повідомлення приходить рівно один раз.
    """
    moment = now or utcnow()
    async with session_scope() as session:
        expired_users = await list_expired_vip_users(session, now=moment, limit=int(batch_size))

    result = {"found": len(expired_users), "notified": 0, "failed": 0, "deactivated": 0}
    if not expired_users:
        logger.debug("Прострочених VIP-підписок немає")
        return result

    for user in expired_users:
        if await notify_vip_expired(bot, user):
            result["notified"] += 1
        else:
            result["failed"] += 1

    async with session_scope() as session:
        result["deactivated"] = await deactivate_expired_vip(session, now=moment)

    logger.info(
        "Перевірка VIP: знайдено=%(found)s повідомлено=%(notified)s "
        "не повідомлено=%(failed)s вимкнено=%(deactivated)s",
        result,
    )
    if result["found"] >= int(batch_size):
        logger.warning(
            "Прострочених VIP не менше за %s — решту обробить наступний запуск",
            result["found"],
        )
    return result


async def vip_expiry_job(bot: Bot, settings: Settings | None = None) -> dict[str, int]:
    """Обгортка для планувальника: перехоплює помилки, щоб задача не зламалась."""
    try:
        return await check_vip_expirations(bot, settings)
    except Exception:  # noqa: BLE001
        logger.exception("Помилка під час перевірки закінчення VIP-підписок")
        return {"found": 0, "notified": 0, "failed": 0, "deactivated": 0}


# --------------------------------------------------------------------------- #
#  Планувальник
# --------------------------------------------------------------------------- #

def _log_job_event(event: Any) -> None:
    """Реакція на помилки та пропущені запуски задач (події APScheduler)."""
    if getattr(event, "exception", None):
        logger.error(
            "Фонове завдання %s завершилося помилкою: %s", event.job_id, event.exception
        )
    elif getattr(event, "code", None) == EVENT_JOB_MISSED:
        logger.warning("Фонове завдання %s пропущено (misfire)", event.job_id)


def create_scheduler(
    bot: Bot,
    settings: Settings | None = None,
    *,
    run_sync_immediately: bool | None = None,
) -> AsyncIOScheduler:
    """Налаштовує ``AsyncIOScheduler``, але не запускає його.

    :param bot: екземпляр ``aiogram.Bot`` для відправки повідомлень.
    :param settings: налаштування; за замовчуванням ``get_settings()``.
    :param run_sync_immediately: запускати першу синхронізацію одразу після
        старту. Якщо ``None`` — використовується ``RUN_COUPON_SYNC_ON_START``.
    """
    config = settings or get_settings()
    should_sync_now = (
        bool(config.RUN_COUPON_SYNC_ON_START)
        if run_sync_immediately is None
        else bool(run_sync_immediately)
    )

    scheduler = AsyncIOScheduler(
        timezone=config.TIMEZONE,
        job_defaults={
            # пропущені запуски (напр. бот був вимкнений) згортати в один
            "coalesce": True,
            # одна й та сама задача не може виконуватися двічі одночасно
            "max_instances": 1,
            # дозволяємо "наздогати" запуск, якщо він запізнився не більше як на 5 хв
            "misfire_grace_time": 300,
        },
    )

    sync_job_kwargs: dict[str, Any] = {
        "id": "admitad_coupon_sync",
        "name": "Синхронізація купонів Admitad",
        "kwargs": {"settings": config},
        "replace_existing": True,
    }
    if should_sync_now:
        # усвідомлений aware-UTC час: APScheduler переведе його у TIMEZONE
        sync_job_kwargs["next_run_time"] = utcnow()

    scheduler.add_job(
        coupon_sync_job,
        trigger=IntervalTrigger(minutes=config.COUPON_SYNC_INTERVAL_MINUTES),
        **sync_job_kwargs,
    )

    scheduler.add_job(
        vip_expiry_job,
        trigger=IntervalTrigger(minutes=config.VIP_EXPIRY_CHECK_INTERVAL_MINUTES),
        kwargs={"bot": bot, "settings": config},
        id="vip_expiry_check",
        name="Перевірка закінчення VIP-підписок",
        replace_existing=True,
    )

    scheduler.add_listener(_log_job_event, EVENT_JOB_ERROR | EVENT_JOB_MISSED)
    return scheduler


def start_scheduler(
    bot: Bot,
    settings: Settings | None = None,
    *,
    run_sync_immediately: bool | None = None,
) -> AsyncIOScheduler:
    """Створює та запускає планувальник. Викликати після старту бота."""
    scheduler = create_scheduler(bot, settings, run_sync_immediately=run_sync_immediately)
    scheduler.start()
    config = settings or get_settings()
    logger.info(
        "Планувальник запущено (tz=%s): купони %s хв, VIP %s хв",
        config.TIMEZONE,
        config.COUPON_SYNC_INTERVAL_MINUTES,
        config.VIP_EXPIRY_CHECK_INTERVAL_MINUTES,
    )
    for job in scheduler.get_jobs():
        logger.info("  • %-22s наступний запуск: %s", job.id, job.next_run_time)
    return scheduler


async def shutdown_scheduler(
    scheduler: AsyncIOScheduler | None,
    *,
    wait: bool = False,
    timeout: float = 5.0,
) -> None:
    """Коректно зупиняє планувальник із головного event loop.

    У APScheduler 3.11 ``AsyncIOScheduler.shutdown()`` лише ставить у чергу
    ``call_soon_threadsafe`` реальну зупинку, тому прапорець ``running``
    скидається лише на наступному витку event loop — чекаємо цього, але не
    довше за ``timeout`` секунд.
    """
    if scheduler is None:
        return

    try:
        scheduler.shutdown(wait=wait)
    except SchedulerNotRunningError:
        logger.debug("Планувальник уже зупинено")
        return

    deadline = time.monotonic() + max(float(timeout), 0.0)
    while scheduler.running and time.monotonic() < deadline:
        await asyncio.sleep(0.01)

    if scheduler.running:
        logger.warning("Планувальник не зупинився за %.1f с", timeout)
    else:
        logger.info("Планувальник зупинено")
