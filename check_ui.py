"""Самоперевірка користувацького інтерфейсу (крок 3).

Запуск::

    python check_ui.py

Скрипт не потребує інтернету: піднімається ``Dispatcher`` з ``handlers.user_router``
і ``Bot`` із самописною сесією-«записувачем» (``RecordingSession``), яка збирає
всі виклики Telegram Bot API у список. Далі боту «годували» реальні оновлення
(команди, тексти Reply-меню, ``callback_query`` з кнопок), а тест перевіряє, які
повідомлення та клавіатури бот згенерував.

Що перевіряється: реєстрація юзера, головне меню, категорії з пагінацією, пошук
через FSM, «Топ VIP-купони», картка купона для VIP і для звичайного юзера
(🔒 без кода та посилання), тарифи VIP, HTML-екранування, ліміт ``callback_data``
у 64 байти та скидання FSM-стану. Окремий сценарій перевіряє монетизацію:
параметри інвойса Telegram Stars (``currency="XTR"``, ``provider_token=""``),
``pre_checkout_query``, запис платежу, активацію/продовження VIP, безстроковий
тариф, ідемпотентність за ``telegram_payment_charge_id`` та повернення до купона.
"""

from __future__ import annotations

import asyncio
import os
import sys
from datetime import timedelta
from typing import Any

os.environ.setdefault("BOT_ENV_FILE", os.devnull)
os.environ.setdefault("BOT_TOKEN", "123456789:SELFTEST-0000000000000000000000000")
os.environ.setdefault("ADMIN_IDS", "11111")
os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///./_selftest_ui.db")

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

_REPORT = open("_ui_report.txt", "w", encoding="utf-8")


class _Tee:
    """Дублює stdout у файл звіту (обгортки іноді не передають stdout)."""

    def __init__(self, stream: Any) -> None:
        self._stream = stream

    def write(self, data: str) -> int:
        try:
            _REPORT.write(data)
            _REPORT.flush()
        except ValueError:  # звіт уже закрито під час завершення процесу
            pass
        try:
            self._stream.write(data)
        except Exception:  # noqa: BLE001
            pass
        return len(data)

    def flush(self) -> None:
        try:
            _REPORT.flush()
        except ValueError:  # звіт уже закрито під час завершення процесу
            pass
        try:
            self._stream.flush()
        except Exception:  # noqa: BLE001
            pass


sys.stdout = _Tee(sys.stdout)

from aiogram import Bot, Dispatcher  # noqa: E402
from aiogram.client.session.base import BaseSession  # noqa: E402
from aiogram.fsm.context import FSMContext  # noqa: E402
from aiogram.fsm.storage.base import StorageKey  # noqa: E402
from aiogram.methods import TelegramMethod  # noqa: E402
from aiogram.types import Message, Update  # noqa: E402
from sqlalchemy import select  # noqa: E402

from config import get_settings  # noqa: E402
from database import dispose_engine, init_db, session_scope  # noqa: E402
from database.models import Coupon, VipPlan, utcnow  # noqa: E402
from database.requests import (  # noqa: E402
    count_payments,
    get_payment_by_charge_id,
    get_user_by_tg_id,
    grant_vip,
    list_user_payments,
    register_user,
    sum_stars,
)
from handlers.user_handlers import SEARCH_QUERY_KEY, SearchUserStates, router  # noqa: E402
from handlers.vip_handlers import (  # noqa: E402
    STATUS_DUPLICATE,
    STATUS_GRANTED,
    STATUS_NO_USER,
    STATUS_UNKNOWN_PLAN,
    invoice_kwargs,
    process_star_payment,
)
from handlers.vip_handlers import router as vip_router  # noqa: E402
from keyboards.builders import (  # noqa: E402
    BTN_BACK_TO_LIST,
    BTN_BUY_VIP,
    BTN_CANCEL,
    BTN_CATEGORIES,
    BTN_MAIN_MENU,
    BTN_MY_VIP,
    BTN_NEXT,
    BTN_OPEN_SHOP,
    BTN_PLAN_INFO,
    BTN_PREV,
    BTN_SEARCH,
    BTN_TOP_VIP,
    MAIN_MENU_BUTTONS,
    PAGE_SIZE,
    PLAN_TITLES,
    SOURCE_CATEGORY,
    SOURCE_SEARCH,
    SOURCE_TOP,
    CategoryCB,
    CouponOpenCB,
    CouponsPageCB,
    is_menu_text,
    MenuCB,
    Pagination,
    VipGateCB,
    VipPayCB,
    VipPlansCB,
    cb_value,
    clip,
    main_menu_keyboard,
    pay_button_label,
    plan_button_label,
    safe_http_url,
    unfold_cb_value,
    vip_info_keyboard,
    vip_plan_details_keyboard,
    vip_plans_keyboard,
)

FAILURES: list[str] = []
USER_ID = 5001
VIP_ID = 5002
FOREVER_ID = 5003
TOKEN = os.environ["BOT_TOKEN"]


def check(condition: bool, label: str) -> None:
    """Фіксує результат перевірки."""
    if condition:
        print(f"  [OK]   {label}")
    else:
        FAILURES.append(label)
        print(f"  [FAIL] {label}")


class RecordingSession(BaseSession):
    """Заглушка ``BaseSession``: записує метод замість мережевого виклику."""

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[TelegramMethod[Any]] = []

    async def make_request(
        self,
        bot: Bot,
        method: TelegramMethod[Any],
        timeout: int | None = None,
    ) -> Any:
        self.calls.append(method)
        name = type(method).__name__
        if name in {"SendMessage", "EditMessageText", "SendPhoto", "SendInvoice"}:
            return Message.model_validate(
                {
                    "message_id": 42,
                    "date": 1_700_000_000,
                    "chat": {
                        "id": getattr(method, "chat_id", 1),
                        "type": "private",
                        "first_name": "T",
                    },
                    "text": getattr(method, "text", ""),
                },
                context={"bot": bot},
            )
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


def message_update(text: str, *, tg_id: int = USER_ID, message_id: int = 100) -> dict[str, Any]:
    """Оновлення з текстовим повідомленням."""
    return {
        "update_id": _next_update_id(),
        "message": {
            "message_id": message_id,
            "date": 1_700_000_000,
            "chat": _chat_payload(tg_id),
            "from": _user_payload(tg_id),
            "text": text,
        },
    }


def photo_update(*, tg_id: int = USER_ID) -> dict[str, Any]:
    """Оновлення з фото (нетекстовий контент)."""
    return {
        "update_id": _next_update_id(),
        "message": {
            "message_id": 101,
            "date": 1_700_000_000,
            "chat": _chat_payload(tg_id),
            "from": _user_payload(tg_id),
            "photo": [
                {"file_id": "f1", "file_unique_id": "u1", "width": 40, "height": 40},
                {"file_id": "f2", "file_unique_id": "u2", "width": 80, "height": 80},
            ],
        },
    }


