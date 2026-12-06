"""Адмін-панель: статистика, ручна синхронізація Admitad та масова розсилка.

Доступ
    Всі хендлери цього роутера закриті root-фільтром :class:`IsAdmin`
    (``router.message.filter(...)`` / ``router.callback_query.filter(...)``),
    який звіряє ``from_user.id`` з ``ADMIN_IDS`` із ``config.py``. Події звичайних
    користувачів до хендлерів не доходять взагалі, тому панель навіть не «світить»
    текстом відмови — таке оновлення обробить ``user_router``.

Команди та кнопки
    * ``/admin`` (або ``/stats``, ``/dashboard``) — зведена статистика БД +
      inline-кнопки «📊 Статистика», «🔄 Оновити базу Admitad зараз»,
      «📢 Зробити розсилку»;
    * ``/sync`` — те саме, що кнопка синхронізації;
    * ``/broadcast`` — те саме, що кнопка розсилки;
    * ``/cancel`` або inline-кнопка «❌ Скасувати» — вихід з FSM розсилки.

Розсилка
    Адмін надсилає текст або фото (з підписом) — вміст копіюється всім
    зареєстрованим юзерам через ``copyMessage``, тому форматування та вкладення
    зберігаються без повторного вивантаження файлів. Обробляються блокування бота
    (``TelegramForbiddenError``), флуд-контроль Telegram (``TelegramRetryAfter`` —
    пауза й один повтор) та решта помилок. Прогрес редагується у повідомленні
    адміна, наприкінці — підсумок.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from aiogram import Bot, F, Router
from aiogram.dispatcher.event.bases import UNHANDLED
from aiogram.enums import ParseMode
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramRetryAfter,
)
from aiogram.filters import BaseFilter, Command
from aiogram.filters.callback_data import CallbackData
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from config import Settings, get_settings
from database.models import utcnow
from database.requests import count_coupons, count_users, get_admin_stats, list_users
from database.session import session_scope
from handlers.common import edit_or_answer, escape_html, format_date
from keyboards.builders import clip
from services.admitad_api import AdmitadAPIError, SyncReport, run_coupon_sync

logger = logging.getLogger(__name__)

router = Router(name="admin")

__all__ = [
    "ACTION_BROADCAST",
    "ACTION_CANCEL",
    "ACTION_PANEL",
    "ACTION_STATS",
    "ACTION_SYNC",
    "ADMIN_ACTIONS",
    "AdminBroadcastStates",
    "AdminCB",
    "BTN_ADMIN_BROADCAST",
    "BTN_ADMIN_CANCEL",
    "BTN_ADMIN_PANEL",
    "BTN_ADMIN_STATS",
    "BTN_ADMIN_SYNC",
    "BroadcastResult",
    "IsAdmin",
    "admin_panel_keyboard",
    "broadcast_message",
    "broadcast_prompt_keyboard",
    "broadcast_prompt_text",
    "broadcast_result_text",
    "broadcast_started_text",
    "handle_admin_cancel",
    "handle_admin_panel",
    "handle_broadcast_command",
    "handle_broadcast_content",
    "handle_manual_sync_command",
    "handle_unsupported_broadcast_content",
    "on_admin_callback",
    "perform_coupon_sync",
    "router",
    "stats_text",
    "sync_report_text",
]

# --------------------------------------------------------------------------- #
#  Мітки кнопок адмін-панелі
# --------------------------------------------------------------------------- #

BTN_ADMIN_PANEL = "🛠 Адмін-панель"
BTN_ADMIN_STATS = "📊 Статистика"
BTN_ADMIN_SYNC = "🔄 Оновити базу Admitad зараз"
BTN_ADMIN_BROADCAST = "📢 Зробити розсилку"
BTN_ADMIN_CANCEL = "❌ Скасувати"

#: дозволені дії inline-кнопки адмін-панелі
ACTION_PANEL = "panel"
ACTION_STATS = "stats"
ACTION_SYNC = "sync"
ACTION_BROADCAST = "broadcast"
ACTION_CANCEL = "cancel"
ADMIN_ACTIONS: frozenset[str] = frozenset(
    {ACTION_PANEL, ACTION_STATS, ACTION_SYNC, ACTION_BROADCAST, ACTION_CANCEL}
)

# --------------------------------------------------------------------------- #
#  Параметри розсилки
# --------------------------------------------------------------------------- #

#: пауза між окремими повідомленнями, щоб не впиратися в ліміти Bot API
BROADCAST_DELAY_SECONDS = 0.05
#: скільки юзерів вибіркою читаємо з БД за один запит
BROADCAST_BATCH_SIZE = 200
#: як часто оновлювати повідомлення з прогресом
BROADCAST_PROGRESS_EVERY = 25
#: максимальна пауза у відповідь на TelegramRetryAfter
BROADCAST_MAX_WAIT_SECONDS = 30.0
#: який вміст адміна вважаємо валідним для розсилки
BROADCAST_CONTENT_TYPES: frozenset[str] = frozenset({"text", "photo"})

#: результат доставки одного повідомлення
OUTCOME_SENT = "sent"
OUTCOME_BLOCKED = "blocked"
OUTCOME_FAILED = "failed"


class AdminCB(CallbackData, prefix="adm"):
    """Дія адмін-панелі: ``adm:action=stats`` (16 байт — значно менше 64)."""

    action: str


class IsAdmin(BaseFilter):
    """Пропускає подію, лише якщо її автор — адміністратор з ``ADMIN_IDS``."""

    async def __call__(self, event: Message | CallbackQuery) -> bool:
        user = event.from_user
        if user is None:  # у приватних чатах автора завжди видно
            return False
        return get_settings().is_admin(user.id)


# Root-фільтри: до хендлерів роутера долітають лише події адміністраторів.
router.message.filter(IsAdmin())
router.callback_query.filter(IsAdmin())


class AdminBroadcastStates(StatesGroup):
    """FSM розсилки: ``awaiting_content`` — чекаємо повідомлення від адміна."""

    awaiting_content = State()


@dataclass(slots=True)
class BroadcastResult:
    """Підсумок масової розсилки."""

    total: int = 0
    sent: int = 0
    blocked: int = 0
    failed: int = 0
    started_at: datetime | None = None
    finished_at: datetime | None = None

    def record(self, outcome: str) -> None:
        """Оновлює лічильник за результатом одного повідомлення."""
        self.total += 1
        if outcome == OUTCOME_SENT:
            self.sent += 1
        elif outcome == OUTCOME_BLOCKED:
            self.blocked += 1
        else:
            self.failed += 1

    @property
    def duration_seconds(self) -> float:
        """Скільки секунд тривала розсилка."""
        if self.started_at is None or self.finished_at is None:
            return 0.0
        return (self.finished_at - self.started_at).total_seconds()

    def summary(self) -> str:
        """Короткий рядок для лога."""
        return (
            f"total={self.total} sent={self.sent} blocked={self.blocked} "
            f"failed={self.failed} {self.duration_seconds:.1f}s"
        )


# --------------------------------------------------------------------------- #
#  Клавіатури адмін-панелі
# --------------------------------------------------------------------------- #

def _admin_button(text: str, action: str) -> InlineKeyboardButton:
    """Inline-кнопка адмін-панелі з коротким ``callback_data``."""
    return InlineKeyboardButton(text=text, callback_data=AdminCB(action=action).pack())


def admin_panel_keyboard() -> InlineKeyboardMarkup:
    """Головна inline-клавіатура: панель, статистика, синхронізація, розсилка."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=BTN_ADMIN_PANEL,
                    callback_data=AdminCB(action=ACTION_PANEL).pack(),
                )
            ],
            [_admin_button(BTN_ADMIN_STATS, ACTION_STATS)],
            [_admin_button(BTN_ADMIN_SYNC, ACTION_SYNC)],
            [_admin_button(BTN_ADMIN_BROADCAST, ACTION_BROADCAST)],
        ]
    )


