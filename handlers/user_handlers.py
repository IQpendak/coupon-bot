"""Користувацькі хендлери: ``/start``, категорії, пошук бренду, VIP-статус.

Як усе пов'язано:
    * текстове Reply-меню повертає звичайне повідомлення, тому розділи
      розпізнаються за точними мітками з :mod:`keyboards.builders`;
    * пошук реалізований через FSM (:class:`SearchUserStates`): після натискання
      «🔍 Пошук бренду» бот чекає назву магазину, шукає по всіх текстових полях
      (``LIKE`` з екрануванням і регістровими варіантами у
      ``database.requests._contains_any`` — аналог ``ilike`` для SQLite) і
      показує результат з пагінацією;
    * стан FSM навмисно залишається активним після показу результатів: рядок
      пагінації не несе текст запиту (ліміт Telegram на ``callback_data`` —
      64 байти), тому запит зберігається у FSM-даних. Стан скидається кнопкою
      «🏠 Головне меню» та командами ``/start``, ``/menu``, ``/cancel``;
    * картка купона «зачиняється», якщо ``coupon.is_vip``, а у юзера немає
      активного VIP: промокод і посилання не показуються взагалі.

Хендлерам не потрібна DI-мідлвар: кожен відкриває коротку сесію БД через
:func:`database.session.session_scope` (мідлварі підключиться окремим кроком).
"""

from __future__ import annotations

import logging
from typing import Any

from aiogram import F, Router
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardMarkup,
    Message,
)
from sqlalchemy.ext.asyncio import AsyncSession

from config import Settings, get_settings
from database.models import Coupon, User
from database.requests import (
    count_coupons,
    get_coupon_by_id,
    list_brands,
    list_categories,
    search_coupons,
)
from database.session import session_scope
from handlers.common import (
    answer_html as _answer,
    counters as _counters,
    days_left as _days_left,
    edit_or_answer as _edit_or_answer,
    escape_html as _escape,
    format_date as _format_date,
    load_user as _load_user,
)
from keyboards.builders import (
    BTN_CATEGORIES,
    BTN_CANCEL,
    BTN_MAIN_MENU,
    BTN_MY_VIP,
    BTN_SEARCH,
    BTN_TOP_VIP,
    CATEGORY_PAGE_SIZE,
    MAX_BRAND_KEY_CHARS,
    PAGE_SIZE,
    SOURCE_CATEGORY,
    SOURCE_SEARCH,
    SOURCE_TOP,
    VALID_SOURCES,
    BrandPickCB,
    CategoriesPageCB,
    CategoryCB,
    CouponOpenCB,
    CouponsPageCB,
    MenuCB,
    Pagination,
    back_to_menu_keyboard,
    brand_suggestions_keyboard,
    categories_keyboard,
    clip,
    coupon_card_keyboard,
    coupons_list_keyboard,
    is_menu_text,
    main_menu_keyboard,
    safe_http_url,
    search_prompt_keyboard,
    unfold_cb_value,
)

logger = logging.getLogger(__name__)

router = Router(name="user")

__all__ = [
    "MAX_QUERY_LENGTH",
    "MIN_QUERY_LENGTH",
    "SEARCH_QUERY_KEY",
    "SearchUserStates",
    "coupon_card_text",
    "help_text",
    "menu_text",
    "router",
    "start_text",
]

# --------------------------------------------------------------------------- #
#  FSM пошуку
# --------------------------------------------------------------------------- #


class SearchUserStates(StatesGroup):
    """Пошук бренду: ``waiting_for_query`` — чекаємо назву магазину."""

    waiting_for_query = State()


#: ключ FSM-даних, де лежить активний пошуковий запит
SEARCH_QUERY_KEY = "brand_query"
#: мінімальна та максимальна довжина пошукового запиту
MIN_QUERY_LENGTH = 2
MAX_QUERY_LENGTH = 60


# --------------------------------------------------------------------------- #
#  Допоміжні функції
# --------------------------------------------------------------------------- #