def callback_update(
    data: str,
    *,
    tg_id: int = USER_ID,
    message_id: int = 200,
    message_text: str = "попереднє повідомлення",
) -> dict[str, Any]:
    """Оновлення з натисканням inline-кнопки."""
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
                "text": message_text,
            },
            "data": data,
        },
    }


def pre_checkout_update(
    payload: str,
    amount: int,
    *,
    tg_id: int = USER_ID,
    currency: str = "XTR",
) -> dict[str, Any]:
    """Оновлення ``pre_checkout_query`` — Telegram питає, чи готові ми прийняти платіж."""
    return {
        "update_id": _next_update_id(),
        "pre_checkout_query": {
            "id": f"pc{_update_counter}",
            "from": _user_payload(tg_id),
            "currency": currency,
            "total_amount": int(amount),
            "invoice_payload": payload,
        },
    }


def payment_update(
    payload: str,
    amount: int,
    charge_id: str,
    *,
    tg_id: int = USER_ID,
    currency: str = "XTR",
) -> dict[str, Any]:
    """Оновлення-повідомлення з ``successful_payment`` (успішна оплата Stars)."""
    return {
        "update_id": _next_update_id(),
        "message": {
            "message_id": 300 + _update_counter,
            "date": 1_700_000_000,
            "chat": _chat_payload(tg_id),
            "from": _user_payload(tg_id),
            "successful_payment": {
                "currency": currency,
                "total_amount": int(amount),
                "invoice_payload": payload,
                "telegram_payment_charge_id": charge_id,
                "provider_payment_charge_id": f"prov-{charge_id}",
            },
        },
    }


def flat_buttons(markup: Any) -> list[dict[str, Any]]:
    """Список кнопок клавіатури у вигляді простих словників."""
    if markup is None:
        return []
    dumped = markup.model_dump()
    rows = dumped.get("inline_keyboard") or dumped.get("keyboard") or []
    return [button for row in rows for button in row]


def find_button(markup: Any, needle: str) -> dict[str, Any] | None:
    """Перша кнопка, у підписі якої є ``needle``."""
    for button in flat_buttons(markup):
        if needle in str(button.get("text", "")):
            return button
    return None


def callback_data_of(markup: Any, needle: str) -> str:
    """``callback_data`` кнопки за фрагментом підпису (пустий рядок, якщо немає)."""
    button = find_button(markup, needle)
    return str((button or {}).get("callback_data") or "")


def try_unpack(cls: Any, data: str) -> Any:
    """Безпечний ``unpack``: ``None`` для чужого префікса або інших аргументів.

    aiogram кидає ``ValueError`` для невідомого префікса й ``TypeError`` для
    невідповідної кількості аргументів — обидва випадки тут нормальні.
    """
    try:
        return cls.unpack(str(data or ""))
    except (ValueError, TypeError, KeyError):
        return None


class Harness:
    """Bot + Dispatcher із записувачем API-викликів."""

    def __init__(self) -> None:
        self.session = RecordingSession()
        self.bot = Bot(token=TOKEN, session=self.session)
        self.dp = Dispatcher()
        # vip_router першим: кнопка «⭐ Мій VIP-статус» має працювати навіть
        # під час активного FSM-пошуку в user_router
        self.dp.include_router(vip_router)
        self.dp.include_router(router)

    async def feed(self, payload: dict[str, Any]) -> Any:
        """Проганяє оновлення через реальний механізм роутингу aiogram."""
        update = Update.model_validate(payload, context={"bot": self.bot})
        return await self.dp.feed_update(self.bot, update)

    def since(self, marker: int) -> list[Any]:
        """Виклики API, зроблені після позиції ``marker``."""
        return self.session.calls[marker:]

    def last(self, kind: str = "SendMessage") -> Any:
        for method in reversed(self.session.calls):
            if type(method).__name__ == kind:
                return method
        return None

    def texts(self, since: int = 0) -> list[str]:
        return [
            str(getattr(method, "text", "") or "")
            for method in self.since(since)
            if type(method).__name__ in {"SendMessage", "EditMessageText"}
        ]

    def markups(self, since: int = 0) -> list[Any]:
        return [
            getattr(method, "reply_markup", None)
            for method in self.since(since)
            if type(method).__name__ in {"SendMessage", "EditMessageText"}
        ]


# --------------------------------------------------------------------------- #
#  Тестові дані
# --------------------------------------------------------------------------- #


async def seed_database() -> dict[str, int]:
    """Створює таблиці та набір купонів; повертає ``{admitad_id: id}``."""
    await init_db()
    now = utcnow()
    plan: list[tuple[str, str, str | None, str, str | None, str, bool, Any, bool]] = [
        # (admitad_id, бренд, категорія, title, promocode, discount, is_vip, date_end, is_active)
        ("UI-ROZ", "Rozetka", "Electronics", "Знижка 10% на електроніку", "ROZETKA10", "10%", False, now + timedelta(days=30), True),
        ("UI-IHERB", "iHerb", "Health", "Додаткові 20% на добавки", "IHERB20", "20%", False, now + timedelta(days=20), True),
        ("UI-MODA", "Modnytsia", "Одяг", "Ексклюзивний купон 40%", "MODA40", "40%", True, now + timedelta(days=25), True),
        ("UI-ALIX", "AliExpress", "Одяг", "VIP-акція 50%", "ALIX50", "50%", True, now + timedelta(days=25), True),
        ("UI-FOXTROT", "Foxtrot", "Electronics", "Знижка за посиланням", None, "5%", False, now + timedelta(days=10), True),
        ("UI-EVIL", "Bad<script>&Co", "Electronics", "Небезпечна назва", "EVIL&CODE", "99%", False, now + timedelta(days=5), True),
        ("UI-OLD", "OldShop", "Electronics", "Стара акція", "OLDCODE", "3%", False, now - timedelta(days=5), True),
        ("UI-HIDDEN", "HiddenShop", "Electronics", "Прихований купон", "HIDCODE", "7%", False, now + timedelta(days=40), False),
    ]
    for index in range(1, 8):
        plan.append(
            (
                f"UI-HOME{index}",
                f"HomeTech {index}",
                "Home",
                f"Посуд знижка 15% (серія {index})",
                f"HOME15_{index}",
                "15%",
                False,
                now + timedelta(days=40),
                True,
            )
        )

    async with session_scope() as session:
        for admitad_id, brand, category, title, promocode, discount, is_vip, date_end, is_active in plan:
            session.add(
                Coupon(
                    admitad_id=admitad_id,
                    brand_name=brand,
                    category=category,
                    title=title,
                    description=None,
                    promocode=promocode,
                    discount=discount,
                    goto_link=f"https://{admitad_id.lower()}.example/promo",
                    date_end=date_end,
                    is_vip=is_vip,
                    is_active=is_active,
                )
            )

    ids: dict[str, int] = {}
    async with session_scope() as session:
        stored = list((await session.scalars(select(Coupon).order_by(Coupon.id))).all())
        for coupon in stored:
            ids[coupon.admitad_id] = int(coupon.id)

    # окремий юзер із чинним VIP — для порівняння карток
    async with session_scope() as session:
        vip_user = await register_user(session, VIP_ID, "vip_tester", "VIP Tester")
        await grant_vip(session, vip_user, "1m")
    return ids