def broadcast_prompt_keyboard() -> InlineKeyboardMarkup:
    """Клавіатура під час очікування тексту розсилки."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [_admin_button(BTN_ADMIN_CANCEL, ACTION_CANCEL)],
            [_admin_button(BTN_ADMIN_PANEL, ACTION_PANEL)],
        ]
    )


# --------------------------------------------------------------------------- #
#  Тексти: статистика, звіт синхронізації
# --------------------------------------------------------------------------- #

def _number(value: Any) -> str:
    """Ціле число з «розрядниками» (вузький пробіл) для читабельності."""
    try:
        number = int(value)
    except (TypeError, ValueError):
        return str(value)
    return f"{number:,}".replace(",", "\u2009")


def _int_key(stats: dict[str, Any], *keys: str) -> int:
    """Перше ціле серед ключів (у статистиці ключі залежать від вікна: ``stars_7d``)."""
    for key in keys:
        value = stats.get(key)
        if isinstance(value, int):
            return value
    return 0


def stats_text(stats: dict[str, Any], settings: Settings | None = None) -> str:
    """Форматує словник :func:`database.requests.get_admin_stats` у повідомлення."""
    window = int(stats.get("window_days") or 7)
    brands = stats.get("top_brands") or []
    brand_lines = "".join(
        f"\n    • <b>{escape_html(brand)}</b> — {count}"
        for brand, count in brands[:5]
        if brand and isinstance(count, int)
    )
    collected_at = stats.get("collected_at")
    stamp = format_date(collected_at, settings) if isinstance(collected_at, datetime) else "—"

    lines = [
        "🛠 <b>Адмін-панель</b>",
        "",
        "👥 <b>Користувачі</b>",
        f"    • всього: <b>{_number(stats.get('users_total'))}</b>",
        f"    • нових за 24 год: {_number(stats.get('users_new_24h'))}",
        f"    • нових за {window} дн.: {_number(_int_key(stats, f'users_new_{window}d'))}",
        "",
        "👑 <b>VIP-підписка</b>",
        f"    • активних: <b>{_number(stats.get('vip_active'))}</b>",
        f"    • безстрокових: {_number(stats.get('vip_unlimited'))}",
        f"    • оформлювали колись: {_number(stats.get('vip_all_time'))}",
        f"    • прострочених: {_number(stats.get('vip_expired'))}",
        "",
        "🎟 <b>Купони</b>",
        f"    • активних: <b>{_number(stats.get('coupons_available'))}</b>",
        f"    • VIP-ексклюзивних: {_number(stats.get('coupons_vip_only'))}",
        f"    • всього в базі: {_number(stats.get('coupons_total'))}",
        f"    • брендів: {_number(stats.get('brands_total'))}",
        f"    • застарілих (ще не прихованих): {_number(stats.get('coupons_stale'))}",
    ]
    if brand_lines:
        lines += ["", "🏆 <b>Топ брендів</b>", brand_lines]
    lines += [
        "",
        "⭐ <b>Доходи (Telegram Stars)</b>",
        f"    • усього зараховано: <b>{_number(stats.get('stars_total'))} ⭐</b>",
        f"    • за {window} дн.: {_number(_int_key(stats, f'stars_{window}d'))} ⭐",
        f"    • платежів: {_number(stats.get('payments_total'))} "
        f"(за {window} дн.: {_number(_int_key(stats, f'payments_{window}d'))})",
        f"    • юзерів, які платили: {_number(stats.get('paying_users'))}",
        "",
        f"🕒 Зріз статистики: {escape_html(stamp)}",
        "",
        "Оберіть дію кнопкою нижче.",
    ]
    return "\n".join(lines)


def sync_report_text(report: SyncReport, *, active_coupons: int | None = None) -> str:
    """Текстове резюме синхронізації купонів з Admitad."""
    lines = [
        "✅ <b>Базу Admitad оновлено</b>",
        "",
        f"📥 Отримано записів з API: <b>{report.fetched}</b> (сторінок: {report.pages})",
        f"🆕 Додано: <b>{report.inserted}</b>     🔄 Оновлено: <b>{report.updated}</b>",
        f"⭐ Позначено VIP: {report.vip_flagged}",
        f"🙈 Приховано: {report.hidden_missing + report.hidden_expired} "
        f"(зникли з API: {report.hidden_missing}, прострочені: {report.hidden_expired})",
        f"🗑 Видалено остарілих: {report.deleted_expired}",
        f"⏭ Відхилено некоректних/прострочених: "
        f"{report.skipped_invalid + report.skipped_expired}",
        f"⏱ Час виконання: {report.duration_seconds:.1f} с",
    ]
    if active_coupons is not None:
        lines += ["", f"🎟 Активних купонів у базі тепер: <b>{active_coupons}</b>"]
    return "\n".join(lines)


async def perform_coupon_sync(settings: Settings | None = None) -> str:
    """Ручний запуск ``fetch_and_sync_coupons()`` і готовий звіт для адміна.

    Помилки API сюди не піднімаються: адмін бачить зрозуміле повідомлення, а бот
    продовжує працювати. Для фонових запусків є
    :func:`services.scheduler.coupon_sync_job`.
    """
    config = settings or get_settings()
    if not config.admitad_is_configured:
        return (
            "⚠️ <b>Синхронізацію не виконано</b>\n\n"
            "У ``.env`` не заповнено ADMITAD_CLIENT_ID / ADMITAD_CLIENT_SECRET / "
            "ADMITAD_WEBSITE_ID. Без них бот працює з тим, що вже є в базі."
        )

    try:
        report = await run_coupon_sync(config)
    except AdmitadAPIError as exc:
        logger.error("Ручна синхронізація Admitad завершилася помилкою: %s", exc)
        return (
            "❌ <b>Помилка Admitad API</b>\n\n"
            f"{escape_html(clip(str(exc), 600))}\n\n"
            "Перевірте креденшели в ``.env`` і доступ до Marketing API."
        )
    except Exception as exc:  # noqa: BLE001 — адмін-панель не повинна падати
        logger.exception("Неочікувана помилка під час ручної синхронізації купонів")
        return (
            "❌ <b>Неочікувана помилка</b>\n\n"
            f"{escape_html(clip(f'{type(exc).__name__}: {exc}', 600))}"
        )

    if report is None:
        return "⚠️ Синхронізацію пропущено: креденшелів Admitad недостатньо."

    async with session_scope() as session:
        active_coupons = await count_coupons(session)
    logger.info("Ручна синхронізація Admitad: %s", report.summary())
    return sync_report_text(report, active_coupons=active_coupons)


# --------------------------------------------------------------------------- #
#  Розсилка: механізм доставки
# --------------------------------------------------------------------------- #

#: розсилка одночасно може йти лише одна (захист від подвійного натискання)
_broadcast_lock = asyncio.Lock()


async def _deliver_as_plain_text(
    bot: Bot,
    source: Message,
    chat_id: int,
    *,
    pause: float,
) -> str:
    """Фолбек, якщо ``copyMessage`` не підійшов: надсилаємо текст без форматування.

    Текст екранується, бо у бота за замовчуванням ``parse_mode=HTML``.
    """
    text = source.text or source.caption
    if not text:
        return OUTCOME_FAILED
    try:
        await bot.send_message(chat_id=chat_id, text=escape_html(text))
    except TelegramForbiddenError:
        logger.info("Юзер %s заблокував бота — фолбек не надіслано", chat_id)
        return OUTCOME_BLOCKED
    except TelegramAPIError as exc:
        logger.warning("Фолбек-повідомлення юзеру %s не надіслано: %s", chat_id, exc)
        return OUTCOME_FAILED
    if pause:
        await asyncio.sleep(pause)
    return OUTCOME_SENT


async def _deliver_to_user(bot: Bot, source: Message, chat_id: int, *, pause: float) -> str:
    """Доставляє одне повідомлення одному юзеру, повертає код результату.

    ``copy_to`` — це ``copyMessage``: зберігаються форматування тексту, фото та
    підпис, а файл не вивантажується повторно (file_id перевикористовується).
    """
    for attempt in (1, 2):
        try:
            await source.copy_to(chat_id=chat_id)
        except TelegramForbiddenError:
            logger.info("Юзер %s заблокував бота", chat_id)
            return OUTCOME_BLOCKED
        except TelegramRetryAfter as exc:
            wait = min(float(exc.retry_after or 1), BROADCAST_MAX_WAIT_SECONDS) + 1.0
            logger.warning(
                "Флуд-контроль Telegram: пауза %.1f с (юзер %s, спроба %d)", wait, chat_id, attempt
            )
            await asyncio.sleep(wait)
            if attempt >= 2:
                return OUTCOME_FAILED
            continue
        except TelegramBadRequest as exc:
            logger.warning("copyMessage не підійшов для юзера %s: %s", chat_id, exc)
            return await _deliver_as_plain_text(bot, source, chat_id, pause=pause)
        except TelegramAPIError as exc:
            logger.warning("Не вдалося надіслати повідомлення юзеру %s: %s", chat_id, exc)
            return OUTCOME_FAILED

        if pause:
            await asyncio.sleep(pause)
        return OUTCOME_SENT

    return OUTCOME_FAILED


async def broadcast_message(
    bot: Bot,
    source: Message,
    *,
    status_message: Message | None = None,
    batch_size: int = BROADCAST_BATCH_SIZE,
    delay: float | None = None,
    progress_every: int = BROADCAST_PROGRESS_EVERY,
) -> BroadcastResult:
    """Копіює ``source`` всім зареєстрованим юзерам із звіт про доставку.

    Юзери читаються сторінками (``list_users``), щоб не тримати в пам'яті всю
    таблицю. Якщо передано ``status_message``, він періодично оновлюється
    текстом прогресу.
    """
    pause = BROADCAST_DELAY_SECONDS if delay is None else float(delay)
    result = BroadcastResult(started_at=utcnow())
    offset = 0

    while True:
        async with session_scope() as session:
            batch = await list_users(session, limit=int(batch_size), offset=offset, newest_first=False)
        if not batch:
            break

        for user in batch:
            result.record(await _deliver_to_user(bot, source, int(user.tg_id), pause=pause))

        offset += len(batch)
        logger.info("Розсилка: оброблено %s юзерів (%s)", offset, result.summary())
        if status_message is not None and progress_every > 0:
            await _report_progress(status_message, result)
        if len(batch) < int(batch_size):
            break

    result.finished_at = utcnow()
    logger.info("Розсилку завершено: %s", result.summary())
    return result


# --------------------------------------------------------------------------- #
#  Розсилка: тексти
# --------------------------------------------------------------------------- #

def broadcast_prompt_text(recipients: int | None = None) -> str:
    """Інструкція для адміна перед відправкою повідомлення."""
    lines = [
        "📢 <b>Розсилка</b>",
        "",
        "Надішліть повідомлення, яке отримають усі користувачі бота:",
        "    • текст (жирний, курсив, посилання — збережуться);",
        "    • фото з підписом.",
        "",
    ]
    if recipients is not None:
        lines.append(f"👥 Отримувачів у базі: <b>{recipients}</b>")
    lines += ["", "⚠️ Розсилку не можна скасувати після надсилання.", "Скасувати — кнопка нижче або /cancel."]
    return "\n".join(lines)


def broadcast_started_text() -> str:
    """Повідомлення на старті розсилки."""
    return "⏳ Розсилку запущено…"


def _progress_text(result: BroadcastResult) -> str:
    """Поточний стан розсилки для повідомлення адміна."""
    return (
        "📢 <b>Розсилка триває</b>\n\n"
        f"✅ Доставлено: <b>{result.sent}</b>\n"
        f"⛔ Заблокували бота: {result.blocked}\n"
        f"❌ Помилок: {result.failed}\n"
        f"⏱ Час: {result.duration_seconds:.0f} с"
    )


async def _report_progress(status_message: Message, result: BroadcastResult) -> None:
    """Оновлює рядок прогресу; помилка редагування не перериває розсилку."""
    try:
        await status_message.edit_text(_progress_text(result), parse_mode=ParseMode.HTML)
    except TelegramBadRequest as exc:
        if "not modified" not in str(exc).lower():
            logger.debug("Не вдалося оновити прогрес розсилки: %s", exc)
    except TelegramAPIError as exc:
        logger.debug("Не вдалося оновити прогрес розсилки: %s", exc)



def broadcast_result_text(result: BroadcastResult, *, total_users: int | None = None) -> str:
    """Фінальний звіт розсилки."""
    lines = [
        "✅ <b>Розсилку завершено</b>",
        "",
        f"📨 Отримувачів у базі: <b>{total_users if total_users is not None else result.total}</b>",
        f"✅ Доставлено: <b>{result.sent}</b>",
        f"⛔ Заблокували бота: {result.blocked}",
        f"❌ Не вдалося: {result.failed}",
        f"⏱ Час: {result.duration_seconds:.1f} с",
    ]
    if result.blocked:
        lines += [
            "",
            "Користувачі, які заблокували бота, не отримають повідомлень, "
            "поки не повернуться до чату.",
        ]
    if result.total == 0:
        lines = ["ℹ️ Немає жодного зареєстрованого користувача — розсилка не виконана."]
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
#  Хендлери: адмін-панель та команди
# --------------------------------------------------------------------------- #

async def _fresh_stats_text() -> str:
    """Свіжий зріз статистики БД, уже відформатований."""
    async with session_scope() as session:
        stats = await get_admin_stats(session)
    return stats_text(stats)


async def _is_awaiting_broadcast(state: FSMContext) -> bool:
    """Чи перебуває адмін у режимі очікування тексту розсилки."""
    return await state.get_state() == AdminBroadcastStates.awaiting_content.state


async def _activate_broadcast_state(state: FSMContext) -> str:
    """Переводить адміна у FSM-стан очікування і готує текст-інструкцію."""
    await state.set_state(AdminBroadcastStates.awaiting_content)
    async with session_scope() as session:
        recipients = await count_users(session)
    return broadcast_prompt_text(recipients)


@router.message(Command("admin", "stats", "dashboard"))
async def handle_admin_panel(message: Message, state: FSMContext) -> None:
    """``/admin`` — статистика БД + inline-кнопки керування."""
    cancelled = await _is_awaiting_broadcast(state)
    if cancelled:
        await state.clear()

    text = await _fresh_stats_text()
    if cancelled:
        text = "✅ Розсилку скасовано.\n\n" + text
    await message.answer(text, reply_markup=admin_panel_keyboard(), parse_mode=ParseMode.HTML)


@router.message(Command("sync"))
async def handle_manual_sync_command(message: Message) -> None:
    """``/sync`` — те саме, що кнопка «🔄 Оновити базу Admitad зараз»."""
    progress = await message.answer(
        "⏳ Завантажую купони з Admitad — зазвичай кілька секунд…"
    )
    report = await perform_coupon_sync()
    try:
        await progress.edit_text(
            report, reply_markup=admin_panel_keyboard(), parse_mode=ParseMode.HTML
        )
    except TelegramBadRequest as exc:
        logger.warning("Не вдалося оновити звіт синхронізації: %s", exc)
        await message.answer(report, reply_markup=admin_panel_keyboard(), parse_mode=ParseMode.HTML)


@router.message(Command("broadcast"))
async def handle_broadcast_command(message: Message, state: FSMContext) -> None:
    """``/broadcast`` — вхід у розсилку з клавіатури."""
    text = await _activate_broadcast_state(state)
    await message.answer(text, reply_markup=broadcast_prompt_keyboard(), parse_mode=ParseMode.HTML)


@router.message(Command("cancel"))
async def handle_admin_cancel(message: Message, state: FSMContext) -> None:
    """``/cancel`` — скасовує режим розсилки.

    Якщо адмін у режимі розсилки — виходимо з нього. Інакше повертаємо
    ``UNHANDLED``, щоб команду обробив ``user_router`` (скасування пошуку):
    поведінка для адміна не відрізняється від звичайного користувача.
    """
    if not await _is_awaiting_broadcast(state):
        return UNHANDLED
    await state.clear()
    await message.answer("✅ Розсилку скасовано.", reply_markup=admin_panel_keyboard())


@router.callback_query(AdminCB.filter())
async def on_admin_callback(
    callback: CallbackQuery,
    callback_data: AdminCB,
    state: FSMContext,
) -> None:
    """Розподіляє дії inline-клавіатури адмін-панелі."""
    action = callback_data.action if callback_data.action in ADMIN_ACTIONS else ACTION_PANEL

    if action == ACTION_STATS:
        await callback.answer("Оновлюю лічильники")
        await edit_or_answer(callback, await _fresh_stats_text(), admin_panel_keyboard())
        return

    if action == ACTION_SYNC:
        await callback.answer("Запускаю синхронізацію — стежте за повідомленням", show_alert=False)
        await edit_or_answer(callback, "⏳ Завантажую купони з Admitad…", None)
        report = await perform_coupon_sync()
        await edit_or_answer(callback, report, admin_panel_keyboard())
        return

    if action == ACTION_BROADCAST:
        await callback.answer("Надішліть текст або фото")
        await edit_or_answer(callback, await _activate_broadcast_state(state), broadcast_prompt_keyboard())
        return

    if action == ACTION_CANCEL:
        was_awaiting = await _is_awaiting_broadcast(state)
        await state.clear()
        await callback.answer("Скасовано" if was_awaiting else "Нічого скасовувати")
        await edit_or_answer(
            callback,
            "✅ Розсилку скасовано." if was_awaiting else "ℹ️ Активної розсилки немає.",
            admin_panel_keyboard(),
        )
        return

    await callback.answer()
    await edit_or_answer(callback, await _fresh_stats_text(), admin_panel_keyboard())


# --------------------------------------------------------------------------- #
#  Хендлери розсилки (FSM)
# --------------------------------------------------------------------------- #

@router.message(
    AdminBroadcastStates.awaiting_content,
    F.content_type.in_(sorted(BROADCAST_CONTENT_TYPES)),
)
async def handle_broadcast_content(message: Message, state: FSMContext, bot: Bot) -> None:
    """Адмін надіслав текст/фото — розсилаємо його всім користувачам.

    Стан знімається <b>до</b> тривалої розсилки: інакше наступне повідомлення
    адміна (наприклад «стоп!») пішло б підписникам як ще одна розсилка.
    """
    if _broadcast_lock.locked():
        await message.answer(
            "⏳ Розсилка вже виконується — зачекайте її завершення.",
            reply_markup=broadcast_prompt_keyboard(),
        )
        return

    async with session_scope() as session:
        total_users = await count_users(session)

    status_message = await message.answer(broadcast_started_text())
    async with _broadcast_lock:
        await state.clear()
        result = await broadcast_message(bot, message, status_message=status_message)

    final_text = broadcast_result_text(result, total_users=total_users)
    try:
        await status_message.edit_text(
            final_text, reply_markup=admin_panel_keyboard(), parse_mode=ParseMode.HTML
        )
    except TelegramBadRequest as exc:
        logger.warning("Не вдалося показати підсумок розсилки: %s", exc)
        await message.answer(final_text, reply_markup=admin_panel_keyboard(), parse_mode=ParseMode.HTML)


@router.message(AdminBroadcastStates.awaiting_content)
async def handle_unsupported_broadcast_content(message: Message) -> None:
    """Інший вміст (стікер, документ, голосове) у режимі розсилки."""
    await message.answer(
        "⚠️ Для розсилки підтримується <b>текст</b> або <b>фото з підписом</b>, "
        f"а не «{escape_html(message.content_type)}».\n\n"
        "Надішліть підходяще повідомлення або скасуйте /cancel.",
        reply_markup=broadcast_prompt_keyboard(),
        parse_mode=ParseMode.HTML,
    )