def _normalize_query(raw: str | None) -> str:
    """Прибирає зайві пробіли, зайві символи та обмежує довжину запиту."""
    value = " ".join(str(raw or "").split())
    return value[:MAX_QUERY_LENGTH].strip()


def _resolve_search_query(key: str, state_data: dict[str, Any]) -> str:
    """Пошуковий запит для сторінки: спочатку з ``callback_data``, потім з FSM."""
    from_cb = unfold_cb_value(key).strip()
    if from_cb:
        return from_cb
    stored = state_data.get(SEARCH_QUERY_KEY)
    return str(stored or "").strip()


# --------------------------------------------------------------------------- #
#  Тексти повідомлень
# --------------------------------------------------------------------------- #


def coupon_card_text(
    coupon: Coupon,
    *,
    allow_vip: bool,
    settings: Settings | None = None,
    vip_total: int | None = None,
) -> str:
    """HTML картки купона.

    Якщо ``coupon.is_vip`` і ``allow_vip is False`` — реальні ``promocode`` та
    ``goto_link`` не виводяться взагалі (їх не можна ані скопіювати, ані
    перейти): показується заголовок із 🔒 та заклик оформити VIP.
    """
    config = settings or get_settings()
    locked = bool(coupon.is_vip) and not allow_vip
    lines: list[str] = []

    if locked:
        lines.append(f"🔒 <b>{_escape(coupon.brand_name)}</b> — ексклюзивний VIP-промокод")
    else:
        mark = "⭐" if coupon.is_vip else "🎁"
        lines.append(f"{mark} <b>{_escape(coupon.brand_name)}</b>")

    lines.append(f"🏷 <i>{_escape(clip(coupon.title, 240))}</i>")

    description = str(coupon.description or "").strip()
    if description:
        lines.append(f"📝 {_escape(clip(description, 320))}")

    discount = str(coupon.discount or "").strip()
    if discount:
        lines.append(f"🔻 Знижка: <b>{_escape(clip(discount, 48))}</b>")

    if coupon.category:
        lines.append(f"📂 Категорія: {_escape(coupon.category)}")

    lines.append(f"⏳ Дійсний до: {_format_date(coupon.date_end, config)}")

    if locked:
        lines.append("")
        lines.append("🔐 Промокод і посилання приховано — це VIP-ексклюзив.")
        if vip_total is not None:
            lines.append(f"У VIP-підписці доступно ексклюзивних купонів: <b>{int(vip_total)}</b>.")
        lines.append("Оформи підписку — кнопки тарифів є у цьому повідомленні.")
    else:
        promocode = str(coupon.promocode or "").strip()
        if promocode:
            lines.append(f"💳 Промокод: <code>{_escape(promocode)}</code> — натисніть, щоб скопіювати")
        else:
            lines.append("💳 Код не потрібен — знижка активується за посиланням")
        link = safe_http_url(coupon.goto_link)
        if link:
            lines.append(f'🔗 <a href="{_escape(link)}">Перейти в магазин</a>')

    lines.append(f"<i>ID купона: {coupon.id}</i>")
    return "\n".join(lines)


def start_text(
    user: User,
    *,
    is_new: bool,
    total: int,
    vip_total: int,
    categories_total: int,
    settings: Settings | None = None,
) -> str:
    """Привітання після ``/start`` з короткою інструкцією та лічильниками."""
    config = settings or get_settings()
    name = _escape(user.display_name or "друже")
    lines = [
        f"👋 Привіт, <b>{name}</b>!",
        "Я зібрав актуальні промокоди та знижки перевірених магазинів.",
        "",
    ]
    if is_new:
        lines.extend(["🆕 Вас зареєстровано — можна одразу шукати купони.", ""])

    lines.extend(
        [
            f"🎁 У базі зараз: <b>{total}</b> активних купонів, "
            f"<b>{vip_total}</b> з них VIP-ексклюзивні, категорій: <b>{categories_total}</b>.",
            "",
            f"• {BTN_SEARCH} — напишіть назву магазину (наприклад <code>iHerb</code> або <code>Foxtrot</code>)",
            f"• {BTN_CATEGORIES} — купони за категоріями",
            f"• {BTN_TOP_VIP} — найбільші знижки для VIP",
            f"• {BTN_MY_VIP} — статус підписки та тарифи",
            "",
            f"Ціна VIP: від <b>{config.VIP_PRICE_1M}</b> ⭐ за місяць (Telegram Stars).",
        ]
    )
    return "\n".join(lines)