# --------------------------------------------------------------------------- #
#  Сценарії
# --------------------------------------------------------------------------- #


async def scenario_start(h: Harness) -> None:
    print("\n[1] /start: реєстрація, привітання, головне меню")
    marker = len(h.session.calls)
    await h.feed(message_update("/start"))

    texts = h.texts(marker)
    check(bool(texts), "/start дав відповідь")
    body = texts[-1] if texts else ""
    check("Привіт" in body, "текст привітання")
    check("активних купонів" in body, "у привітанні є лічильники купонів")

    markups = h.markups(marker)
    markup = markups[-1] if markups else None
    labels = {str(button.get("text")) for button in flat_buttons(markup)}
    check(
        labels == {BTN_SEARCH, BTN_CATEGORIES, BTN_TOP_VIP, BTN_MY_VIP},
        f"головне меню має рівно 4 кнопки: {sorted(labels)}",
    )
    check(markup is not None and getattr(markup, "resize_keyboard", False), "меню — Reply-клавіатура")

    async with session_scope() as session:
        user = await get_user_by_tg_id(session, USER_ID)
    check(user is not None and user.tg_id == USER_ID, "юзера створено в БД")
    check(user is not None and user.username == "tester", "username збережено")


async def scenario_categories(h: Harness) -> None:
    print("\n[2] Категорії: список, відкриття, пагінація")
    marker = len(h.session.calls)
    await h.feed(message_update(BTN_CATEGORIES))

    texts = h.texts(marker)
    check(bool(texts) and "Категорії купонів" in texts[-1], "заголовок списку категорій")
    markups = h.markups(marker)
    markup = markups[-1] if markups else None
    buttons = [b for b in flat_buttons(markup) if str(b.get("text", "")).startswith("🏷️")]
    check(len(buttons) == 4, f"у списку 4 категорії з купонами: {len(buttons)}")
    labels = sorted(str(b.get("text")) for b in buttons)
    print(f"    категорії: {labels}")
    check(any("Home" in label for label in labels), "категорія Home присутня")

    payload = callback_data_of(markup, "Home")
    check(bool(payload), "кнопка категорії має callback_data")
    check(len(payload.encode("utf-8")) <= 64, f"callback_data ≤ 64 байт: {payload!r}")
    check(CategoryCB.unpack(payload) is not None, f"callback_data розпаковується: {payload!r}")

    marker = len(h.session.calls)
    await h.feed(callback_update(payload))
    texts = h.texts(marker)
    check(bool(texts) and "Home" in texts[-1], "список купонів категорії Home")
    check("стор. 1/2" in (texts[-1] if texts else ""), "пагінація показує стор. 1/2")

    markups = h.markups(marker)
    markup = markups[-1] if markups else None
    coupon_buttons = [b for b in flat_buttons(markup) if str(b.get("callback_data", "")).startswith("cpn:")]
    check(len(coupon_buttons) == 5, f"на сторінці рівно 5 купонів: {len(coupon_buttons)}")
    check(bool(callback_data_of(markup, BTN_MAIN_MENU)), "список купонів завершується кнопкою меню")

    next_data = callback_data_of(markup, BTN_NEXT)
    check(bool(next_data), "є кнопка «Вперед ➡️»")
    marker = len(h.session.calls)
    await h.feed(callback_update(next_data))
    texts = h.texts(marker)
    check("стор. 2/2" in (texts[-1] if texts else ""), "перехід на стор. 2")
    markups = h.markups(marker)
    markup = markups[-1] if markups else None
    coupon_buttons = [b for b in flat_buttons(markup) if str(b.get("callback_data", "")).startswith("cpn:")]
    check(len(coupon_buttons) == 2, f"на стор. 2 решта — 2 купони: {len(coupon_buttons)}")
    check(bool(callback_data_of(markup, BTN_PREV)), "на стор. 2 є «⬅️ Назад»")


# --------------------------------------------------------------------------- #
#  Знімок FSM
# --------------------------------------------------------------------------- #


async def fsm_snapshot(h: Harness, tg_id: int = USER_ID) -> tuple[str, dict[str, Any]]:
    """Стан і дані FSM юзера (той самий ключ, що й у диспетчера)."""
    key = StorageKey(bot_id=h.bot.id, chat_id=tg_id, user_id=tg_id)
    context = FSMContext(storage=h.dp.fsm.storage, key=key)
    return str(await context.get_state() or ""), dict(await context.get_data())


async def scenario_coupon_cards(h: Harness, ids: dict[str, int]) -> None:
    print("\n[3] Картка купона: VIP-ексклюзив для звичайного юзера та для VIP")
    payload = CouponOpenCB(coupon_id=ids["UI-MODA"], source=SOURCE_TOP, page=1).pack()

    # --- звичайний юзер: код і посилання приховані -------------------------
    marker = len(h.session.calls)
    await h.feed(callback_update(payload))
    texts = h.texts(marker)
    card = texts[-1] if texts else ""
    check(bool(texts) and "🔒" in card, "закрита картка має замок 🔒")
    check("ексклюзивний VIP-промокод" in card, "підпис закритої картки")
    check("MODA40" not in card, "promocode НЕ показано звичайному юзеру")
    check("ui-moda.example" not in card, "goto_link НЕ показано звичайному юзеру")
    check("Промокод і посилання приховано" in card, "пояснення, чому код приховано")

    markups = h.markups(marker)
    markup = markups[-1] if markups else None
    buttons = flat_buttons(markup)
    buy = find_button(markup, BTN_BUY_VIP)
    check(buy is not None and bool(buy.get("callback_data")), "є кнопка «⭐ Купити VIP для доступу»")
    check(bool(buy) and try_unpack(VipGateCB, str(buy.get("callback_data"))) is not None, "кнопка VIP має коректний callback_data")
    check(not [b for b in buttons if b.get("url")], "у закритій картці немає url-кнопки")
    check(bool(callback_data_of(markup, BTN_BACK_TO_LIST)), "є повернення до списку")

    # --- юзер із чинним VIP: код у <code> та посилання --------------------
    marker = len(h.session.calls)
    await h.feed(callback_update(payload, tg_id=VIP_ID))
    texts = h.texts(marker)
    card = texts[-1] if texts else ""
    check(bool(texts) and "🔒" not in card, "VIP-юзер не бачить замка")
    check("<code>MODA40</code>" in card, "код у тегу <code> — копіювання у 1 клік")
    check('<a href="https://ui-moda.example/promo">' in card, "у тексті є посилання на магазин")

    markups = h.markups(marker)
    markup = markups[-1] if markups else None
    shop = find_button(markup, BTN_OPEN_SHOP)
    check(shop is not None and shop.get("url") == "https://ui-moda.example/promo", "є url-кнопка «🔗 Перейти в магазин»")

    # --- звичайний купон доступний усім -----------------------------------
    marker = len(h.session.calls)
    await h.feed(callback_update(CouponOpenCB(coupon_id=ids["UI-ROZ"], source=SOURCE_TOP).pack()))
    texts = h.texts(marker)
    card = texts[-1] if texts else ""
    check("<code>ROZETKA10</code>" in card, "звичайний купон показує код")
    check(bool(find_button(h.markups(marker)[-1], BTN_OPEN_SHOP)), "звичайна картка має url-кнопку")

    # --- купон без кода: знижка за посиланням -----------------------------
    marker = len(h.session.calls)
    await h.feed(callback_update(CouponOpenCB(coupon_id=ids["UI-FOXTROT"], source=SOURCE_TOP).pack()))
    texts = h.texts(marker)
    card = texts[-1] if texts else ""
    check("Код не потрібен" in card, "купон без promocode — підказка про посилання")

    # --- неіснуючий та прихований купони ----------------------------------
    marker = len(h.session.calls)
    await h.feed(callback_update(CouponOpenCB(coupon_id=999999, source=SOURCE_TOP).pack()))
    texts = h.texts(marker)
    check(bool(texts) and "більше не доступний" in texts[-1], "неіснуючий купон дає підказку, а не помилку")

    marker = len(h.session.calls)
    await h.feed(callback_update(CouponOpenCB(coupon_id=ids["UI-OLD"], source=SOURCE_TOP).pack()))
    texts = h.texts(marker)
    check(bool(texts) and "завершено" in texts[-1], "прострочений купон не показує код")

    marker = len(h.session.calls)
    await h.feed(callback_update(CouponOpenCB(coupon_id=ids["UI-HIDDEN"], source=SOURCE_TOP).pack()))
    texts = h.texts(marker)
    check(bool(texts) and "завершено" in texts[-1], "is_active=False купон недоступний")


