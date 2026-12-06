"""Спільні допоміжні функції хендлерів.

Тут живе те, що потрібне і користувацьким, і VIP/платіжним, і адмін-хендлерам:

* :func:`load_user` — бере ``from_user`` із події, реєструє юзера в БД і
  актуалізує його VIP-статус (прострочений VIP знімається одразу, не чекаючи
  планувальника);
* :func:`escape_html` — екранування зовнішнього тексту (назви брендів приходять
  з Admitad API), бо всі повідомлення надсилаються у ``HTML``;
* :func:`edit_or_answer` — безпечне редагування повідомлення під inline-кнопкою;
* :func:`counters` — короткі лічильники для текстів меню.

Хендлерам не потрібна DI-мідлвар: кожна функція відкриває коротку сесію БД
через :func:`database.session.session_scope`.
"""

from __future__ import annotations

import html
import logging
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message
from sqlalchemy.ext.asyncio import AsyncSession

from config import Settings, get_settings
from database.models import User
from database.requests import (
    count_coupons,
    get_or_register_user,
    list_categories,
    refresh_vip_status,
)
from database.session import session_scope

logger = logging.getLogger(__name__)

__all__ = [
    "actor_from_event",
    "answer_html",
    "counters",
    "days_left",
    "edit_or_answer",
    "escape_html",
    "format_date",
    "load_user",
    "timezone_of",
]


# --------------------------------------------------------------------------- #
#  Рядки та дати
# --------------------------------------------------------------------------- #

def escape_html(value: Any) -> str:
    """HTML-екранування зовнішнього тексту (назви брендів приходять з API)."""
    return html.escape(str(value or ""), quote=True)


def timezone_of(settings: Settings | None = None) -> ZoneInfo:
    """Таймзона з налаштувань; якщо вона некоректна — UTC."""
    config = settings or get_settings()
    try:
        return ZoneInfo(config.TIMEZONE)
    except (ZoneInfoNotFoundError, ValueError):
        logger.warning("Некоректна TIMEZONE=%r, використовуюмо UTC", config.TIMEZONE)
        return ZoneInfo("UTC")


def format_date(moment: datetime | None, settings: Settings | None = None) -> str:
    """Дата у локальному поясі бота: ``31.12.2026``; ``None`` — «без обмежень»."""
    if moment is None:
        return "без обмежень"
    return moment.astimezone(timezone_of(settings)).strftime("%d.%m.%Y")


def days_left(moment: datetime) -> int:
    """Ціла кількість днів, що залишилися до моменту (не менше за 0)."""
    delta = moment - datetime.now(tz=moment.tzinfo)
    return max(int(delta.total_seconds() // 86400), 0)


# --------------------------------------------------------------------------- #
#  Користувач
# --------------------------------------------------------------------------- #

def actor_from_event(event: Message | CallbackQuery) -> tuple[int, str | None, str | None]:
    """``(tg_id, username, full_name)`` з повідомлення чи callback-події."""
    user = event.from_user
    if user is None:  # страховка: у приватних чатах from_user завжди є
        return 0, None, None
    full_name = " ".join(part for part in (user.first_name, user.last_name) if part).strip()
    return int(user.id), user.username, full_name or None


async def load_user(event: Message | CallbackQuery) -> tuple[User, bool]:
    """Реєструє/оновлює юзера та перевіряє актуальність його VIP-статусу."""
    tg_id, username, full_name = actor_from_event(event)
    async with session_scope() as session:
        user, is_new = await get_or_register_user(session, tg_id, username, full_name)
        user = await refresh_vip_status(session, user)
    return user, is_new


# --------------------------------------------------------------------------- #
#  Надсилання/редагування повідомлень
# --------------------------------------------------------------------------- #

async def answer_html(message: Message, text: str, markup: Any = None) -> Message:
    """Відповідь на повідомлення завжди у HTML."""
    return await message.answer(text, reply_markup=markup, parse_mode=ParseMode.HTML)


async def edit_or_answer(
    callback: CallbackQuery,
    text: str,
    markup: InlineKeyboardMarkup | None,
) -> bool:
    """Редагує повідомлення під кнопкою; якщо не виходить — показує alert.

    ``TelegramBadRequest("message is not modified")`` — нормальна ситуація, коли
    користувач двічі натиснув ту саму кнопку: нічого не робимо.
    """
    target = callback.message
    if target is None:
        await callback.answer(text=text[:190], show_alert=True)
        return False
    try:
        await target.edit_text(text, reply_markup=markup, parse_mode=ParseMode.HTML)
        return True
    except TelegramBadRequest as exc:
        if "not modified" in str(exc).lower():
            return False
        logger.warning("Не вдалося редагувати повідомлення: %s", exc)
        await callback.answer(text=text[:190], show_alert=True)
        return False


# --------------------------------------------------------------------------- #
#  Лічильники для текстів
# --------------------------------------------------------------------------- #

async def counters(session: AsyncSession) -> tuple[int, int, int, int]:
    """``(усі активні, VIP-ексклюзивні, звичайні, категорії)``."""
    total = await count_coupons(session, allow_vip=True)
    vip_total = await count_coupons(session, vip_only=True, allow_vip=True)
    common_total = await count_coupons(session, allow_vip=False)
    categories = await list_categories(session, limit=500)
    return total, vip_total, common_total, len(categories)