def menu_text(
    *,
    total: int,
    vip_total: int,
    categories_total: int,
    settings: Settings | None = None,
) -> str:
    """Коротке нагадування про розділи меню."""
    config = settings or get_settings()
    return "\n".join(
        [
            "🏠 <b>Головне меню</b>",
            "",
            f"🎁 Активних купонів: <b>{total}</b> · VIP-ексклюзивних: <b>{vip_total}</b>",
            f"📂 Категорій: <b>{categories_total}</b>",
            "",
            f"{BTN_SEARCH} · {BTN_CATEGORIES}",
            f"{BTN_TOP_VIP} · {BTN_MY_VIP}",
            "",
            f"VIP — від <b>{config.VIP_PRICE_1M}</b> ⭐.",
        ]
    )


def help_text(settings: Settings | None = None) -> str:
    """Довідка про команди бота."""
    config = settings or get_settings()
    return "\n".join(
        [
            "❓ <b>Як користуватися ботом</b>",
            "",
            "<b>Команди</b>",
            "<code>/start</code> — перезавантажити меню",
            "<code>/menu</code> — показати головне меню",
            "<code>/search &lt;бренд&gt;</code> — швидкий пошук одним рядком",
            "<code>/vip</code> — мій VIP-статус і тарифи",
            "<code>/help</code> — ця довідка",
            "<code>/cancel</code> — скасувати пошук",
            "",
            "<b>Що де</b>",
            f"{BTN_SEARCH} — введіть назву магазину, частину назви акції або сам промокод.",
            f"{BTN_CATEGORIES} — список категорій, у кожній своя пагінація.",
            f"{BTN_TOP_VIP} — VIP-ексклюзиви: без підписки видно опис, але не код.",
            f"{BTN_MY_VIP} — до якої дати активний VIP і скільки коштує продовження.",
            "",
            f"Тарифи: 1 місяць — <b>{config.VIP_PRICE_1M}</b> ⭐, "
            f"3 місяці — <b>{config.VIP_PRICE_3M}</b> ⭐, "
            f"назавжди — <b>{config.VIP_PRICE_FOREVER}</b> ⭐.",
        ]
    )


# --------------------------------------------------------------------------- #
#  Збірка повідомлень (текст + клавіатура) з даних БД
# --------------------------------------------------------------------------- #


def _list_footer(pagination: Pagination, *, allow_vip: bool) -> str:
    """Нижка списку купонів: кількість, сторінка, підказка про 🔒."""
    parts = [f"Знайдено: <b>{pagination.total_items}</b> · {pagination.label}"]
    if not allow_vip:
        parts.append("🔒 купони з ⭐ — ексклюзивні: код відкриється з VIP-підпискою")
    return "\n".join(parts)


async def _categories_render(
    session: AsyncSession,
    *,
    page: int,
    settings: Settings,
) -> tuple[str, InlineKeyboardMarkup]:
    """Список унікальних категорій із пагінацією."""
    categories = await list_categories(session, limit=500)
    if not categories:
        return (
            "📂 Категорій поки немає — синхронізація купонів ще не виконувалась "
            "або в базі лише купони без категорій.",
            back_to_menu_keyboard(),
        )
    pagination = Pagination.build(len(categories), page, CATEGORY_PAGE_SIZE)
    current = pagination.slice(categories)
    preview = ", ".join(f"{name} ({count})" for name, count in current[:4])
    text = "\n".join(
        [
            "📂 <b>Категорії купонів</b>",
            "",
            f"Усього категорій: <b>{len(categories)}</b> · {pagination.label}",
            f"Приклади: <i>{_escape(preview)}</i>",
            "",
            "Оберіть категорію — покажу актуальні купони з пагінацією.",
        ]
    )
    return text, categories_keyboard(categories, page=pagination.page)