async def scenario_search(h: Harness) -> None:
    print("\n[4] Пошук бренду через FSM")
    marker = len(h.session.calls)
    await h.feed(message_update(BTN_SEARCH))
    texts = h.texts(marker)
    check(bool(texts) and "Пошук купона" in texts[-1], "бот просить назву магазину")
    state, data = await fsm_snapshot(h)
    expected_state = f"{SearchUserStates.__name__}:waiting_for_query"
    check(state == expected_state, f"FSM у стані очікування: {state!r}")
    check(data.get(SEARCH_QUERY_KEY, None) == "", "FSM-дані ініціалізовано порожнім запитом")

    marker = len(h.session.calls)
    await h.feed(message_update("iherb"))
    texts = h.texts(marker)
    body = texts[-1] if texts else ""
    check(bool(texts) and "Результати пошуку" in body, "пошук без урахування регістру знайшов iHerb")
    check("IHERB20" not in body, "код купона у списку не показується (лише в картці)")
    markup = h.markups(marker)[-1] if h.markups(marker) else None
    coupon_buttons = [b for b in flat_buttons(markup) if str(b.get("callback_data", "")).startswith("cpn:")]
    check(len(coupon_buttons) == 1, f"один купон iHerb у результатах: {len(coupon_buttons)}")
    state, data = await fsm_snapshot(h)
    check(state == expected_state, "FSM залишається активним для пагінації")
    check(data.get(SEARCH_QUERY_KEY) == "iherb", f"запит збережено у FSM: {data.get(SEARCH_QUERY_KEY)!r}")

    # відкриття купона з результатів пошуку
    marker = len(h.session.calls)
    await h.feed(callback_update(callback_data_of(markup, "iHerb")))
    texts = h.texts(marker)
    check("<code>IHERB20</code>" in (texts[-1] if texts else ""), "картка з результатів пошуку показує код")

    # пагінація пошуку: key у callback_data короткий запит
    marker = len(h.session.calls)
    await h.feed(message_update("home"))
    texts = h.texts(marker)
    body = texts[-1] if texts else ""
    check("стор. 1/2" in body, f"пагінація результатів пошуку: {body[:80]!r}")
    markup = h.markups(marker)[-1] if h.markups(marker) else None
    next_data = callback_data_of(markup, BTN_NEXT)
    check(bool(next_data), "у результатів пошуку є «Вперед ➡️»")
    check(CouponsPageCB.unpack(next_data) is not None, f"callback_data пагінації коректний: {next_data!r}")

    marker = len(h.session.calls)
    await h.feed(callback_update(next_data))
    texts = h.texts(marker)
    check("стор. 2/2" in (texts[-1] if texts else ""), "друга сторінка результатів пошуку")

    # пагінація без key у callback_data: запит береся з FSM
    marker = len(h.session.calls)
    await h.feed(message_update("ексклю"))
    texts = h.texts(marker)
    check("Знайдено" in (texts[-1] if texts else ""), "пошук за частиною назви акції працює")

    # порожній результат + підказки брендів
    marker = len(h.session.calls)
    await h.feed(message_update("zzz-немає-такого"))
    texts = h.texts(marker)
    check(bool(texts) and "Нічого не знайшов" in texts[-1], "порожній результат містить підказки")
    markup = h.markups(marker)[-1] if h.markups(marker) else None
    suggestions = [b for b in flat_buttons(markup) if str(b.get("callback_data", "")).startswith("sg:")]
    check(len(suggestions) > 0, f"запропоновано брендів: {len(suggestions)}")

    suggestion = suggestions[0] if suggestions else {}
    marker = len(h.session.calls)
    await h.feed(callback_update(str(suggestion.get("callback_data") or "sg:Rozetka:1")))
    texts = h.texts(marker)
    check(bool(texts) and "Результати пошуку" in texts[-1], "клік по підказці бренду шукає за назвою")

    # занадто короткий запит
    marker = len(h.session.calls)
    await h.feed(message_update("a"))
    texts = h.texts(marker)
    check(bool(texts) and "Занадто коротко" in texts[-1], "короткий запит відхилено з підказкою")

    # HTML-вшивки в назві бренду (картка купона)
    marker = len(h.session.calls)
    await h.feed(message_update("Bad"))
    texts = h.texts(marker)
    check(bool(texts) and "Результати пошуку" in texts[-1], "пошук за екранованим брендом працює")
    markup = h.markups(marker)[-1] if h.markups(marker) else None
    evil_payload = callback_data_of(markup, "Bad") or callback_data_of(markup, "…")
    marker = len(h.session.calls)
    await h.feed(callback_update(evil_payload))
    body = "\n".join(h.texts(marker))
    check("Bad&lt;script&gt;&amp;Co" in body, "HTML у назві бренду екрановано у картці")
    check("<script>" not in body, "у тексті немає сирого <script>")

    # нетекстовий контент під час пошуку
    marker = len(h.session.calls)
    await h.feed(photo_update())
    texts = h.texts(marker)
    check(bool(texts), "нетекстове повідомлення не ламає пошук")

    # скасування
    marker = len(h.session.calls)
    await h.feed(message_update(BTN_CANCEL))
    texts = h.texts(marker)
    check(bool(texts) and "скасов" in texts[-1].lower(), "кнопка «❌ Скасувати» працює")
    state, _data = await fsm_snapshot(h)
    check(state == "", "після скасування FSM очищено")

    # команда /search
    marker = len(h.session.calls)
    await h.feed(message_update("/search foxtrot"))
    texts = h.texts(marker)
    check(bool(texts) and "Результати пошуку" in texts[-1], "/search foxtrot шукає без FSM-діалогу")


