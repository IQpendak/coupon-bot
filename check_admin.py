"""Самоперевірка адмін-панелі та точки входу (крок 5).

Запуск::

    python check_admin.py

Як і інші перевірки, інтернет не потрібен: ``Bot`` працює з самописною
сесією-«записувачем», яка збирає виклики Bot API і вміє імітувати блокування
бота та флуд-контроль. Скрипт перевіряє:

    1. доступ: ``/admin`` від не-адміна не обробляється адмін-роутером;
    2. ``/admin``: статистика БД (юзери, VIP, купони, Stars) + кнопки;
    3. «🔄 Оновити базу Admitad зараз»: реальний шлях без креденшелів,
       успішний звіт і звіт про помилку API;
    4. «📢 Зробити розсилку»: FSM, копіювання тексту/фото всім юзерам,
       обробка блокування та ``TelegramRetryAfter``, підсумок, скасування;
    5. ``main.py``: ``parse_mode=HTML``, порядок роутерів, первинна
       синхронізація на порожній базі, реєстрація команд.
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
from datetime import timedelta
from typing import Any

os.environ.setdefault("BOT_ENV_FILE", os.devnull)
os.environ.setdefault("BOT_TOKEN", "123456789:SELFTEST-0000000000000000000000000")
os.environ["ADMIN_IDS"] = "11111,22222"
os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///./_selftest_admin.db")

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

_REPORT = open("_admin_report.txt", "w", encoding="utf-8")


class _Tee:
    """Дублює stdout у файл звіту (обгортки іноді не передають stdout)."""

    def __init__(self, stream: Any) -> None:
        self._stream = stream

    def write(self, data: str) -> int:
        _REPORT.write(data)
        _REPORT.flush()
        try:
            self._stream.write(data)
        except Exception:  # noqa: BLE001
            pass
        return len(data)

    def flush(self) -> None:
        _REPORT.flush()
        try:
            self._stream.flush()
        except Exception:  # noqa: BLE001
            pass


sys.stdout = _Tee(sys.stdout)

from aiogram import Bot, Dispatcher  # noqa: E402
from aiogram.client.default import DefaultBotProperties  # noqa: E402
from aiogram.client.session.base import BaseSession  # noqa: E402
from aiogram.enums import ParseMode  # noqa: E402
from aiogram.exceptions import (  # noqa: E402
    TelegramForbiddenError,
    TelegramRetryAfter,
)
from aiogram.methods import CopyMessage, SendMessage, TelegramMethod  # noqa: E402
from aiogram.types import Message, Update  # noqa: E402

import handlers.admin_handlers as admin_module  # noqa: E402
import main as main_module  # noqa: E402
from config import Settings, get_settings  # noqa: E402
from database import dispose_engine, init_db, session_scope  # noqa: E402
from database.models import Coupon, Payment, User, utcnow  # noqa: E402
from database.requests import (  # noqa: E402
    count_coupons,
    count_users,
    get_admin_stats,
    register_user,
    set_vip,
)
from handlers import admin_router, user_router, vip_router  # noqa: E402
from handlers.admin_handlers import (  # noqa: E402
    BTN_ADMIN_BROADCAST,
    BTN_ADMIN_CANCEL,
    BTN_ADMIN_PANEL,
    BTN_ADMIN_STATS,
    BTN_ADMIN_SYNC,
    AdminCB,
    BroadcastResult,
    admin_panel_keyboard,
    broadcast_message,
    broadcast_result_text,
    stats_text,
    sync_report_text,
)
from services.admitad_api import AdmitadAPIError, SyncReport, run_coupon_sync  # noqa: E402

FAILURES: list[str] = []
ADMIN_ID = 11111
SECOND_ADMIN_ID = 22222
USER_ID = 33333
BLOCKED_IDS = {40001, 40002}
RETRY_IDS = {40003}
REGULAR_USERS = 30
TOKEN = os.environ["BOT_TOKEN"]


def check(condition: bool, label: str) -> None:
    """Фіксує результат перевірки."""
    if condition:
        print(f"  [OK]   {label}")
    else:
        FAILURES.append(label)
        print(f"  [FAIL] {label}")


def grouped(value: int) -> str:
    """Той самий формат чисел, що й в ``admin_handlers._number``."""
    return f"{int(value):,}".replace(",", "\u2009")


# --------------------------------------------------------------------------- #
#  Фейкова сесія Bot API з блокуванням та флуд-контролем
# --------------------------------------------------------------------------- #


class RecordingSession(BaseSession):
    """Заглушка ``BaseSession``: записує виклики й імітує помилки Telegram."""

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[TelegramMethod[Any]] = []
        self.retry_left: dict[int, int] = {chat_id: 1 for chat_id in RETRY_IDS}

    async def make_request(
        self,
        bot: Bot,
        method: TelegramMethod[Any],
        timeout: int | None = None,
    ) -> Any:
        self.calls.append(method)
        name = type(method).__name__
        chat_id = int(getattr(method, "chat_id", 0) or 0)

        if chat_id in BLOCKED_IDS:
            raise TelegramForbiddenError(method, "bot was blocked by the user")
        if chat_id in self.retry_left and self.retry_left[chat_id] > 0:
            self.retry_left[chat_id] -= 1
            raise TelegramRetryAfter(method, "too many requests", retry_after=1)

        if name in {"SendMessage", "EditMessageText"}:
            return Message.model_validate(
                {
                    "message_id": 42,
                    "date": 1_700_000_000,
                    "chat": {
                        "id": chat_id or 1,
                        "type": "private",
                        "first_name": "T",
                    },
                    "text": getattr(method, "text", ""),
                },
                context={"bot": bot},
            )
        if name == "CopyMessage":
            return {"message_id": 99}
        return True

    async def stream_content(self, *args: Any, **kwargs: Any) -> Any:
        yield b""

    async def close(self) -> None:
        return None


# --------------------------------------------------------------------------- #
#  Конструктори оновлень та інспектори відповідей
# --------------------------------------------------------------------------- #

_update_counter = 0


def _next_update_id() -> int:
    global _update_counter
    _update_counter += 1
    return _update_counter


def _user_payload(tg_id: int) -> dict[str, Any]:
    return {"id": tg_id, "is_bot": False, "first_name": "Тест", "username": "tester"}


def _chat_payload(chat_id: int) -> dict[str, Any]:
    return {"id": chat_id, "type": "private", "first_name": "Тест", "username": "tester"}


def message_update(text: str, *, tg_id: int = USER_ID) -> dict[str, Any]:
    """Текстове повідомлення."""
    return {
        "update_id": _next_update_id(),
        "message": {
            "message_id": 100,
            "date": 1_700_000_000,
            "chat": _chat_payload(tg_id),
            "from": _user_payload(tg_id),
            "text": text,
        },
    }


def photo_update(caption: str, *, tg_id: int = USER_ID) -> dict[str, Any]:
    """Фото з підписом."""
    return {
        "update_id": _next_update_id(),
        "message": {
            "message_id": 101,
            "date": 1_700_000_000,
            "chat": _chat_payload(tg_id),
            "from": _user_payload(tg_id),
            "caption": caption,
            "photo": [
                {"file_id": "f1", "file_unique_id": "u1", "width": 40, "height": 40},
                {"file_id": "f2", "file_unique_id": "u2", "width": 80, "height": 80},
            ],
        },
    }


def sticker_update(*, tg_id: int = USER_ID) -> dict[str, Any]:
    """Стікер — непридатний для розсилки вміст."""
    return {
        "update_id": _next_update_id(),
        "message": {
            "message_id": 102,
            "date": 1_700_000_000,
            "chat": _chat_payload(tg_id),
            "from": _user_payload(tg_id),
            "sticker": {
                "file_id": "s1",
                "file_unique_id": "su1",
                "type": "regular",
                "width": 512,
                "height": 512,
                "is_animated": False,
                "is_video": False,
                "emoji": "😀",
            },
        },
    }


def callback_update(data: str, *, tg_id: int = ADMIN_ID, message_id: int = 200) -> dict[str, Any]:
    """Натискання inline-кнопки."""
    return {
        "update_id": _next_update_id(),
        "callback_query": {
            "id": f"cb{_update_counter}",
            "from": _user_payload(tg_id),
            "chat_instance": "instance-1",
            "message": {
                "message_id": message_id,
                "date": 1_700_000_000,
                "chat": _chat_payload(tg_id),
                "from": _user_payload(tg_id),
                "text": "попереднє повідомлення",
            },
            "data": data,
        },
    }


def button_texts(markup: Any) -> list[str]:
    """Підписи всіх кнопок клавіатури."""
    if markup is None:
        return []
    dumped = markup.model_dump()
    rows = dumped.get("inline_keyboard") or dumped.get("keyboard") or []
    return [str(button.get("text", "")) for row in rows for button in row]


def callback_data_of(markup: Any, needle: str) -> str:
    """``callback_data`` кнопки за фрагментом підпису."""
    if markup is None:
        return ""
    for row in markup.model_dump().get("inline_keyboard") or []:
        for button in row:
            if needle in str(button.get("text", "")):
                return str(button.get("callback_data") or "")
    return ""


class Harness:
    """Bot + Dispatcher з адмін-панеллю та записувачем викликів Bot API."""

    def __init__(self) -> None:
        self.session = RecordingSession()
        self.bot = Bot(token=TOKEN, session=self.session)
        self.dp = Dispatcher()
        self.dp.include_router(admin_router)
        self.dp.include_router(vip_router)
        self.dp.include_router(user_router)

    async def feed(self, payload: dict[str, Any]) -> Any:
        """Проганяє оновлення через реальний роутинг aiogram."""
        update = Update.model_validate(payload, context={"bot": self.bot})
        return await self.dp.feed_update(self.bot, update)

    def since(self, marker: int) -> list[Any]:
        return self.session.calls[marker:]

    def names(self, since: int = 0) -> list[str]:
        return [type(call).__name__ for call in self.since(since)]

    def texts(self, since: int = 0) -> list[str]:
        return [
            str(getattr(call, "text", "") or "")
            for call in self.since(since)
            if type(call).__name__ in {"SendMessage", "EditMessageText"}
        ]

    def markups(self, since: int = 0) -> list[Any]:
        return [
            getattr(call, "reply_markup", None)
            for call in self.since(since)
            if type(call).__name__ in {"SendMessage", "EditMessageText"}
        ]

    def copies(self, since: int = 0) -> list[CopyMessage]:
        return [call for call in self.since(since) if isinstance(call, CopyMessage)]


# --------------------------------------------------------------------------- #
#  Тестові дані
# --------------------------------------------------------------------------- #

async def seed_database() -> None:
    """Юзери, купони та платежі для статистики."""
    await init_db()
    moment = utcnow()

    coupons: dict[str, tuple[str, str, str, bool, Any, bool]] = {
        "AD-ROZ": ("Rozetka", "Electronics", "Знижка 10%", False, moment + timedelta(days=20), True),
        "AD-IHERB": ("iHerb", "Health", "Минус 20%", False, moment + timedelta(days=20), True),
        "AD-MODA": ("Modnytsia", "Одяг", "Ексклюзив 40%", True, moment + timedelta(days=15), True),
        "AD-ALIX": ("AliExpress", "Одяг", "VIP 50%", True, moment + timedelta(days=15), True),
        "AD-EPI": ("Epic", "Games", "Топ знижка 35%", True, moment + timedelta(days=12), True),
        "AD-FOXT": ("Foxtrot", "Electronics", "Знижка 5%", False, moment + timedelta(days=9), True),
        "AD-WAT": ("Watsons", "Health", "Акція 15%", False, moment + timedelta(days=8), True),
        "AD-SIL": ("Silpo", "Grocery", "Промо 12%", False, moment + timedelta(days=6), True),
        "AD-OLD": ("OldShop", "Electronics", "Стара акція", False, moment - timedelta(days=4), True),
        "AD-HID": ("HiddenShop", "Electronics", "Прихований", False, moment + timedelta(days=30), False),
    }

    async with session_scope() as session:
        admin = await register_user(session, ADMIN_ID, "owner", "Власник")
        second = await register_user(session, SECOND_ADMIN_ID, "moder", "Модератор")
        await set_vip(session, admin, moment + timedelta(days=10), is_vip=True)
        await set_vip(session, second, None, is_vip=True)

        for index in range(REGULAR_USERS):
            user = await register_user(session, 40000 + index, f"user_{index}", f"Користувач {index}")
            if index % 3 == 0:
                await set_vip(session, user, moment + timedelta(days=5), is_vip=True)
            if index % 4 == 0:
                await set_vip(session, user, moment - timedelta(days=2), is_vip=True)
            if index % 7 == 0:
                session.add(
                    Payment(
                        user_id=int(user.id),
                        amount_stars=250,
                        payload="vip_1m",
                        telegram_payment_charge_id=f"CHARGE-{index}",
                    )
                )

        for admitad_id, (brand, category, title, is_vip, date_end, is_active) in coupons.items():
            session.add(
                Coupon(
                    admitad_id=admitad_id,
                    brand_name=brand,
                    category=category,
                    title=title,
                    promocode=admitad_id.replace("-", ""),
                    discount="20%",
                    goto_link=f"https://{brand.lower()}.example/promo",
                    date_end=date_end,
                    is_vip=is_vip,
                    is_active=is_active,
                )
            )


# --------------------------------------------------------------------------- #
#  Сценарій 1 — фільтр доступу
# --------------------------------------------------------------------------- #

async def scenario_access(h: Harness) -> None:
    print("\n[1] Фільтр доступу: лише ADMIN_IDS")
    marker = len(h.session.calls)
    await h.feed(message_update("/admin", tg_id=USER_ID))
    texts = h.texts(marker)
    joined = "\n".join(texts)
    check(bool(texts), "не-адмін отримав відповідь (фолбек user_router)")
    check("Адмін-панель" not in joined, "не-адмін НЕ побачив адмін-панель")
    check(not h.copies(marker), "не-адмін нічого не розіслав")

    marker = len(h.session.calls)
    await h.feed(callback_update(AdminCB(action="stats").pack(), tg_id=USER_ID))
    check(not h.texts(marker), "не-адмін не може скористатися адмін-кнопкою")

    marker = len(h.session.calls)
    await h.feed(message_update("/admin", tg_id=SECOND_ADMIN_ID))
    check(any("Адмін-панель" in t for t in h.texts(marker)), "другий адмін з ADMIN_IDS допущений")


# --------------------------------------------------------------------------- #
#  Сценарій 2 — /admin: статистика
# --------------------------------------------------------------------------- #

async def scenario_stats(h: Harness) -> None:
    print("\n[2] /admin: зведена статистика БД")
    async with session_scope() as session:
        stats = await get_admin_stats(session)
        users_total = stats["users_total"]
        stars_total = stats["stars_total"]
        available = stats["coupons_available"]

    print(
        f"    у базі: юзерів={users_total}, активних купонів={available}, "
        f"VIP-купонів={stats['coupons_vip_only']}, активних VIP={stats['vip_active']}, "
        f"Stars={stars_total}, платежів={stats['payments_total']}"
    )
    check(users_total == REGULAR_USERS + 2, "юзерів 32 (30 + 2 адміни)")
    check(available == 8, "активних купонів 8 (усього 10, 1 прострочений, 1 прихований)")
    check(stars_total == 1250, "сума Stars = 5 платежів по 250")

    marker = len(h.session.calls)
    await h.feed(message_update("/admin", tg_id=ADMIN_ID))
    texts = h.texts(marker)
    panel = texts[-1] if texts else ""
    check("<b>Адмін-панель</b>" in panel, "заголовок панелі")
    check(f"всього: <b>{grouped(users_total)}</b>" in panel, "рядок «всього користувачів»")
    check(f"активних: <b>{grouped(available)}</b>" in panel, "активні купони")
    check(f"активних: <b>{grouped(stats['vip_active'])}</b>" in panel, "активні VIP")
    check(f"{grouped(stars_total)} ⭐" in panel, "сума зароблених Stars")
    check("Rozetka" in panel, "топ брендів у звіті")

    markups = h.markups(marker)
    markup = markups[-1] if markups else None
    labels = set(button_texts(markup))
    check(
        labels == {BTN_ADMIN_PANEL, BTN_ADMIN_STATS, BTN_ADMIN_SYNC, BTN_ADMIN_BROADCAST},
        f"4 inline-кнопки панелі: {sorted(labels)}",
    )
    for needle in (BTN_ADMIN_SYNC, BTN_ADMIN_BROADCAST):
        payload = callback_data_of(markup, needle)
        check(bool(payload), f"кнопка «{needle}» має callback_data")
        check(len(payload.encode("utf-8")) <= 64, f"callback_data «{needle}» ≤ 64 байт: {payload!r}")
        check(AdminCB.unpack(payload) is not None, f"callback_data «{needle}» розпаковується")

    # «📊 Статистика» має показати свіжі лічильники
    async with session_scope() as session:
        await register_user(session, 777_001, "freshbie", "Новенький")
    marker = len(h.session.calls)
    await h.feed(callback_update(callback_data_of(admin_panel_keyboard(), BTN_ADMIN_STATS), tg_id=ADMIN_ID))
    texts = h.texts(marker)
    refreshed = texts[-1] if texts else ""
    check(f"всього: <b>{grouped(users_total + 1)}</b>" in refreshed, "кнопка «Статистика» оновлює дані")
    check("AnswerCallbackQuery" in h.names(marker), "на callback відповісти обов'язково")


# --------------------------------------------------------------------------- #
#  Сценарій 3 — ручна синхронізація Admitad
# --------------------------------------------------------------------------- #

async def scenario_sync(h: Harness) -> None:
    print("\n[3] Кнопка «🔄 Оновити базу Admitad зараз»")
    payload = callback_data_of(admin_panel_keyboard(), BTN_ADMIN_SYNC)
    real_get_settings = admin_module.get_settings

    # 3.1 справжній виклик: ADMITAD_* не заповнені
    marker = len(h.session.calls)
    await h.feed(callback_update(payload, tg_id=ADMIN_ID))
    texts = h.texts(marker)
    check(any("Синхронізацію не виконано" in t for t in texts), "без креденшелів — зрозуміле попередження")
    check("EditMessageText" in h.names(marker), "панель оновлюється на місці")

    configured = Settings(ADMITAD_CLIENT_ID="cid", ADMITAD_CLIENT_SECRET="secret", ADMITAD_WEBSITE_ID="42")
    admin_module.get_settings = lambda: configured
    try:
        # 3.2 успішна синхронізація
        async def fake_ok(settings: Any = None, **kwargs: Any) -> SyncReport:
            start = utcnow()
            return SyncReport(
                started_at=start,
                finished_at=start + timedelta(seconds=4.2),
                pages=2,
                fetched=120,
                accepted=100,
                inserted=7,
                updated=93,
                vip_flagged=12,
                hidden_missing=4,
                hidden_expired=2,
                deleted_expired=1,
                skipped_invalid=20,
            )

        admin_module.run_coupon_sync = fake_ok
        marker = len(h.session.calls)
        await h.feed(message_update("/sync", tg_id=ADMIN_ID))
        texts = h.texts(marker)
        report = texts[-1] if texts else ""
        check("Базу Admitad оновлено" in report, "команда /sync показує звіт")
        check("Додано: <b>7</b>" in report and "Оновлено: <b>93</b>" in report, "кількість додано/оновлено")
        check("Отримано записів з API: <b>120</b>" in report, "скільки записів завантажено")
        check("Активних купонів у базі тепер" in report, "звіт містить актуальний лічильник")
        check("4.2 с" in report, "тривалість у звіті")

        # 3.3 помилка API
        async def fake_fail(settings: Any = None, **kwargs: Any) -> SyncReport:
            raise AdmitadAPIError(
                "Admitad повернув HTTP 401 для https://api.admitad.com/token/", status=401
            )

        admin_module.run_coupon_sync = fake_fail
        marker = len(h.session.calls)
        await h.feed(callback_update(payload, tg_id=ADMIN_ID))
        texts = h.texts(marker)
        check(any("Помилка Admitad API" in t for t in texts), "помилку API показано, бот не впав")
        check(any("HTTP 401" in t for t in texts), "деталі помилки у звіті")

        # 3.4 неочікувана помилка
        async def fake_crash(settings: Any = None, **kwargs: Any) -> SyncReport:
            raise RuntimeError("щось зовсім неочікуване")

        admin_module.run_coupon_sync = fake_crash
        marker = len(h.session.calls)
        await h.feed(callback_update(payload, tg_id=ADMIN_ID))
        check(any("Неочікувана помилка" in t for t in h.texts(marker)), "нештатна помилка теж оброблена")
    finally:
        admin_module.run_coupon_sync = run_coupon_sync
        admin_module.get_settings = real_get_settings

    # юніт-перевірки текстів
    empty_report = SyncReport(started_at=utcnow(), finished_at=utcnow())
    check("Отримано записів з API: <b>0</b>" in sync_report_text(empty_report), "sync_report_text на порожньому звіті")
    rendered = stats_text({"window_days": 7, "users_total": 1234, "stars_total": 5678})
    check(grouped(1234) in rendered and grouped(5678) in rendered, "stats_text форматує великі числа")
    check("⭐" in rendered and "🎟" in rendered, "stats_text містить усі розділи")


# --------------------------------------------------------------------------- #
#  Сценарій 4 — розсилка
# --------------------------------------------------------------------------- #

async def scenario_broadcast(h: Harness) -> None:
    print("\n[4] Кнопка «📢 Зробити розсилку» (FSM)")
    admin_module.BROADCAST_DELAY_SECONDS = 0.0
    prompt_payload = callback_data_of(admin_panel_keyboard(), BTN_ADMIN_BROADCAST)

    async with session_scope() as session:
        recipients = await count_users(session)
    print(f"    отримувачів у базі: {recipients}")

    marker = len(h.session.calls)
    await h.feed(callback_update(prompt_payload, tg_id=ADMIN_ID))
    texts = h.texts(marker)
    prompt = texts[-1] if texts else ""
    check("Надішліть повідомлення" in prompt, "бот просить надіслати вміст")
    check("Отримувачів у базі" in prompt, "підказка показує масштаб розсилки")
    markups = h.markups(marker)
    check(BTN_ADMIN_CANCEL in button_texts(markups[-1] if markups else None), "є кнопка скасування")

    marker = len(h.session.calls)
    await h.feed(sticker_update(tg_id=ADMIN_ID))
    check(any("підтримується" in t for t in h.texts(marker)), "стікер відхилено з поясненням")

    # --- текстова розсилка -------------------------------------------------
    marker = len(h.session.calls)
    await h.feed(message_update("🎉 Свіжі промокоди вже в боті — /start", tg_id=ADMIN_ID))
    copies = h.copies(marker)
    texts = h.texts(marker)
    summary = texts[-1] if texts else ""
    expected_blocked = len(BLOCKED_IDS)
    expected_sent = recipients - expected_blocked

    check(len(copies) == recipients + 1, f"CopyMessage: {recipients} + 1 повтор = {len(copies)}")
    check(len({int(c.chat_id) for c in copies}) == recipients, "кожен юзер — рівно одне повідомлення")
    check(all(int(c.from_chat_id) == ADMIN_ID for c in copies), "копіюється повідомлення адміна")
    check(ADMIN_ID in {int(c.chat_id) for c in copies}, "адмін теж у списку отримувачів")
    check(f"Доставлено: <b>{expected_sent}</b>" in summary, f"доставлено {expected_sent}")
    check(f"Заблокували бота: {expected_blocked}" in summary, "враховані ті, хто заблокував бота")
    check("Не вдалося: 0" in summary, "повтор після Retry-After спрацював")
    check("Розсилку завершено" in summary, "є підсумкове повідомлення")
    check(any("Розсилка триває" in t for t in texts), "прогрес оновлювався під час розсилки")
    check("⏳ Розсилку запущено" in texts[0], "статус-повідомлення створено одразу")

    marker = len(h.session.calls)
    await h.feed(message_update("це вже не розсилка", tg_id=ADMIN_ID))
    check(not h.copies(marker), "FSM-стан знято: наступне повідомлення не розсилається")

    # --- фото з підписом ---------------------------------------------------
    marker = len(h.session.calls)
    await h.feed(callback_update(prompt_payload, tg_id=ADMIN_ID))
    marker = len(h.session.calls)
    await h.feed(photo_update("📣 Оглядова акція тижня", tg_id=ADMIN_ID))
    copies = h.copies(marker)
    check(len(copies) >= recipients, f"фото розіслано всім ({len(copies)} викликів)")
    check(any("Розсилку завершено" in t for t in h.texts(marker)), "підсумок фото-розсилки")

    # --- скасування ---------------------------------------------------------
    marker = len(h.session.calls)
    await h.feed(callback_update(prompt_payload, tg_id=ADMIN_ID))
    cancel_payload = callback_data_of(h.markups(marker)[-1], BTN_ADMIN_CANCEL)
    check(bool(cancel_payload), "кнопка «❌ Скасувати» має callback_data")
    marker = len(h.session.calls)
    await h.feed(callback_update(cancel_payload, tg_id=ADMIN_ID))
    check(any("Розсилку скасовано" in t for t in h.texts(marker)), "скасування кнопкою працює")
    marker = len(h.session.calls)
    await h.feed(message_update("після скасування", tg_id=ADMIN_ID))
    check(not h.copies(marker), "після скасування розсилка не запускається")

    # /cancel поза режимом розсилки обробляє user_router
    marker = len(h.session.calls)
    await h.feed(message_update("/cancel", tg_id=ADMIN_ID))
    check(all("Розсилку скасовано" not in t for t in h.texts(marker)), "/cancel поза розсилкою — не адмін-текст")

    # --- юніт-механізм без Telegram: помилки доставки ----------------------
    result = BroadcastResult(started_at=utcnow(), finished_at=utcnow())
    for outcome in ("sent", "blocked", "failed", "sent"):
        result.record(outcome)
    check(result.total == 4 and result.sent == 2, "BroadcastResult рахує результати")
    check("blocked=1" in result.summary(), "summary() для лога")
    note = broadcast_result_text(result, total_users=4)
    check("Заблокували бота: 1" in note, "broadcast_result_text показує блокування")
    empty = BroadcastResult(started_at=utcnow(), finished_at=utcnow())
    check("Немає жодного зареєстрованого" in broadcast_result_text(empty), "порожня аудиторія — чесне повідомлення")


# --------------------------------------------------------------------------- #
#  Сценарій 5 — main.py: збірка застосунку та запуск
# --------------------------------------------------------------------------- #

async def scenario_main(h: Harness) -> None:
    print("\n[5] main.py: БД, Bot, Dispatcher, планувальник")
    settings = get_settings()
    main_module.configure_logging(settings)
    check(logging.getLogger().level == logging.INFO, "configure_logging застосовує LOG_LEVEL")

    bot = main_module.create_bot(settings)
    check(isinstance(bot, Bot), "create_bot повертає Bot")
    check(isinstance(bot.default, DefaultBotProperties), "бот має DefaultBotProperties")
    check(bot.default.parse_mode == ParseMode.HTML, "parse_mode=HTML за замовчуванням")

    dispatcher = main_module.create_dispatcher(settings)
    router_names = [routers.name for routers in dispatcher.sub_routers]
    check(router_names == ["admin", "vip", "user"], f"порядок роутерів: {router_names}")
    check(dispatcher["settings"] is settings, "settings доступне хендлерам із workflow_data")
    check("pre_checkout_query" in dispatcher.resolve_used_update_types(), "allowed_updates включають платежі")

    report = await main_module.sync_coupons_if_empty(settings)
    check(report is None, "база не порожня -> первинну синхронізацію пропущено")

    commands_session = RecordingSession()
    commands_bot = Bot(token=TOKEN, session=commands_session)
    await main_module.register_bot_commands(commands_bot, settings)
    set_commands = [c for c in commands_session.calls if type(c).__name__ == "SetMyCommands"]
    check(
        len(set_commands) == 1 + len(settings.ADMIN_IDS),
        f"SetMyCommands: 1 загальна + {len(settings.ADMIN_IDS)} адмінські",
    )
    public = [c for c in set_commands if getattr(c, "scope", None) is None]
    check(bool(public) and any(cmd.command == "vip" for cmd in public[0].commands), "/vip у меню користувача")
    scoped = [c for c in set_commands if getattr(c, "scope", None) is not None]
    check(bool(scoped) and any(cmd.command == "admin" for cmd in scoped[0].commands), "/admin у меню адміна")

    startup_settings = Settings(RUN_COUPON_SYNC_ON_START=False)
    app = main_module.Application(
        settings=startup_settings,
        bot=Bot(token=TOKEN, session=RecordingSession()),
        dispatcher=main_module.create_dispatcher(startup_settings),
    )
    await main_module.on_startup(app)
    check(app.scheduler is not None and app.scheduler.running, "планувальник запущено на старті")
    check(len(app.scheduler.get_jobs()) == 2, "дві фонові задачі: купони та VIP")
    check(app.initial_sync is None, "на заповненій базі первинної синхронізації немає")
    await main_module.on_shutdown(app)
    check(app.scheduler is None, "on_shutdown зупинив планувальник")

    # первинна синхронізація на ПОРОЖНІЙ базі
    await dispose_engine()
    original_url = os.environ["DATABASE_URL"]
    os.environ["DATABASE_URL"] = "sqlite+aiosqlite:///./_selftest_admin_empty.db"
    get_settings.cache_clear()
    try:
        empty_settings = get_settings()
        await init_db()
        report = await main_module.sync_coupons_if_empty(empty_settings)
        check(report is None, "порожня база без ADMITAD_* -> синхронізацію не запущено")

        # ті самі налаштування, але вже з креденшелама Admitad
        configured_settings = Settings(
            ADMITAD_CLIENT_ID="cid",
            ADMITAD_CLIENT_SECRET="csecret",
            ADMITAD_WEBSITE_ID="42",
        )
        check(configured_settings.admitad_is_configured, "ADMITAD_* вважаються заповненими")

        async def fake_sync(cfg: Any = None, **kwargs: Any) -> SyncReport:
            start = utcnow()
            return SyncReport(
                started_at=start, finished_at=start, pages=1, fetched=5, accepted=5, inserted=5
            )

        main_module.run_coupon_sync = fake_sync
        try:
            report = await main_module.sync_coupons_if_empty(configured_settings)
            check(report is not None and report.inserted == 5, "порожня база + креденшели -> завантаження")

            async with session_scope() as session:
                session.add(
                    Coupon(
                        admitad_id="MAIN-1",
                        brand_name="MainShop",
                        title="Купон після первинної синхронізації",
                        promocode="MAIN1",
                        goto_link="https://main.example/promo",
                        date_end=utcnow() + timedelta(days=10),
                    )
                )
            report = await main_module.sync_coupons_if_empty(configured_settings)
            check(report is None, "другий старт на непорожній базі не завантажує купони повторно")
        finally:
            main_module.run_coupon_sync = run_coupon_sync
    finally:
        await dispose_engine()
        os.environ["DATABASE_URL"] = original_url
        get_settings.cache_clear()
        for suffix in ("", "-shm", "-wal"):
            try:
                os.remove(f"./_selftest_admin_empty.db{suffix}")
            except FileNotFoundError:
                pass


# --------------------------------------------------------------------------- #
#  Головний запуск
# --------------------------------------------------------------------------- #

def _reset_databases() -> None:
    """Видаляє тестові БД, щоб перевірка завжди починалася з чистої."""
    paths = [
        os.environ.get("DATABASE_URL", "").split(":///")[-1],
        "./_selftest_admin_empty.db",
    ]
    for path in paths:
        if not path:
            continue
        for suffix in ("", "-shm", "-wal"):
            try:
                os.remove(path + suffix)
            except FileNotFoundError:
                pass


async def main() -> int:
    print("=" * 74)
    print("Самоперевірка: адмін-панель (admin_handlers) + запуск (main.py)")
    print("=" * 74)
    settings = get_settings()
    print(f"DATABASE_URL: {settings.DATABASE_URL}")
    print(f"ADMIN_IDS: {settings.ADMIN_IDS}")

    await seed_database()
    h = Harness()
    try:
        await scenario_access(h)
        await scenario_stats(h)
        await scenario_sync(h)
        await scenario_broadcast(h)
        await scenario_main(h)
    finally:
        await h.bot.session.close()

    counters: dict[str, int] = {}
    for call in h.session.calls:
        counters[type(call).__name__] = counters.get(type(call).__name__, 0) + 1
    print(f"\n    записано викликів Bot API: {len(h.session.calls)} — {counters}")

    await dispose_engine()
    print("\n" + "=" * 74)
    if FAILURES:
        print(f"ПРОВАЛЕНО ПЕРЕВІРОК: {len(FAILURES)}")
        for label in FAILURES:
            print(f"  - {label}")
        return 1
    print("САМОПЕРЕВІРКА АДМІН-ПАНЕЛІ ТА ЗАПУСКУ ПРОЙШЛА УСПІШНО")
    return 0


if __name__ == "__main__":
    _reset_databases()
    raise SystemExit(asyncio.run(main()))