async def _search_empty_render(
    session: AsyncSession,
    *,
    query: str,
    settings: Settings,
) -> tuple[str, InlineKeyboardMarkup]:
    """Нічого не знайдено: пропонуємо бренди зі списку."""
    brands = await list_brands(session, limit=CATEGORY_PAGE_SIZE)
    lines = [
        "🔍 <b>Нічого не знайшов</b>",
        "",
        f"За запитом <code>{_escape(query)}</code> активних купонів немає.",
        "",
        "Поради:",
        "• напишіть коротше слово (наприклад <code>rozetka</code> замість повної назви);",
        "• спробуйте назву категорії або сам промокод;",
        "• або оберіть магазин зі списку нижче.",
    ]
    if not brands:
        lines.append("")
        lines.append("У базі поки немає жодного купона.")
        return "\n".join(lines), back_to_menu_keyboard()
    return "\n".join(lines), brand_suggestions_keyboard(brands)


async def _coupon_list_render(
    session: AsyncSession,
    *,
    allow_vip: bool,
    source: str,
    key: str,
    page: int,
    settings: Settings,
    search_query: str | None = None,
) -> tuple[str, InlineKeyboardMarkup]:
    """Універсальна збірка списку купонів для трьох джерел.

    ``key`` — те, що кладемо у ``callback_data`` (індекс категорії або короткий
    пошуковий запит). Для пошуку існує окремий ``search_query``: довгий запит
    не вміщується у ліміт 64 байти, тому в ``callback_data`` він порожній, а
    шукати треба повним рядком із FSM-даних.
    """
    filters: dict[str, Any] = {}

    if source == SOURCE_TOP:
        filters["vip_only"] = True
        header = "🔥 <b>Топ VIP-купонів</b>"
    elif source == SOURCE_CATEGORY:
        categories = await list_categories(session, limit=500)
        index = int(key) if str(key).lstrip("-").isdigit() else -1
        if not 0 <= index < len(categories):
            text = (
                "📂 Цю категорію щойно оновлено — обери її ще раз зі свіжого списку."
            )
            return text, categories_keyboard(categories, page=1)
        category_name = categories[index][0]
        filters["category"] = category_name
        header = f"📂 <b>{_escape(category_name)}</b>"
    elif source == SOURCE_SEARCH:
        query = (search_query if search_query is not None else key).strip()
        if not query:
            return (
                "🔍 Активний пошук завершився. Натисніть «🔍 Пошук бренду» і введіть "
                "назву магазину ще раз.",
                back_to_menu_keyboard(),
            )
        filters["text"] = query
        header = f"🔍 <b>Результати пошуку:</b> <code>{_escape(query)}</code>"
    else:
        return "🤔 Невідоме джерело списку. Поверніться в меню.", back_to_menu_keyboard()

    total = await count_coupons(session, allow_vip=True, **filters)
    pagination = Pagination.build(total, page, PAGE_SIZE)

    if total == 0:
        if source == SOURCE_SEARCH:
            return await _search_empty_render(
                session,
                query=(search_query if search_query is not None else key).strip(),
                settings=settings,
            )
        return (
            f"{header}\n\nНаразі у цьому розділі немає активних купонів.",
            back_to_menu_keyboard(),
        )

    coupons = await search_coupons(
        session,
        limit=pagination.page_size,
        offset=pagination.offset,
        allow_vip=True,
        **filters,
    )
    lines = [header, "", _list_footer(pagination, allow_vip=allow_vip), ""]
    lines.append("Натисніть на купон, щоб побачити промокод і посилання 👇")
    text = "\n".join(lines)
    markup = coupons_list_keyboard(
        coupons,
        pagination=pagination,
        source=source,
        key=key,
        allow_vip=allow_vip,
    )
    return text, markup