async def scenario_vip_sections(h: Harness) -> None:
    print("\n[5] Топ VIP-купони та «Мій VIP-статус»")
    marker = len(h.session.calls)
    await h.feed(message_update(BTN_TOP_VIP))
    texts = h.texts(marker)
    body = texts[-1] if texts else ""
    check("Топ VIP-купонів" in body, "заголовок розділу «Топ VIP-купони»")
    check("Знайдено: <b>2</b>" in body, f"у топі 2 VIP-купони: {body[:90]!r}")
    check("🔒 купони з ⭐" in body, "звичайному юзеру пояснено, що ⭐ — ексклюзив")
    markup = h.markups(marker)[-1] if h.markups(marker) else None
    locked_rows = [b for b in flat_buttons(markup) if "🔒" in str(b.get("text", ""))]
    check(len(locked_rows) == 2, f"обидва VIP-рядки позначено 🔒: {len(locked_rows)}")

    # юзер із VIP бачить ті самі купони без замка
    marker = len(h.session.calls)
    await h.feed(message_update(BTN_TOP_VIP, tg_id=VIP_ID))
    texts = h.texts(marker)
    body = texts[-1] if texts else ""
    check("Топ VIP-купонів" in body and "🔒 купони з ⭐" not in body, "VIP-юзеру не показуємо підказку про замок")
    markup = h.markups(marker)[-1] if h.markups(marker) else None
    star_rows = [b for b in flat_buttons(markup) if str(b.get("text", "")).startswith("⭐")]
    check(len(star_rows) == 2, f"VIP-рядки для VIP-юзера без 🔒: {len(star_rows)}")

    # --- статус VIP для звичайного юзера: тарифи --------------------------
    marker = len(h.session.calls)
    await h.feed(message_update(BTN_MY_VIP))
    texts = h.texts(marker)
    body = texts[-1] if texts else ""
    check("VIP-підписки немає" in body, "статус: VIP не активний")
    markup = h.markups(marker)[-1] if h.markups(marker) else None
    plan_rows = [b for b in flat_buttons(markup) if "⭐" in str(b.get("text", "")) and b.get("callback_data")]
    check(len(plan_rows) >= 3, f"показано тарифи: {len(plan_rows)}")
    labels = sorted(str(b.get("text")) for b in plan_rows)
    print(f"    тарифи: {labels}")
    check(any("1 місяць" in label for label in labels), "є тариф «1 місяць»")
    check(any("Назавжди" in label for label in labels), "є тариф «Назавжди»")

    # --- статус VIP для юзера з підпискою ---------------------------------
    marker = len(h.session.calls)
    await h.feed(message_update(BTN_MY_VIP, tg_id=VIP_ID))
    texts = h.texts(marker)
    body = texts[-1] if texts else ""
    check("активний до" in body, "статус VIP-юзера: підписка активна до дати")
    check("дн." in body, "вказано, скільки днів залишилося")
    markup = h.markups(marker)[-1] if h.markups(marker) else None
    check(bool(callback_data_of(markup, BTN_TOP_VIP)), "VIP-юзеру пропонуємо топ-купони")

    # --- кнопка тарифу одразу створює інвойс Telegram Stars ---------------
    plan_data = str(plan_rows[0].get("callback_data")) if plan_rows else ""
    check(try_unpack(VipPayCB, plan_data) is not None, f"кнопка тарифу — VipPayCB: {plan_data!r}")

    marker = len(h.session.calls)
    await h.feed(callback_update(plan_data))
    invoices = [m for m in h.since(marker) if type(m).__name__ == "SendInvoice"]
    check(len(invoices) == 1, f"натискання тарифу створило інвойс: {len(invoices)}")
    if invoices:
        invoice = invoices[0]
        check(invoice.currency == "XTR", f"валюта інвойса: {invoice.currency}")
        check(
            (invoice.provider_token or "") == "",
            f"provider_token порожній для Stars: {invoice.provider_token!r}",
        )
        check(len(invoice.prices) == 1, "рівно один LabeledPrice (вимога Stars)")
        print(
            "    інвойс: "
            f"payload={invoice.payload!r} amount={invoice.prices[0].amount} "
            f"currency={invoice.currency} provider_token={invoice.provider_token!r}"
        )

    # --- довідка про тарифи та опис конкретного тарифу -------------------
    marker = len(h.session.calls)
    await h.feed(message_update(BTN_MY_VIP))  # звичайний юзер — екран із тарифами
    markup = h.markups(marker)[-1] if h.markups(marker) else None
    info_data = callback_data_of(markup, BTN_PLAN_INFO)
    check(bool(info_data), "на екрані тарифів є кнопка довідки")
    marker = len(h.session.calls)
    await h.feed(callback_update(info_data))
    texts = h.texts(marker)
    check(bool(texts) and "Що входить у VIP" in (texts[-1] if texts else ""), "довідка про тарифи відкривається")
    markup = h.markups(marker)[-1] if h.markups(marker) else None
    details_data = callback_data_of(markup, "1 місяць")
    check(bool(details_data), "у довідці є кнопка опису тарифу")
    marker = len(h.session.calls)
    await h.feed(callback_update(details_data))
    texts = h.texts(marker)
    check(bool(texts) and "Тривалість" in (texts[-1] if texts else ""), "опис тарифу відкривається")
    markup = h.markups(marker)[-1] if h.markups(marker) else None
    check(bool(callback_data_of(markup, "Сплатити")), "в описі тарифу є кнопка оплати")


