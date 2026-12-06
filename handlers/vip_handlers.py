"""VIP-підписка та монетизація через Telegram Stars (XTR).

Як працює оплата Stars:
    1. юзер натискає «⭐ Мій VIP-статус» (або кнопку «⭐ Купити VIP для доступу»
       під закритою карткою купона) — бот показує статус і тарифи;
    2. натискання кнопки тарифу створює платіжний інвойс:
       ``message.answer_invoice(currency="XTR", provider_token="", ...)`` —
       ``provider_token`` <b>обов'язково порожній</b> для Telegram Stars, а ціна
       передається одним ``LabeledPrice`` у ⭐;
    3. Telegram надсилає ``pre_checkout_query`` — бот підтверджує платіж
       (``ok=True``) або відхиляє з поясненням для юзера;
    4. після успішної оплати приходить ``message.successful_payment`` із
       ``telegram_payment_charge_id``, ``total_amount`` та ``invoice_payload``.
       Платіж записується в таблицю ``payments``, а юзеру нараховується VIP.

Гарантії коректності:
    * ``telegram_payment_charge_id`` у БД унікальний, тому повторна доставка
      того самого апдейту не нараховує VIP двічі (ідемпотентність);
    * невідомий ``invoice_payload`` чи інша валюта — платіж усе одно
      записується (гроші зараховано), але VIP не активується: це привід
      розібратися вручну, а не «тихе» зникнення оплати;
    * розбіжність ціни (тариф змінили в ``.env``, поки інвойс уже показаний)
      лише логується — юзер справді заплатив, тому VIP нараховуємо.

Порядок підключення роутерів: ``vip_router`` варто вмикати <b>до</b>
``user_router``, щоб кнопка «⭐ Мій VIP-статус» працювала навіть під час
активного FSM-пошуку.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.methods import SendInvoice
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LabeledPrice,
    Message,
    PreCheckoutQuery,
)
from sqlalchemy.ext.asyncio import AsyncSession

from config import Settings, get_settings
from database.models import Coupon, User, VipPlan, utcnow
from database.requests import (
    create_payment,
    create_payment_once,
    get_coupon_by_id,
    get_payment_by_charge_id,
    get_user_by_tg_id,
    grant_vip,
)
from database.session import session_scope
from handlers.common import (
    answer_html,
    counters,
    days_left,
    edit_or_answer,
    escape_html,
    format_date,
    load_user,
)
from keyboards.builders import (
    BTN_BACK_TO_COUPON,
    BTN_MAIN_MENU,
    BTN_MY_VIP,
    BTN_TOP_VIP,
    PLAN_ORDER,
    PLAN_TITLES,
    SOURCE_TOP,
    CouponOpenCB,
    CouponsPageCB,
    MenuCB,
    VipGateCB,
    VipPayCB,
    VipPlanDetailsCB,
    VipPlansCB,
    VipPlansInfoCB,
    back_to_menu_keyboard,
    clip,
    plan_button_label,
    vip_gate_keyboard,
    vip_info_keyboard,
    vip_plan_details_keyboard,
    vip_plans_keyboard,
)

logger = logging.getLogger(__name__)

router = Router(name="vip")

__all__ = [
    "PAYLOAD_PREFIX",
    "PROVIDER_TOKEN_STARS",
    "RETURN_COUPON_KEY",
    "STARS_CURRENCY",
    "PaymentOutcome",
    "invoice_description",
    "invoice_kwargs",
    "invoice_payload",
    "invoice_prices",
    "invoice_title",
    "payment_duplicate_text",
    "payment_success_text",
    "payment_unknown_text",
    "plan_details_text",
    "process_star_payment",
    "router",
    "send_vip_invoice",
    "vip_info_text",
    "vip_plans_text",
    "vip_status_text",
]

# --------------------------------------------------------------------------- #
#  Константи платіжного протоколу
# --------------------------------------------------------------------------- #

#: валюта Telegram Stars
STARS_CURRENCY = "XTR"
#: для Telegram Stars provider_token завжди порожній рядок (вимога Bot API)
PROVIDER_TOKEN_STARS = ""
#: префікс payload інвойса: ``vip_1m`` / ``vip_3m`` / ``vip_forever``
PAYLOAD_PREFIX = "vip_"
#: ліміти Telegram на поля інвойса
INVOICE_TITLE_LIMIT = 32
INVOICE_DESCRIPTION_LIMIT = 255
INVOICE_PAYLOAD_LIMIT = 128
#: захист від випадково великої ціни в налаштуваннях
MAX_STARS_AMOUNT = 100_000_000

#: ключ FSM-даних: до якого купона повернути юзера після оплати
RETURN_COUPON_KEY = "vip_return_coupon_id"

#: тексти відмови у pre_checkout_query (ліміт Telegram — 255 символів)
REJECT_UNKNOWN_PLAN = "Такого тарифу більше немає. Оновіть список тарифів і спробуйте ще раз."
REJECT_WRONG_CURRENCY = "Оплата у цьому боті можлива лише в Telegram Stars ⭐."
REJECT_BAD_AMOUNT = "Сума оплати некоректна. Спробуйте створити інвойс заново."


# --------------------------------------------------------------------------- #
#  Тексти екранів VIP
# --------------------------------------------------------------------------- #

def vip_status_text(
    user: User,
    *,
    vip_total: int,
    common_total: int,
    settings: Settings | None = None,
) -> str:
    """Статус VIP-підписки юзера та скільки купонів він бачить."""
    config = settings or get_settings()
    lines = ["⭐ <b>VIP-статус</b>", ""]

    if user.vip_is_unlimited:
        lines.append("👑 VIP активний <b>безстроково</b>.")
    elif user.has_active_vip():
        expiry = user.vip_expires_at
        assert expiry is not None
        lines.append(
            f"👑 VIP активний до <b>{format_date(expiry, config)}</b> "
            f"(залишилось {days_left(expiry)} дн.)."
        )
    else:
        lines.append("🔓 VIP-підписки немає — VIP-ексклюзиви показуються без промокодів.")

    lines.extend(
        [
            "",
            f"🎁 Звичайних купонів у базі: <b>{common_total}</b>",
            f"⭐ VIP-ексклюзивних купонів: <b>{vip_total}</b>",
        ]
    )
    if not user.has_active_vip():
        lines.extend(["", f"Оформити VIP можна кнопками нижче — від <b>{config.VIP_PRICE_1M}</b> ⭐."])
    else:
        lines.extend(["", "Новий тариф додасть дні до чинної підписки — залишок не зникає."])
    return "\n".join(lines)


def vip_plans_text(
    settings: Settings | None = None,
    *,
    user: User | None = None,
    coupon: Coupon | None = None,
) -> str:
    """Список тарифів з цінами у ⭐ та пояснення, що відкриває VIP."""
    config = settings or get_settings()
    lines = ["⭐ <b>Тарифи VIP-підписки</b>", ""]
    for plan in PLAN_ORDER:
        lines.append(f"• {PLAN_TITLES.get(plan, 'VIP')} — <b>{config.vip_price(plan)}</b> ⭐")

    lines.extend(
        [
            "",
            "Що відкриває VIP:",
            "• ексклюзивні промокоди з реальними кодами;",
            "• посилання магазинів у закритих картках купонів;",
            "",
            "Оплата у Telegram Stars (XTR) — без зовнішніх платіжних систем.",
            "Натисніть кнопку тарифу, щоб відкрився платіжний інвойс.",
        ]
    )

    if coupon is not None:
        lines.extend(
            ["", f"Купон: <b>{escape_html(coupon.brand_name)}</b> — {escape_html(clip(coupon.title, 120))}"]
        )

    if user is not None and user.has_active_vip():
        if user.vip_is_unlimited:
            lines.extend(["", "👑 У вас уже безстроковий VIP — нова оплата лише продовжує його."])
        else:
            expiry = user.vip_expires_at
            assert expiry is not None
            lines.extend(
                [
                    "",
                    f"⏳ Наразі VIP дійсний до <b>{format_date(expiry, config)}</b> — "
                    "нові дні буде додано до цієї дати.",
                ]
            )
    return "\n".join(lines)


def vip_info_text(settings: Settings | None = None) -> str:
    """Порівняльна довідка про тарифи (без списання коштів)."""
    config = settings or get_settings()
    lines = ["ℹ️ <b>Що входить у VIP</b>", ""]
    for plan in PLAN_ORDER:
        price = config.vip_price(plan)
        days = config.vip_days(plan)
        duration = "безстроково" if days is None else f"{int(days)} днів"
        lines.append(f"• {PLAN_TITLES.get(plan, 'VIP')} — <b>{price}</b> ⭐ ({duration})")
    lines.extend(
        [
            "",
            "Усі тарифи дають однаковий доступ — різниця лише у тривалості.",
            "VIP не автопродовжується: дні додаються лише після оплати.",
            "",
            "⚠️ Повернення Stars можливе лише через підтримку Telegram і тільки "
            "протягом кількох днів після оплати.",
        ]
    )
    return "\n".join(lines)


def plan_details_text(plan: VipPlan, settings: Settings | None = None) -> str:
    """Опис конкретного тарифу VIP."""
    config = settings or get_settings()
    price = config.vip_price(plan)
    days = config.vip_days(plan)
    duration = "безстроково" if days is None else f"{int(days)} днів"
    return "\n".join(
        [
            f"⭐ <b>{plan_button_label(plan, price)}</b>",
            "",
            f"Тривалість: <b>{duration}</b>",
            "Що входить:",
            "• всі VIP-ексклюзивні промокоди з реальними кодами;",
            "• першими — акції з найбільшими знижками;",
            "• жодної реклами в повідомленнях.",
            "",
            f"Оплата: <b>{price}</b> ⭐ одним платежем, без автопродовження.",
        ]
    )


# --------------------------------------------------------------------------- #
#  Дані платіжного інвойса
# --------------------------------------------------------------------------- #

def invoice_title(plan: VipPlan, settings: Settings | None = None) -> str:
    """``title`` інвойса — Telegram вимагає 1–32 символи."""
    _config = settings or get_settings()
    title = f"VIP · {PLAN_TITLES.get(plan, 'підписка')}".strip()
    return title[:INVOICE_TITLE_LIMIT]


def invoice_description(plan: VipPlan, settings: Settings | None = None) -> str:
    """``description`` інвойса (1–255 символів): що і на скільки купується."""
    config = settings or get_settings()
    price = config.vip_price(plan)
    days = config.vip_days(plan)
    duration = "безстроково" if days is None else f"{int(days)} днів"
    text = (
        f"VIP-підписка на {duration}: ексклюзивні промокоди з реальними кодами "
        f"та посилання магазинів. Ціна — {price} Telegram Stars."
    )
    return " ".join(text.split())[:INVOICE_DESCRIPTION_LIMIT]


def invoice_payload(plan: VipPlan) -> str:
    """``payload`` інвойса: ``vip_1m`` / ``vip_3m`` / ``vip_forever``."""
    payload = plan.payload
    if not payload.startswith(PAYLOAD_PREFIX):
        payload = f"{PAYLOAD_PREFIX}{plan.value}"
    return payload[:INVOICE_PAYLOAD_LIMIT]


def invoice_prices(plan: VipPlan, settings: Settings | None = None) -> list[LabeledPrice]:
    """Ціна в ⭐. Для Stars Bot API дозволяє рівно один ``LabeledPrice``."""
    config = settings or get_settings()
    price = int(config.vip_price(plan))
    label = f"VIP-підписка · {PLAN_TITLES.get(plan, 'підписка')} · {price} ⭐"
    return [LabeledPrice(label=label[:255], amount=price)]


def invoice_kwargs(plan: VipPlan, settings: Settings | None = None) -> dict[str, Any]:
    """Готовий набір аргументів для ``answer_invoice``/``SendInvoice``.

    ``provider_token`` — порожній рядок: саме так Bot API позначає оплату
    Telegram Stars (XTR). ``reply_markup`` свідомо немає: якщо в інвойсі власна
    клавіатура, першою кнопкою обов'язково має бути кнопка оплати, тому
    нехай Telegram сам намалює «Pay N ⭐».
    """
    config = settings or get_settings()
    return {
        "title": invoice_title(plan, config),
        "description": invoice_description(plan, config),
        "payload": invoice_payload(plan),
        "provider_token": PROVIDER_TOKEN_STARS,
        "currency": STARS_CURRENCY,
        "prices": invoice_prices(plan, config),
    }


async def send_vip_invoice(
    plan: VipPlan,
    *,
    message: Message | None = None,
    bot: Any = None,
    chat_id: int | None = None,
    settings: Settings | None = None,
) -> bool:
    """Надсилає інвойс Stars: ``message.answer_invoice`` або ``SendInvoice``.

    Повертає ``False``, якщо Telegram відмовив (наприклад, бот не може
    надсилати повідомлення в цей чат) — помилка логується, юзер отримує
    зрозуміле пояснення.
    """
    kwargs = invoice_kwargs(plan, settings)
    try:
        if message is not None:
            await message.answer_invoice(**kwargs)
        elif bot is not None and chat_id is not None:
            await bot(SendInvoice(chat_id=int(chat_id), **kwargs))
        else:
            raise ValueError("send_vip_invoice: потрібне message або (bot + chat_id)")
        logger.info(
            "Інвойс Stars: chat=%s plan=%s price=%s payload=%s",
            chat_id if chat_id is not None else (message.chat.id if message else "?"),
            plan.value,
            kwargs["prices"][0].amount,
            kwargs["payload"],
        )
        return True
    except TelegramBadRequest as exc:
        logger.error("Не вдалося надіслати інвойс для тарифу %s: %s", plan.value, exc)
        if message is not None:
            await answer_html(
                message,
                "😔 Не вдалося відкрити вікно оплати. Спробуйте ще раз за хвилинку "
                "або оберіть інший тариф.",
            )
        return False


# --------------------------------------------------------------------------- #
#  Обробка успішної оплати (БД)
# --------------------------------------------------------------------------- #

#: можливі результати обробки платежу
STATUS_GRANTED = "granted"
STATUS_DUPLICATE = "duplicate"
STATUS_UNKNOWN_PLAN = "unknown_plan"
STATUS_NO_USER = "user_not_found"


@dataclass(slots=True)
class PaymentOutcome:
    """Результат обробки ``successful_payment``.

    ``status`` — один із ``granted`` / ``duplicate`` / ``unknown_plan`` /
    ``user_not_found``. ``granted`` означає, що VIP нараховано саме цьому
    виклику; ``duplicate`` — такий ``telegram_payment_charge_id`` уже оброблено.
    """

    status: str
    stars: int
    plan: VipPlan | None = None
    user_id: int | None = None
    charge_id: str = ""
    payment_id: int | None = None
    expires_at: datetime | None = None
    previous_expires_at: datetime | None = None

    @property
    def granted(self) -> bool:
        return self.status == STATUS_GRANTED

    @property
    def is_unlimited(self) -> bool:
        """Безстроковий VIP: статус увімкнено, а дата закінчення відсутня."""
        return self.granted and self.plan is VipPlan.FOREVER

    @property
    def was_extended(self) -> bool:
        """Чи був у юзера активний VIP до цього платежу (тобто підписка подовжена)."""
        return self.granted and self.previous_expires_at is not None


async def process_star_payment(
    session: AsyncSession,
    *,
    tg_id: int,
    invoice_payload: str,
    telegram_payment_charge_id: str,
    amount_stars: int,
    currency: str = STARS_CURRENCY,
) -> PaymentOutcome:
    """Записує платіж і нараховує VIP у межах однієї сесії БД.

    Порядок дій:
        1. знайти юзера (без нього платіж не записати — зовнішній ключ);
        2. перевірити, чи цей ``telegram_payment_charge_id`` уже оброблено;
        3. зберегти платіж (:func:`database.requests.create_payment`
           ідемпотентний);
        4. нарахувати VIP, лише якщо payload — відомий тариф, а валюта — XTR.
    """
    user = await get_user_by_tg_id(session, int(tg_id))
    if user is None:
        logger.error("Платіж %s від невідомого юзера tg_id=%s", telegram_payment_charge_id, tg_id)
        return PaymentOutcome(
            status=STATUS_NO_USER,
            stars=int(amount_stars),
            charge_id=str(telegram_payment_charge_id),
        )

    moment = utcnow()
    previous_expires_at = (
        user.vip_expires_at
        if user.is_vip and user.vip_expires_at is not None and user.vip_expires_at > moment
        else None
    )
    plan = VipPlan.parse(invoice_payload)

    existing = await get_payment_by_charge_id(session, str(telegram_payment_charge_id))
    if existing is not None:
        logger.warning(
            "Платіж %s уже оброблено раніше — VIP не нараховується повторно",
            telegram_payment_charge_id,
        )
        return PaymentOutcome(
            status=STATUS_DUPLICATE,
            stars=int(amount_stars),
            plan=plan,
            user_id=int(user.id),
            charge_id=str(telegram_payment_charge_id),
            expires_at=user.vip_expires_at,
            previous_expires_at=previous_expires_at,
        )

    payment, created = await create_payment_once(
        session,
        user_id=int(user.id),
        amount_stars=int(amount_stars),
        payload=str(invoice_payload or "")[:255],
        telegram_payment_charge_id=str(telegram_payment_charge_id),
    )
    if not created:
        logger.warning(
            "Платіж %s став дублікатом під час обробки — VIP не нараховується повторно",
            telegram_payment_charge_id,
        )
        return PaymentOutcome(
            status=STATUS_DUPLICATE,
            stars=int(amount_stars),
            plan=plan,
            user_id=int(user.id),
            charge_id=str(telegram_payment_charge_id),
            expires_at=user.vip_expires_at,
            previous_expires_at=previous_expires_at,
        )

    if plan is None or str(currency).upper() != STARS_CURRENCY:
        logger.error(
            "Платіж %s записано, але VIP не активовано: payload=%r currency=%r",
            telegram_payment_charge_id,
            invoice_payload,
            currency,
        )
        return PaymentOutcome(
            status=STATUS_UNKNOWN_PLAN,
            stars=int(amount_stars),
            plan=plan,
            user_id=int(user.id),
            charge_id=str(telegram_payment_charge_id),
            payment_id=int(payment.id),
            expires_at=user.vip_expires_at,
            previous_expires_at=previous_expires_at,
        )

    expected_price = int(get_settings().vip_price(plan))
    if plan is not VipPlan.FOREVER and int(amount_stars) < expected_price:
        # ціну могли змінити в .env, поки інвойс уже показано юзеру. Гроші
        # зараховано, тому VIP нараховуємо, але сигналимо в лог для перевірки.
        logger.warning(
            "Сума платежу %s (%s ⭐) менша за поточну ціну тарифу %s (%s ⭐) — VIP нараховано",
            telegram_payment_charge_id,
            amount_stars,
            plan.value,
            expected_price,
        )

    user = await grant_vip(session, user, plan, commit=False)
    logger.info(
        "VIP активовано: tg_id=%s plan=%s stars=%s charge_id=%s expires_at=%s",
        user.tg_id,
        plan.value,
        amount_stars,
        telegram_payment_charge_id,
        user.vip_expires_at,
    )
    return PaymentOutcome(
        status=STATUS_GRANTED,
        stars=int(amount_stars),
        plan=plan,
        user_id=int(user.id),
        charge_id=str(telegram_payment_charge_id),
        payment_id=int(payment.id),
        expires_at=user.vip_expires_at,
        previous_expires_at=previous_expires_at,
    )


# --------------------------------------------------------------------------- #
#  Тексти про результат оплати
# --------------------------------------------------------------------------- #

def payment_success_text(outcome: PaymentOutcome, settings: Settings | None = None) -> str:
    """Повідомлення про успішне оформлення VIP-підписки."""
    config = settings or get_settings()
    plan = outcome.plan if outcome.plan is not None else VipPlan.ONE_MONTH
    lines = ["🎉 <b>VIP-підписку активовано!</b>", ""]
    lines.append(f"Тариф: <b>{plan_button_label(plan, config.vip_price(plan))}</b>")
    lines.append(f"Списано: <b>{int(outcome.stars)}</b> ⭐")

    if outcome.is_unlimited:
        lines.append("Дійсність: <b>безстроково</b> 👑")
    elif outcome.expires_at is not None:
        lines.append(
            f"Дійсний до: <b>{format_date(outcome.expires_at, config)}</b> "
            f"({days_left(outcome.expires_at)} дн.)"
        )
        if outcome.was_extended and outcome.previous_expires_at is not None:
            lines.append(
                f"⏳ Дні додано до чинної підписки (раніше діяла до "
                f"{format_date(outcome.previous_expires_at, config)})."
            )

    lines.extend(
        [
            "",
            "Тепер доступні всі VIP-ексклюзиви з реальними промокодами.",
            "Якщо код не спрацював — скопіюйте ще раз: зайві пробіли ламають його.",
        ]
    )
    return "\n".join(lines)


def payment_duplicate_text(outcome: PaymentOutcome, settings: Settings | None = None) -> str:
    """Такий платіж уже оброблено — повторної активації не було."""
    config = settings or get_settings()
    lines = ["ℹ️ <b>Цей платіж уже оброблено</b>", ""]
    lines.append(f"Платіж <code>{escape_html(outcome.charge_id)}</code> є в історії — "
                 "VIP нараховувати повторно не потрібно.")
    if outcome.expires_at is not None:
        lines.append(f"Наразі VIP дійсний до <b>{format_date(outcome.expires_at, config)}</b>.")
    elif outcome.plan is VipPlan.FOREVER:
        lines.append("VIP активний <b>безстроково</b> 👑")
    lines.extend(["", "Якщо ви платили двічі й хочете розібратися — напишіть у підтримку."])
    return "\n".join(lines)


def payment_unknown_text(settings: Settings | None = None) -> str:
    """Платіж зараховано, але тариф впізнати не вдалося."""
    _config = settings or get_settings()
    return "\n".join(
        [
            "💳 <b>Платіж зараховано, але VIP не увімкнено автоматично</b>",
            "",
            "Ми не впізнали тариф у платіжі — це не ваша помилка.",
            "Платіж збережено; напишіть у підтримку, і ми увімкнемо підписку вручну.",
        ]
    )


# --------------------------------------------------------------------------- #
#  Збірка екранів
# --------------------------------------------------------------------------- #

async def _vip_status_render(
    session: AsyncSession,
    user: User,
    settings: Settings,
) -> tuple[str, InlineKeyboardMarkup]:
    """Статус VIP + клавіатура: тарифи або «продовжити» + топ-купони."""
    _total, vip_total, common_total, _categories = await counters(session)
    text = vip_status_text(user, vip_total=vip_total, common_total=common_total, settings=settings)

    if user.has_active_vip():
        extra = [
            InlineKeyboardButton(
                text=BTN_TOP_VIP,
                callback_data=CouponsPageCB(source=SOURCE_TOP, page=1).pack(),
            ),
            InlineKeyboardButton(text="⭐ Продовжити VIP", callback_data=VipPlansCB().pack()),
        ]
        return text, back_to_menu_keyboard(extra=extra)
    return text, vip_plans_keyboard(settings.vip_prices)


def _after_payment_keyboard(coupon_id: int) -> InlineKeyboardMarkup:
    """Клавіатура після оплати: топ VIP-купонів (+ повернення до купона) і меню."""
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                text=BTN_TOP_VIP,
                callback_data=CouponsPageCB(source=SOURCE_TOP, page=1).pack(),
            )
        ]
    ]
    if int(coupon_id) > 0:
        rows.append(
            [
                InlineKeyboardButton(
                    text=BTN_BACK_TO_COUPON,
                    callback_data=CouponOpenCB(coupon_id=int(coupon_id)).pack(),
                )
            ]
        )
    rows.append([InlineKeyboardButton(text=BTN_MAIN_MENU, callback_data=MenuCB().pack())])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _resolve_plan_or_none(raw: str | None, settings: Settings) -> VipPlan | None:
    """Безпечне перетворення ``plan``/``payload`` у тариф (``None``, якщо сміття)."""
    try:
        return settings.resolve_plan(raw)
    except (ValueError, TypeError):
        return VipPlan.parse(raw)


# --------------------------------------------------------------------------- #
#  Екрани VIP: статус, «за́мок» під купоном, тарифи, довідка
# --------------------------------------------------------------------------- #

@router.message(F.text == BTN_MY_VIP)
async def show_my_vip(message: Message, state: FSMContext) -> None:
    """«⭐ Мій VIP-статус»: показуємо поточний статус і ціну закінчення."""
    await state.clear()
    user, _is_new = await load_user(message)
    settings = get_settings()
    async with session_scope() as session:
        text, markup = await _vip_status_render(session, user, settings)
    await answer_html(message, text, markup)


@router.message(Command("vip"))
async def handle_vip_command(message: Message, state: FSMContext) -> None:
    """``/vip`` — те саме, що кнопка «⭐ Мій VIP-статус»."""
    await show_my_vip(message, state)


@router.callback_query(VipGateCB.filter())
async def on_vip_gate(callback: CallbackQuery, callback_data: VipGateCB) -> None:
    """Кнопка «купити VIP» під закритою карткою — пропонуємо тарифи тут само."""
    settings = get_settings()
    coupon_id = int(callback_data.coupon_id or 0)
    coupon: Coupon | None = None
    if coupon_id > 0:
        async with session_scope() as session:
            coupon = await get_coupon_by_id(session, coupon_id)

    lines = [
        "⭐ <b>VIP-підписка</b>",
        "",
        "Промокод і посилання приховані: це ексклюзив для VIP-користувачів.",
        "Оберіть тариф — оплата у Telegram Stars, без зовнішніх систем:",
    ]
    if coupon is not None:
        lines.extend(
            ["", f"Купон: <b>{escape_html(coupon.brand_name)}</b> — {escape_html(clip(coupon.title, 120))}"]
        )

    markup = vip_gate_keyboard(coupon, prices=settings.vip_prices)
    await edit_or_answer(callback, "\n".join(lines), markup)
    await callback.answer()


@router.callback_query(VipPlansCB.filter())
async def on_vip_plans(callback: CallbackQuery, callback_data: VipPlansCB) -> None:
    """Список тарифів: 1 місяць / 3 місяці / назавжди з цінами у ⭐."""
    settings = get_settings()
    user, _is_new = await load_user(callback)
    coupon_id = int(callback_data.coupon_id or 0)
    coupon: Coupon | None = None
    if coupon_id > 0:
        async with session_scope() as session:
            coupon = await get_coupon_by_id(session, coupon_id)

    text = vip_plans_text(settings, user=user, coupon=coupon)
    markup = vip_plans_keyboard(settings.vip_prices, coupon_id=coupon_id)
    await edit_or_answer(callback, text, markup)
    await callback.answer()


@router.callback_query(VipPlansInfoCB.filter())
async def on_vip_plans_info(callback: CallbackQuery, callback_data: VipPlansInfoCB) -> None:
    """Довідка про тарифи — без створення інвойса."""
    settings = get_settings()
    coupon_id = int(callback_data.coupon_id or 0)
    markup = vip_info_keyboard(settings.vip_prices, coupon_id=coupon_id)
    await edit_or_answer(callback, vip_info_text(settings), markup)
    await callback.answer()


@router.callback_query(VipPlanDetailsCB.filter())
async def on_vip_plan_details(callback: CallbackQuery, callback_data: VipPlanDetailsCB) -> None:
    """Деталі обраного тарифу + кнопка оплати."""
    settings = get_settings()
    plan = _resolve_plan_or_none(callback_data.plan, settings)
    if plan is None:
        await callback.answer(REJECT_UNKNOWN_PLAN, show_alert=True)
        return
    markup = vip_plan_details_keyboard(plan, settings.vip_price(plan))
    await edit_or_answer(callback, plan_details_text(plan, settings), markup)
    await callback.answer()


# --------------------------------------------------------------------------- #
#  Оплата у Telegram Stars
# --------------------------------------------------------------------------- #

@router.callback_query(VipPayCB.filter())
async def on_vip_pay(callback: CallbackQuery, callback_data: VipPayCB, state: FSMContext) -> None:
    """Кнопка тарифу: створюємо платіжний інвойс у Telegram Stars (XTR).

    Обов'язкові параметри: ``currency="XTR"``, ``provider_token=""`` і рівно
    один ``LabeledPrice`` з ціною у ⭐. ``payload`` — короткий ідентифікатор
    тарифу (``vip_1m`` / ``vip_3m`` / ``vip_forever``): саме за ним тариф
    впізнається у ``successful_payment``.
    """
    settings = get_settings()
    plan = _resolve_plan_or_none(callback_data.plan, settings)
    if plan is None:
        logger.warning("Невідомий тариф у кнопці оплати: %r", callback_data.plan)
        await callback.answer(REJECT_UNKNOWN_PLAN, show_alert=True)
        return

    price = int(settings.vip_price(plan))
    if price <= 0 or price > MAX_STARS_AMOUNT:
        logger.error("Ціна тарифу %s некоректна: %s ⭐", plan.value, price)
        await callback.answer("Ціна тарифу налаштована некоректно — напишіть у підтримку.", show_alert=True)
        return

    user, _is_new = await load_user(callback)
    if plan is not VipPlan.FOREVER and user.vip_is_unlimited:
        await callback.answer("У вас уже безстроковий VIP 👑", show_alert=True)
        return

    # пам'ятаємо, до якого купона повернути юзера після успішної оплати
    coupon_id = int(callback_data.coupon_id or 0)
    await state.update_data({RETURN_COUPON_KEY: coupon_id})

    chat_id = int(callback.message.chat.id) if callback.message is not None else int(callback.from_user.id)
    sent = await send_vip_invoice(
        plan,
        message=callback.message,
        bot=callback.bot,
        chat_id=chat_id,
        settings=settings,
    )
    if sent:
        await callback.answer(f"Рахунок створено — підтвердіть {price} ⭐ у віконці оплати", cache_time=3)
    else:
        await callback.answer("Не вдалося створити рахунок. Спробуйте ще раз за хвилинку.", show_alert=True)


@router.pre_checkout_query()
async def on_pre_checkout_query(pre_checkout_query: PreCheckoutQuery) -> None:
    """Підтвердження платежу. Telegram чекає відповіді не довше 10 секунд."""
    settings = get_settings()
    currency = str(pre_checkout_query.currency or "").upper()
    if currency != STARS_CURRENCY:
        logger.warning(
            "Інвойс у валюті %s замість %s (payload=%r)",
            currency,
            STARS_CURRENCY,
            pre_checkout_query.invoice_payload,
        )
        await pre_checkout_query.answer(ok=False, error_message=REJECT_WRONG_CURRENCY)
        return

    plan = _resolve_plan_or_none(pre_checkout_query.invoice_payload, settings)
    if plan is None:
        logger.warning("Невідомий payload інвойса: %r", pre_checkout_query.invoice_payload)
        await pre_checkout_query.answer(ok=False, error_message=REJECT_UNKNOWN_PLAN)
        return

    amount = int(pre_checkout_query.total_amount)
    if amount <= 0 or amount > MAX_STARS_AMOUNT:
        logger.warning("Некоректна сума інвойса: %s ⭐ (тариф %s)", amount, plan.value)
        await pre_checkout_query.answer(ok=False, error_message=REJECT_BAD_AMOUNT)
        return

    expected = int(settings.vip_price(plan))
    if amount != expected:
        # ціну могли змінити в .env, поки інвойс уже відкритий у юзера: не відмовляємо
        logger.warning(
            "Сума в інвойсі (%s ⭐) не збігається з поточною ціною тарифу %s (%s ⭐)",
            amount,
            plan.value,
            expected,
        )

    await pre_checkout_query.answer(ok=True)
    logger.info(
        "pre_checkout підтверджено: tg_id=%s plan=%s amount=%s ⭐ payload=%r",
        pre_checkout_query.from_user.id if pre_checkout_query.from_user else "?",
        plan.value,
        amount,
        pre_checkout_query.invoice_payload,
    )


@router.message(F.successful_payment)
async def handle_successful_payment(message: Message, state: FSMContext) -> None:
    """Успішна оплата: запис платежу в ``payments`` і активація VIP."""
    payment = message.successful_payment
    if payment is None:  # захист: фільтр обіцяє payment, але раптом порожньо
        logger.warning("Повідомлення з successful_payment, але об'єкт не прийшов")
        return

    settings = get_settings()
    user, _is_new = await load_user(message)

    async with session_scope() as session:
        outcome = await process_star_payment(
            session,
            tg_id=int(user.tg_id),
            invoice_payload=str(payment.invoice_payload),
            telegram_payment_charge_id=str(payment.telegram_payment_charge_id),
            amount_stars=int(payment.total_amount),
            currency=str(payment.currency),
        )

    coupon_id = 0
    try:
        coupon_id = int((await state.get_data()).get(RETURN_COUPON_KEY) or 0)
        await state.update_data({RETURN_COUPON_KEY: 0})
    except Exception:  # noqa: BLE001 — FSM не повинен ламати обробку оплати
        logger.debug("Не вдалося прочитати FSM-ключ %s", RETURN_COUPON_KEY, exc_info=True)

    if outcome.status == STATUS_GRANTED:
        text, markup = payment_success_text(outcome, settings), _after_payment_keyboard(coupon_id)
    elif outcome.status == STATUS_DUPLICATE:
        text, markup = payment_duplicate_text(outcome, settings), _after_payment_keyboard(0)
    elif outcome.status == STATUS_UNKNOWN_PLAN:
        text, markup = payment_unknown_text(settings), back_to_menu_keyboard()
    else:
        logger.error("Платіж %s не пов'язано з юзером tg_id=%s", outcome.charge_id, user.tg_id)
        text, markup = payment_unknown_text(settings), back_to_menu_keyboard()

    await answer_html(message, text, markup)