async def _coupon_card_render(
    session: AsyncSession,
    *,
    coupon_id: int,
    allow_vip: bool,
    source: str,
    key: str,
    page: int,
    settings: Settings,
) -> tuple[str, InlineKeyboardMarkup]:
    """Картка купона: з кодом і посиланням або «зачинена» для не-VIP."""
    coupon = await get_coupon_by_id(session, int(coupon_id))
    if coupon is None:
        return (
            "🙁 Цей купон більше не доступний — синхронізація його вилучила. "
            "Оберіть інший зі списку.",
            back_to_menu_keyboard(),
        )
    if not coupon.is_active or coupon.is_expired():
        return (
            f"⌛️ Акцію <b>{_escape(coupon.brand_name)}</b> завершено — купон прихований.",
            back_to_menu_keyboard(),
        )

    accessible = coupon.is_visible_for(allow_vip)
    vip_total = await count_coupons(session, vip_only=True, allow_vip=True)
    text = coupon_card_text(coupon, allow_vip=allow_vip, settings=settings, vip_total=vip_total)
    markup = coupon_card_keyboard(
        coupon,
        accessible=accessible,
        source=source,
        key=key,
        page=page,
    )
    return text, markup


# --------------------------------------------------------------------------- #
#  Команди
# --------------------------------------------------------------------------- #


@router.message(CommandStart())
async def handle_start(message: Message, state: FSMContext) -> None:
    """``/start``: реєстрація юзера в БД, привітання та головне меню."""
    await state.clear()
    settings = get_settings()
    user, is_new = await _load_user(message)

    async with session_scope() as session:
        total, vip_total, _common_total, categories_total = await _counters(session)

    await _answer(
        message,
        start_text(
            user,
            is_new=is_new,
            total=total,
            vip_total=vip_total,
            categories_total=categories_total,
            settings=settings,
        ),
        main_menu_keyboard(),
    )
    if is_new:
        logger.info("Зареєстровано нового користувача: tg_id=%s", user.tg_id)


@router.message(Command("menu"))
async def handle_menu(message: Message, state: FSMContext) -> None:
    """``/menu`` — показати головне меню (скидає пошук)."""
    await state.clear()
    async with session_scope() as session:
        total, vip_total, _common_total, categories_total = await _counters(session)
    await _answer(
        message,
        menu_text(
            total=total,
            vip_total=vip_total,
            categories_total=categories_total,
            settings=get_settings(),
        ),
        main_menu_keyboard(),
    )


@router.message(Command("help"))
async def handle_help(message: Message, state: FSMContext) -> None:
    """``/help`` — довідка про команди та розділи."""
    await state.clear()
    await _answer(message, help_text(get_settings()), main_menu_keyboard())


@router.message(Command("cancel"))
async def handle_cancel(message: Message, state: FSMContext) -> None:
    """``/cancel`` — скасувати активний пошук."""
    active_state = await state.get_state()
    await state.clear()
    text = (
        "❌ Пошук скасовано."
        if active_state
        else "✅ Нічого не скасовую — активного пошуку не було."
    )
    await _answer(message, text, main_menu_keyboard())


@router.message(Command("search"))
async def handle_search_command(
    message: Message,
    state: FSMContext,
    command: Command,
) -> None:
    """``/search iHerb`` — швидкий пошук одним рядком без FSM-діалогу."""
    raw = _normalize_query(command.args)
    if len(raw) < MIN_QUERY_LENGTH:
        await state.set_state(SearchUserStates.waiting_for_query)
        await state.update_data({SEARCH_QUERY_KEY: ""})
        await _answer(
            message,
            "🔍 Напишіть назву магазину: бренд, частину назви акції або промокод.\n"
            "Приклади: <code>iHerb</code>, <code>foxtrot</code>, <code>-20</code>.",
            search_prompt_keyboard(),
        )
        return
    await _run_search(message, state, raw)