async def scenario_payments(h: Harness, ids: dict[str, int]) -> None:
    print("\n[8] Монетизація: інвойс Stars, pre_checkout_query, successful_payment")
    settings = get_settings()
    price_1m = settings.vip_price(VipPlan.ONE_MONTH)
    price_3m = settings.vip_price(VipPlan.THREE_MONTHS)
    price_forever = settings.vip_price(VipPlan.FOREVER)
    days_1m = int(settings.vip_days(VipPlan.ONE_MONTH) or 0)
    days_3m = int(settings.vip_days(VipPlan.THREE_MONTHS) or 0)
    print(
        f"    тарифи: 1m={price_1m}⭐/{days_1m}дн. "
        f"3m={price_3m}⭐/{days_3m}дн. forever={price_forever}⭐"
    )

    # --- параметри інвойса: вимоги Bot API для Telegram Stars ---------------
    for plan in (VipPlan.ONE_MONTH, VipPlan.THREE_MONTHS, VipPlan.FOREVER):
        kwargs = invoice_kwargs(plan, settings)
        tag = f"інвойс {plan.value}"
        check(kwargs["currency"] == "XTR", f"{tag}: currency=XTR")
        check(
            kwargs.get("provider_token", None) == "",
            f"{tag}: provider_token — порожній рядок (вимога Stars)",
        )
        check(1 <= len(kwargs["title"]) <= 32, f"{tag}: title у ліміті 32: {kwargs['title']!r}")
        check(1 <= len(kwargs["description"]) <= 255, f"{tag}: description у ліміті 255")
        check(
            kwargs["payload"] == plan.payload and len(kwargs["payload"]) <= 128,
            f"{tag}: payload={kwargs['payload']!r}",
        )
        prices = kwargs["prices"]
        check(
            len(prices) == 1 and prices[0].amount == settings.vip_price(plan),
            f"{tag}: один LabeledPrice з ціною {settings.vip_price(plan)} ⭐",
        )

    # --- pre_checkout_query -------------------------------------------------
    marker = len(h.session.calls)
    await h.feed(pre_checkout_update(VipPlan.ONE_MONTH.payload, price_1m))
    answers = [m for m in h.since(marker) if type(m).__name__ == "AnswerPreCheckoutQuery"]
    check(len(answers) == 1 and answers[0].ok is True, "pre_checkout: валідний платіж підтверджено ok=True")
    check(bool(answers) and not answers[0].error_message, "ok=True без error_message")

    marker = len(h.session.calls)
    await h.feed(pre_checkout_update(VipPlan.ONE_MONTH.payload, price_1m, currency="USD"))
    answers = [m for m in h.since(marker) if type(m).__name__ == "AnswerPreCheckoutQuery"]
    check(bool(answers) and answers[0].ok is False, "pre_checkout: валюта USD відхиляється")
    check(bool(answers) and "Stars" in str(answers[0].error_message or ""), "відмова із поясненням для юзера")

    marker = len(h.session.calls)
    await h.feed(pre_checkout_update("vip_something_else", price_1m))
    answers = [m for m in h.since(marker) if type(m).__name__ == "AnswerPreCheckoutQuery"]
    check(bool(answers) and answers[0].ok is False, "pre_checkout: невідомий payload відхиляється")

    marker = len(h.session.calls)
    await h.feed(pre_checkout_update(VipPlan.ONE_MONTH.payload, 0))
    answers = [m for m in h.since(marker) if type(m).__name__ == "AnswerPreCheckoutQuery"]
    check(bool(answers) and answers[0].ok is False, "pre_checkout: нульова сума відхиляється")

    marker = len(h.session.calls)
    await h.feed(pre_checkout_update(VipPlan.ONE_MONTH.payload, price_1m - 1))
    answers = [m for m in h.since(marker) if type(m).__name__ == "AnswerPreCheckoutQuery"]
    check(bool(answers) and answers[0].ok is True, "pre_checkout: ціна на 1 ⭐ інша — не відмовляємо")

    # --- успішна оплата: 1 місяць ------------------------------------------
    marker = len(h.session.calls)
    await h.feed(payment_update(VipPlan.ONE_MONTH.payload, price_1m, "CHARGE-UI-1M"))
    texts = h.texts(marker)
    body = texts[-1] if texts else ""
    check("підписку активовано" in body, "повідомлення про успішну активацію VIP")
    check(f"<b>{price_1m}</b> ⭐" in body, f"у тексті вказано списану суму {price_1m} ⭐")
    check("Дійсний до" in body, "вказано дату закінчення підписки")

    first_expiry = None
    async with session_scope() as session:
        user = await get_user_by_tg_id(session, USER_ID)
        check(user is not None and user.is_vip is True, "в БД увімкнено is_vip")
        first_expiry = user.vip_expires_at if user else None
        check(first_expiry is not None, "в БД встановлено vip_expires_at")
        if first_expiry is not None:
            granted_days = (first_expiry - utcnow()).total_seconds() / 86400
            check(abs(granted_days - days_1m) < 1, f"VIP видано на {days_1m} дн.: {granted_days:.2f}")
        payment = await get_payment_by_charge_id(session, "CHARGE-UI-1M")
        check(payment is not None, "платіж записано в таблицю payments")
        check(payment is not None and payment.amount_stars == price_1m, "збережено суму у ⭐")
        check(payment is not None and payment.payload == VipPlan.ONE_MONTH.payload, "збережено payload")
        check(payment is not None and payment.user_id == int(user.id), "платіж прив'язано до юзера")

    # --- повторна доставка того самого платежу -----------------------------
    marker = len(h.session.calls)
    await h.feed(payment_update(VipPlan.ONE_MONTH.payload, price_1m, "CHARGE-UI-1M"))
    texts = h.texts(marker)
    body = texts[-1] if texts else ""
    check("уже оброблено" in body, "дубль платежу розпізнано й не нараховано повторно")
    check("CHARGE-UI-1M" in body, "у відповіді є id платежу для звірки")
    async with session_scope() as session:
        total_payments = await count_payments(session)
        check(total_payments == 1, f"після дубля в БД один платіж: {total_payments}")
        user = await get_user_by_tg_id(session, USER_ID)
        check(user is not None and user.vip_expires_at == first_expiry, "дубль не зсуває дату VIP")

    # --- продовження: 3 місяці додаються до чинної дати --------------------
    marker = len(h.session.calls)
    await h.feed(payment_update(VipPlan.THREE_MONTHS.payload, price_3m, "CHARGE-UI-3M"))
    texts = h.texts(marker)
    body = texts[-1] if texts else ""
    check("підписку активовано" in body, "оплата 3 місяців теж активує VIP")
    check("Дні додано до чинної підписки" in body, "пояснено накопичення днів")
    second_expiry = None
    async with session_scope() as session:
        user = await get_user_by_tg_id(session, USER_ID)
        second_expiry = user.vip_expires_at if user else None
        check(second_expiry is not None, "vip_expires_at оновлено")
        if second_expiry is not None and first_expiry is not None:
            gained = (second_expiry - first_expiry).total_seconds() / 86400
            check(abs(gained - days_3m) < 1, f"нові дні додано до залишку: +{gained:.2f} дн.")
        check(await count_payments(session) == 2, "у БД два платежі")
        check(await sum_stars(session) == price_1m + price_3m, "сума зарахованих Stars порахована")
        history = await list_user_payments(session, int(user.id))
        check(len(history) == 2, f"історія платежів юзера: {len(history)}")

    # --- невідомий payload: гроші зараховано, VIP не чіпаємо ---------------
    marker = len(h.session.calls)
    await h.feed(payment_update("vip_mystery", 100, "CHARGE-UI-BAD"))
    texts = h.texts(marker)
    body = texts[-1] if texts else ""
    check("Платіж зараховано" in body and "не увімкнено" in body, "невідомий тариф: юзер отримав пояснення")
    async with session_scope() as session:
        check(await get_payment_by_charge_id(session, "CHARGE-UI-BAD") is not None, "платіж усе одно збережено")
        user = await get_user_by_tg_id(session, USER_ID)
        check(user is not None and user.vip_expires_at == second_expiry, "невідомий тариф не продовжує VIP")

    # --- тариф «Назавжди» для іншого юзера ---------------------------------
    marker = len(h.session.calls)
    await h.feed(payment_update(VipPlan.FOREVER.payload, price_forever, "CHARGE-UI-EV", tg_id=FOREVER_ID))
    texts = h.texts(marker)
    body = texts[-1] if texts else ""
    check("безстроково" in body, "безстроковий VIP: у тексті немає дати закінчення")
    async with session_scope() as session:
        forever_user = await get_user_by_tg_id(session, FOREVER_ID)
        check(forever_user is not None and forever_user.is_vip is True, "юзер зареєстрований і отримав VIP")
        check(forever_user is not None and forever_user.vip_expires_at is None, "для forever vip_expires_at = None")

    # --- безстроковому юзеру не продаємо місяць ----------------------------
    marker = len(h.session.calls)
    await h.feed(callback_update(VipPayCB(plan=VipPlan.ONE_MONTH.payload).pack(), tg_id=FOREVER_ID))
    invoices = [m for m in h.since(marker) if type(m).__name__ == "SendInvoice"]
    check(not invoices, "безстроковому VIP інвойс на 1 місяць не створюється")
    alerts = [m for m in h.since(marker) if type(m).__name__ == "AnswerCallbackQuery"]
    check(bool(alerts) and "безстроков" in str(alerts[0].text or ""), "юзер отримав пояснення в alert")

    # --- повернення до купона після оплати (FSM-контекст) ------------------
    coupon_id = int(ids.get("UI-MODA") or 0)
    check(coupon_id > 0, f"ідентифікатор купона для повернення: {coupon_id}")
    marker = len(h.session.calls)
    await h.feed(callback_update(VipPayCB(plan=VipPlan.THREE_MONTHS.payload, coupon_id=coupon_id).pack()))
    invoices = [m for m in h.since(marker) if type(m).__name__ == "SendInvoice"]
    check(len(invoices) == 1, "кнопка тарифу з картки купона створила інвойс")
    check(bool(invoices) and int(invoices[0].chat_id) == USER_ID, "інвойс надіслано у чат юзера")

    marker = len(h.session.calls)
    await h.feed(payment_update(VipPlan.THREE_MONTHS.payload, price_3m, "CHARGE-UI-RETURN"))
    texts = h.texts(marker)
    check(bool(texts) and "підписку активовано" in texts[-1], "оплата з картки купона теж активує VIP")
    markups = h.markups(marker)
    markup = markups[-1] if markups else None
    unpacked = [
        try_unpack(CouponOpenCB, str(button.get("callback_data")))
        for button in flat_buttons(markup)
        if str(button.get("callback_data", "")).startswith("cpn:")
    ]
    unpacked = [item for item in unpacked if item is not None]
    check(any(int(item.coupon_id) == coupon_id for item in unpacked), "є кнопка повернення до того самого купона")

    # --- process_star_payment напряму (адмін-команди, вебхуки, міграції) ---
    async with session_scope() as session:
        before = await count_payments(session)
        ghost = await process_star_payment(
            session,
            tg_id=987654,
            invoice_payload=VipPlan.ONE_MONTH.payload,
            telegram_payment_charge_id="CHARGE-NOUSER",
            amount_stars=price_1m,
        )
        check(ghost.status == STATUS_NO_USER, "платіж від невідомого юзера: VIP не нараховано")
        check(await get_payment_by_charge_id(session, "CHARGE-NOUSER") is None, "платіж без юзера не записано")

        granted = await process_star_payment(
            session,
            tg_id=USER_ID,
            invoice_payload=VipPlan.THREE_MONTHS.payload,
            telegram_payment_charge_id="CHARGE-DIRECT-3M",
            amount_stars=price_3m,
        )
        check(granted.status == STATUS_GRANTED, "прямий виклик process_star_payment нараховує VIP")
        check(granted.plan is VipPlan.THREE_MONTHS and granted.granted, "у результаті є тариф і прапорець")

        again = await process_star_payment(
            session,
            tg_id=USER_ID,
            invoice_payload=VipPlan.THREE_MONTHS.payload,
            telegram_payment_charge_id="CHARGE-DIRECT-3M",
            amount_stars=price_3m,
        )
        check(again.status == STATUS_DUPLICATE, "той самий charge_id → duplicate")

        unknown = await process_star_payment(
            session,
            tg_id=USER_ID,
            invoice_payload="junk",
            telegram_payment_charge_id="CHARGE-DIRECT-JUNK",
            amount_stars=10,
        )
        check(unknown.status == STATUS_UNKNOWN_PLAN, "невідомий payload → unknown_plan")
        after = await count_payments(session)
        check(after == before + 2, f"записано лише реальні платежі: {before} → {after}")