# --------------------------------------------------------------------------- #
#  Кнопки головного меню (Reply-клавіатура повертає текст)
# --------------------------------------------------------------------------- #


@router.message(F.text == BTN_CATEGORIES)
async def show_categories(message: Message, state: FSMContext) -> None:
    """«📂 Категорії» — унікальні категорії з БД з inline-пагінацією."""
    await state.clear()
    settings = get_settings()
    async with session_scope() as session:
        text, markup = await _categories_render(session, page=1, settings=settings)
    await _answer(message, text, markup)


@router.message(F.text == BTN_SEARCH)
async def ask_search_query(message: Message, state: FSMContext) -> None:
    """«🔍 Пошук бренду» — переходимо у FSM-стан очікування назви магазину."""
    await state.set_state(SearchUserStates.waiting_for_query)
    await state.update_data({SEARCH_QUERY_KEY: ""})
    await _answer(
        message,
        "🔍 <b>Пошук купона</b>\n\n"
        "Напишіть назву магазину — наприклад <code>iHerb</code>, <code>Foxtrot</code> "
        "або <code>Модниця</code>.\n"
        "Можна шукати й за частиною назви акції чи за самим промокодом.\n\n"
        f"Скасувати — кнопкою {BTN_CANCEL} нижче або командою <code>/cancel</code>.",
        search_prompt_keyboard(),
    )


@router.message(F.text == BTN_TOP_VIP)
async def show_top_vip(message: Message, state: FSMContext) -> None:
    """«🔥 Топ VIP-купони» — купони з ``is_vip=True`` з пагінацією."""
    await state.clear()
    _user, _is_new = await _load_user(message)
    settings = get_settings()
    async with session_scope() as session:
        text, markup = await _coupon_list_render(
            session,
            allow_vip=_user.has_active_vip(),
            source=SOURCE_TOP,
            key="",
            page=1,
            settings=settings,
        )
    await _answer(message, text, markup)


@router.message(F.text == BTN_CANCEL)
async def cancel_current_action(message: Message, state: FSMContext) -> None:
    """«❌ Скасувати» — вихід із пошуку (і будь-якого FSM-стану) у головне меню."""
    active_state = await state.get_state()
    await state.clear()
    async with session_scope() as session:
        total, vip_total, _common_total, categories_total = await _counters(session)
    header = (
        "❌ Пошук скасовано — повертаю у меню."
        if active_state
        else "✅ Нічого не скасовую — активного пошуку не було."
    )
    body = menu_text(
        total=total,
        vip_total=vip_total,
        categories_total=categories_total,
        settings=get_settings(),
    )
    await _answer(message, f"{header}\n\n{body}", main_menu_keyboard())


# --------------------------------------------------------------------------- #
#  Пошук: FSM-діалог та спільний показ результатів
# --------------------------------------------------------------------------- #

#: максимальна довжина запиту, яку ще безпечно класти в ``callback_data``
_MAX_SEARCH_KEY_CHARS = 14


def _search_key_for(query: str) -> str:
    """Короткий запит можна покласти в ``callback_data``; довгий — лише у FSM."""
    value = query.strip()
    return value if len(value) <= _MAX_SEARCH_KEY_CHARS else ""


async def _run_search(message: Message, state: FSMContext, query: str) -> None:
    """Показує результати пошуку, залишаючи FSM-стан активним для пагінації."""
    await state.set_state(SearchUserStates.waiting_for_query)
    await state.update_data({SEARCH_QUERY_KEY: query})

    user, _is_new = await _load_user(message)
    settings = get_settings()
    async with session_scope() as session:
        text, markup = await _coupon_list_render(
            session,
            allow_vip=user.has_active_vip(),
            source=SOURCE_SEARCH,
            key=_search_key_for(query),
            page=1,
            settings=settings,
            search_query=query,
        )
    await _answer(message, text, markup)


@router.message(SearchUserStates.waiting_for_query, F.text)
async def handle_search_query(message: Message, state: FSMContext) -> None:
    """FSM-хендер: текст юзера = пошуковий запит (або скасування)."""
    raw = _normalize_query(message.text)
    if not raw:
        await _answer(message, "🤔 Порожній запит. Напишіть назву магазину.", search_prompt_keyboard())
        return

    if raw.startswith("/"):
        await state.clear()
        await _answer(
            message,
            "🏠 Скасував пошук — це схоже на команду. Оберіть розділ у меню.",
            main_menu_keyboard(),
        )
        return

    if is_menu_text(raw):
        await state.clear()
        await _answer(message, "🏠 Пошук скасовано. Оберіть розділ у меню.", main_menu_keyboard())
        return

    if len(raw) < MIN_QUERY_LENGTH:
        await _answer(
            message,
            f"🤔 Занадто коротко: має бути щонайменше {MIN_QUERY_LENGTH} символи. "
            "Напишіть, наприклад, <code>iHerb</code>.",
            search_prompt_keyboard(),
        )
        return

    await _run_search(message, state, raw)


# --------------------------------------------------------------------------- #
#  Inline-навігація: категорії, списки, картки
# --------------------------------------------------------------------------- #


@router.callback_query(MenuCB.filter())
async def on_menu_callback(
    callback: CallbackQuery,
    callback_data: MenuCB,
    state: FSMContext,
) -> None:
    """Повернення у меню або повторний вхід у пошук."""
    await state.clear()
    await callback.answer()

    if callback_data.action == "search":
        await state.set_state(SearchUserStates.waiting_for_query)
        await state.update_data({SEARCH_QUERY_KEY: ""})
        if callback.message is not None:
            await callback.message.answer(
                "🔍 Напишіть назву магазину, частину назви акції або промокод.",
                reply_markup=search_prompt_keyboard(),
                parse_mode=ParseMode.HTML,
            )
        return

    async with session_scope() as session:
        total, vip_total, _common_total, categories_total = await _counters(session)
    text = menu_text(
        total=total,
        vip_total=vip_total,
        categories_total=categories_total,
        settings=get_settings(),
    )
    if callback.message is not None:
        await callback.message.answer(
            text,
            reply_markup=main_menu_keyboard(),
            parse_mode=ParseMode.HTML,
        )


@router.callback_query(CategoriesPageCB.filter())
async def on_categories_page(
    callback: CallbackQuery,
    callback_data: CategoriesPageCB,
) -> None:
    """Пагінація списку категорій."""
    settings = get_settings()
    async with session_scope() as session:
        text, markup = await _categories_render(session, page=callback_data.page, settings=settings)
    await _edit_or_answer(callback, text, markup)
    await callback.answer()


@router.callback_query(CategoryCB.filter())
async def on_open_category(
    callback: CallbackQuery,
    callback_data: CategoryCB,
    state: FSMContext,
) -> None:
    """Відкрити купони категорії (індекс із попереднього списку)."""
    await state.clear()
    user, _is_new = await _load_user(callback)
    settings = get_settings()
    async with session_scope() as session:
        text, markup = await _coupon_list_render(
            session,
            allow_vip=user.has_active_vip(),
            source=SOURCE_CATEGORY,
            key=str(int(callback_data.index)),
            page=1,
            settings=settings,
        )
    await _edit_or_answer(callback, text, markup)
    await callback.answer()