async def scenario_navigation_extras(h: Harness) -> None:
    print("\n[6] Навігація, довідка та невідомі оновлення")
    marker = len(h.session.calls)
    await h.feed(message_update("/help"))
    texts = h.texts(marker)
    check(bool(texts) and "/start" in texts[-1], "/help показує список команд")

    marker = len(h.session.calls)
    await h.feed(message_update("/menu"))
    markup = h.markups(marker)[-1] if h.markups(marker) else None
    labels = {str(b.get("text")) for b in flat_buttons(markup)}
    check(bool(h.texts(marker)) and labels == set(MAIN_MENU_BUTTONS), "/menu повертає головне меню")

    marker = len(h.session.calls)
    await h.feed(message_update(BTN_MAIN_MENU))
    check(bool(h.texts(marker)), "текст кнопки «🏠 Головне меню» обробляється")

    marker = len(h.session.calls)
    await h.feed(message_update("/cancel"))
    texts = h.texts(marker)
    check(bool(texts) and "скасов" in texts[-1].lower(), "/cancel відповідає навіть без активного пошуку")

    marker = len(h.session.calls)
    await h.feed(callback_update(MenuCB(action="main").pack()))
    check(bool(h.texts(marker)), "inline-повернення «🏠 Головне меню» працює")

    marker = len(h.session.calls)
    await h.feed(message_update("/unknown_command"))
    check(bool(h.texts(marker)), "невідома команда не залишає юзера без відповіді")

    marker = len(h.session.calls)
    await h.feed(callback_update("some:foreign:payload"))
    check(h.since(marker) == [], "чужий callback_data ігнорується без помилок")

    marker = len(h.session.calls)
    await h.feed(callback_update(CouponsPageCB(source="unknown", page=1).pack()))
    texts = h.texts(marker)
    check(bool(texts) and "Топ VIP-купонів" in texts[-1], "битий source безпечно відкочується до топу")

    marker = len(h.session.calls)
    await h.feed(callback_update(CategoryCB(index=999, page=1).pack()))
    texts = h.texts(marker)
    check(bool(texts) and "категорію" in texts[-1].lower(), "битий індекс категорії → свіжий список категорій")

    marker = len(h.session.calls)
    await h.feed(photo_update())
    texts = h.texts(marker)
    check(bool(texts) and "лише текст" in texts[-1].lower(), "нетекстове повідомлення пояснює, що робити")