@router.callback_query(CouponsPageCB.filter())
async def on_coupons_page(
    callback: CallbackQuery,
    callback_data: CouponsPageCB,
    state: FSMContext,
) -> None:
    """Універсальна пагінація списку купонів (топ / категорія / пошук)."""
    settings = get_settings()
    user, _is_new = await _load_user(callback)
    source = callback_data.source if callback_data.source in VALID_SOURCES else SOURCE_TOP
    key = unfold_cb_value(callback_data.key)
    search_query: str | None = None
    if source == SOURCE_SEARCH:
        # довгий запит не вміщується в callback_data — беремо його з FSM-даних
        search_query = key or _resolve_search_query(callback_data.key, await state.get_data())

    async with session_scope() as session:
        text, markup = await _coupon_list_render(
            session,
            allow_vip=user.has_active_vip(),
            source=source,
            key=key,
            page=callback_data.page,
            settings=settings,
            search_query=search_query,
        )
    await _edit_or_answer(callback, text, markup)
    await callback.answer()


@router.callback_query(CouponOpenCB.filter())
async def on_open_coupon(
    callback: CallbackQuery,
    callback_data: CouponOpenCB,
) -> None:
    """Картка купона: код і посилання — або «за́мок» із пропозицією VIP."""
    settings = get_settings()
    user, _is_new = await _load_user(callback)
    source = callback_data.source if callback_data.source in VALID_SOURCES else SOURCE_TOP

    async with session_scope() as session:
        text, markup = await _coupon_card_render(
            session,
            coupon_id=int(callback_data.coupon_id),
            allow_vip=user.has_active_vip(),
            source=source,
            key=unfold_cb_value(callback_data.key),
            page=int(callback_data.page),
            settings=settings,
        )
    await _edit_or_answer(callback, text, markup)
    await callback.answer()


@router.callback_query(BrandPickCB.filter())
async def on_brand_pick(
    callback: CallbackQuery,
    callback_data: BrandPickCB,
    state: FSMContext,
) -> None:
    """Підказка бренду: шукаємо за його назвою, FSM залишається активним."""
    brand = unfold_cb_value(callback_data.brand).strip()[:MAX_BRAND_KEY_CHARS]
    if not brand:
        await callback.answer("Підказка порожня — спробуйте іншу.", show_alert=True)
        return

    await state.set_state(SearchUserStates.waiting_for_query)
    await state.update_data({SEARCH_QUERY_KEY: brand})

    settings = get_settings()
    user, _is_new = await _load_user(callback)
    async with session_scope() as session:
        text, markup = await _coupon_list_render(
            session,
            allow_vip=user.has_active_vip(),
            source=SOURCE_SEARCH,
            key=_search_key_for(brand),
            page=1,
            settings=settings,
            search_query=brand,
        )
    await _edit_or_answer(callback, text, markup)
    await callback.answer()


# --------------------------------------------------------------------------- #
#  Фолбеки
# --------------------------------------------------------------------------- #


@router.message(F.content_type != "text")
async def handle_unsupported_content(message: Message) -> None:
    """Нетекстові повідомлення (фото, стікери…) — м'яке пояснення."""
    await _answer(
        message,
        "🤳 Я розумію лише текст і кнопки. Напишіть назву магазину або натисніть "
        f"{BTN_SEARCH}.",
        main_menu_keyboard(),
    )


@router.message(F.text.regexp(r"^\s*[^/]"))
async def handle_free_text(message: Message, state: FSMContext) -> None:
    """Будь-який інший текст сприймаємо як пошуковий запит (зручна шпарина)."""
    query = _normalize_query(message.text)
    if len(query) < MIN_QUERY_LENGTH:
        await _answer(
            message,
            "🤔 Напишіть назву магазину (наприклад <code>iHerb</code>) або натисніть "
            f"{BTN_SEARCH}.",
            main_menu_keyboard(),
        )
        return
    await _run_search(message, state, query)


@router.message()
async def handle_catch_all(message: Message) -> None:
    """Останній запобіжник: невідомі команди не «проглотяться» мовчки."""
    await _answer(
        message,
        "🤔 Не зрозумів. Доступні команди: <code>/start</code>, <code>/menu</code>, "
        "<code>/search</code>, <code>/vip</code>, <code>/help</code>, <code>/cancel</code>.",
        main_menu_keyboard(),
    )