def scenario_builders_unit() -> None:
    print("\n[7] Одиниці keyboards.builders")
    pagination = Pagination.build(12, 1, PAGE_SIZE)
    check(pagination.total_pages == 3, f"Pagination.build(12, 1, 5).total_pages == 3: {pagination.total_pages}")
    check("1/3" in pagination.label, f"label пагінації: {pagination.label!r}")
    check(pagination.offset == 0, "offset першої сторінки")
    check(len(pagination.slice(list(range(12)))) == 5, "slice повертає page_size елементів")
    check(Pagination.build(12, 9, PAGE_SIZE).page == 3, "page=9 clampиться до останньої сторінки")
    check(Pagination.build(0, 7, PAGE_SIZE).page == 1, "порожній список нормалізує сторінку до 1")
    check(Pagination.build(12, 99, PAGE_SIZE).page == 3, "за межами діапазону — остання сторінка")
    check(pagination.has_next and not pagination.has_prev, "has_prev/has_next на першій сторінці")
    check(Pagination.build(3, 1, PAGE_SIZE).is_single_page, "is_single_page для 3 елементів")

    keyboard = main_menu_keyboard()
    labels = [str(b.get("text")) for b in flat_buttons(keyboard)]
    check(labels == list(MAIN_MENU_BUTTONS), f"головне меню: {labels}")
    check(getattr(keyboard, "resize_keyboard", False) is True, "меню resize_keyboard=True")

    check(safe_http_url("https://example.com") == "https://example.com", "safe_http_url: https приймається")
    check(safe_http_url("javascript:alert(1)") is None, "safe_http_url: javascript: відхилено")
    check(safe_http_url("data:text/html,x") is None, "safe_http_url: data: відхилено")
    check(safe_http_url(None) is None, "safe_http_url: None без помилки")

    encoded = cb_value("a:b|c%d")
    check(":" not in encoded and "|" not in encoded, f"cb_value екранує роздільники: {encoded!r}")
    check(unfold_cb_value(encoded) == "a:b|c%d", "unfold_cb_value — обернена функція")
    check(clip("abcd", 3) == "ab…", "clip обрізає з багатокрапкою")
    packed = CouponsPageCB(source=SOURCE_SEARCH, key="привіт світ", page=12).pack()
    check(len(packed.encode("utf-8")) <= 64, f"кириличний key вкладається у 64 байти: {packed!r}")
    check(is_menu_text(BTN_CATEGORIES) and not is_menu_text("rozetka"), "is_menu_text розрізняє меню й запит")

    # --- VIP-клавіатури та підписи кнопок тарифів --------------------------
    prices = get_settings().vip_prices
    plans_kb = vip_plans_keyboard(prices, coupon_id=77)
    pay_rows = [
        button
        for button in flat_buttons(plans_kb)
        if try_unpack(VipPayCB, str(button.get("callback_data") or "")) is not None
    ]
    check(len(pay_rows) == 3, f"у клавіатурі тарифів 3 кнопки оплати: {len(pay_rows)}")
    labels = [str(button.get("text")) for button in pay_rows]
    check(all("⭐" in label for label in labels), f"ціни у ⭐ на кнопках: {labels}")
    unpacked = [try_unpack(VipPayCB, str(button.get("callback_data"))) for button in pay_rows]
    unpacked = [item for item in unpacked if item is not None]
    check(all(int(item.coupon_id) == 77 for item in unpacked), "coupon_id повертається у callback_data")
    check({item.plan for item in unpacked} == {plan.payload for plan in VipPlan}, "кожен тариф має свою кнопку")
    check(
        all(len(str(b.get("callback_data")).encode("utf-8")) <= 64 for b in flat_buttons(plans_kb)),
        "callback_data всіх кнопок тарифів ≤ 64 байт",
    )

    info_kb = vip_info_keyboard(prices, coupon_id=0)
    check(len(flat_buttons(info_kb)) == 5, f"довідка: 3 тарифи + повернення + меню: {len(flat_buttons(info_kb))}")
    details_kb = vip_plan_details_keyboard(VipPlan.THREE_MONTHS, prices[VipPlan.THREE_MONTHS], coupon_id=9)
    pay_cb = try_unpack(VipPayCB, callback_data_of(details_kb, pay_button_label(VipPlan.THREE_MONTHS, prices[VipPlan.THREE_MONTHS])))
    check(pay_cb is not None and pay_cb.plan == VipPlan.THREE_MONTHS.payload, "кнопка оплати вказує на правильний тариф")
    check(pay_cb is not None and int(pay_cb.coupon_id) == 9, "кнопка оплати пам'ятає купон, з якого прийшли")
    check(plan_button_label(VipPlan.ONE_MONTH, 250).endswith("250 ⭐"), "plan_button_label показує ціну")
    check(plan_button_label(VipPlan.FOREVER) == str(PLAN_TITLES.get(VipPlan.FOREVER)), "plan_button_label без ціни")


# --------------------------------------------------------------------------- #
#  Головний запуск
# --------------------------------------------------------------------------- #


def _reset_ui_database() -> None:
    """Видаляє тестову БД, щоб перевірка завжди починалася з чистої."""
    path = get_settings().DATABASE_URL.split(":///")[-1]
    for suffix in ("", "-shm", "-wal"):
        try:
            os.remove(path + suffix)
        except FileNotFoundError:
            pass


async def main() -> int:
    print("=" * 74)
    print("Самоперевірка UI: меню, категорії, пошук, пагінація, картки, оплата Stars")
    print("=" * 74)
    print(f"DATABASE_URL: {get_settings().DATABASE_URL}")

    scenario_builders_unit()

    ids = await seed_database()
    print(f"\nКупонів у тестовій БД: {len(ids)} (id: {sorted(ids)[:4]}…)")

    harness = Harness()
    await scenario_start(harness)
    await scenario_categories(harness)
    await scenario_coupon_cards(harness, ids)
    await scenario_search(harness)
    await scenario_vip_sections(harness)
    await scenario_navigation_extras(harness)
    await scenario_payments(harness, ids)

    kinds: dict[str, int] = {}
    for method in harness.session.calls:
        kinds[type(method).__name__] = kinds.get(type(method).__name__, 0) + 1
    print(f"\nУсього викликів Bot API: {len(harness.session.calls)} → {kinds}")

    await harness.bot.session.close()
    await dispose_engine()

    print("\n" + "=" * 74)
    if FAILURES:
        print(f"ПРОВАЛЕНО ПЕРЕВІРОК: {len(FAILURES)}")
        for label in FAILURES:
            print(f"  - {label}")
        return 1
    print("САМОПЕРЕВІРКА UI ПРОЙШЛА УСПІШНО")
    return 0


if __name__ == "__main__":
    import traceback

    _reset_ui_database()
    try:
        code = asyncio.run(main())
    except BaseException:  # noqa: BLE001 — пишемо трейсбек у звіт
        trace = traceback.format_exc()
        print("\nFATAL:\n" + trace)
        code = 2
    _REPORT.write(f"EXIT={code}\n")
    _REPORT.flush()
    _REPORT.close()
    print(f"EXIT={code}")
    raise SystemExit(code)

