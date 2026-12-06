"""Клавіатури та callback-дані користувацького інтерфейсу бота.

Що тут є:
    * текстові мітки кнопок головного меню — константи, які використовують і
      клавіатура, і фільтри текстових повідомлень (Reply-клавіатура повертає
      саме текст у повідомленні);
    * фабрики ``CallbackData`` для inline-навігації;
    * :class:`Pagination` — єдина математика пагінації (сторінки, offset);
    * конструктори клавіатур: головне меню, категорії, список купонів,
      картка купона (з доступом або «за́мком»), пропозиція VIP.

Важлива домовленість про ``callback_data``:
    Ліміт Telegram — **64 байти** на одне значення. Тому в даних кнопки ніколи
    не кладеться довільний/довгий текст:

    * категорія передається **індексом** у детермінованому списку
      :func:`database.requests.list_categories` (``cat:index=3``);
    * пошуковий запит зберігається у FSM-стані хендлера, а в ``key`` — лише
      короткі підказки (назва бренду зі списку-підказки, обрізана до
      ``MAX_BRAND_KEY_CHARS``);
    * значення екрануються :func:`cb_value` від роздільника ``:``, щоб
      пакування aiogram (``prefix:field=value:...``) не ламалося.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

from aiogram.filters.callback_data import CallbackData
from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
)

from database.models import Coupon, VipPlan

__all__ = [
    "BTN_BACK_TO_COUPON",
    "BTN_BACK_TO_LIST",
    "BTN_BACK_TO_PLANS",
    "BTN_BUY_VIP",
    "BTN_CATEGORIES",
    "BTN_CANCEL",
    "BTN_MAIN_MENU",
    "BTN_MY_VIP",
    "BTN_NEXT",
    "BTN_OPEN_SHOP",
    "BTN_PAY_PREFIX",
    "BTN_PLAN_INFO",
    "BTN_PREV",
    "BTN_SEARCH",
    "BTN_TOP_VIP",
    "BTN_TOP_VIP_INLINE",
    "CATEGORY_PAGE_SIZE",
    "CategoriesPageCB",
    "CategoryCB",
    "BrandPickCB",
    "CouponOpenCB",
    "CouponsPageCB",
    "MAIN_MENU_BUTTONS",
    "MAX_BRAND_KEY_CHARS",
    "MAX_LABEL_CHARS",
    "MENU_BUTTONS",
    "MENU_TEXTS",
    "MenuCB",
    "PAGE_SIZE",
    "Pagination",
    "PLAN_ORDER",
    "PLAN_TITLES",
    "SOURCE_CATEGORY",
    "SOURCE_SEARCH",
    "SOURCE_TOP",
    "VALID_SOURCES",
    "VipGateCB",
    "VipPayCB",
    "VipPlanDetailsCB",
    "VipPlansCB",
    "VipPlansInfoCB",
    "back_to_menu_keyboard",
    "brand_suggestions_keyboard",
    "categories_keyboard",
    "categories_pagination_row",
    "cb_value",
    "clip",
    "coupon_card_keyboard",
    "coupon_row_label",
    "coupons_list_keyboard",
    "coupons_pagination_row",
    "is_menu_text",
    "main_menu_buttons_row",
    "main_menu_keyboard",
    "pay_button_label",
    "plan_button_label",
    "safe_http_url",
    "search_prompt_keyboard",
    "shop_button_text",
    "unfold_cb_value",
    "vip_gate_keyboard",
    "vip_info_keyboard",
    "vip_plan_details_keyboard",
    "vip_plans_keyboard",
]

# --------------------------------------------------------------------------- #
#  Мітки кнопок (використовуються і в клавіатурах, і у фільтрах тексту)
# --------------------------------------------------------------------------- #

BTN_SEARCH = "🔍 Пошук бренду"
BTN_CATEGORIES = "📂 Категорії"
BTN_TOP_VIP = "🔥 Топ VIP-купони"
BTN_MY_VIP = "⭐ Мій VIP-статус"
BTN_MAIN_MENU = "🏠 Головне меню"
BTN_CANCEL = "❌ Скасувати"
BTN_BACK_TO_LIST = "↩️ Назад до списку"
BTN_OPEN_SHOP = "🔗 Перейти в магазин"
BTN_BUY_VIP = "⭐ Купити VIP для доступу"
BTN_PREV = "⬅️ Назад"
BTN_NEXT = "Вперед ➡️"
BTN_PLAN_INFO = "ℹ️ Детальніше про тарифи"
BTN_BACK_TO_PLANS = "↩️ До тарифів"
BTN_BACK_TO_COUPON = "↩️ До купона"
BTN_TOP_VIP_INLINE = BTN_TOP_VIP
#: префікс підпису кнопки оплати: «💳 Сплатити 250 ⭐»
BTN_PAY_PREFIX = "💳 Сплатити"

#: порядок кнопок у головному меню (2 рядки по 2 кнопки)
MAIN_MENU_BUTTONS: tuple[str, ...] = (BTN_SEARCH, BTN_CATEGORIES, BTN_TOP_VIP, BTN_MY_VIP)
#: усі текстові мітки, які є «службовими» і не повинні сприйматися як попит запит
MENU_BUTTONS: frozenset[str] = frozenset((*MAIN_MENU_BUTTONS, BTN_MAIN_MENU, BTN_CANCEL))
#: застаріла назва, що лишається для сумісності друкованого коду
MENU_TEXTS: frozenset[str] = MENU_BUTTONS

# --------------------------------------------------------------------------- #
#  Пагінація та ліміти
# --------------------------------------------------------------------------- #

#: купонів на одній сторінці списку
PAGE_SIZE = 5
#: категорій на одній сторінці списку категорій
CATEGORY_PAGE_SIZE = 8
#: максимальна довжина рядка в підписі кнопки
MAX_LABEL_CHARS = 56
#: максимальна довжина бренду, що кладеться у callback_data підказки
MAX_BRAND_KEY_CHARS = 16

SOURCE_TOP = "top"
SOURCE_CATEGORY = "category"
SOURCE_SEARCH = "search"
VALID_SOURCES: frozenset[str] = frozenset({SOURCE_TOP, SOURCE_CATEGORY, SOURCE_SEARCH})

_CALLBACK_SEP = ":"
_CALLBACK_BYTE_LIMIT = 64

PLAN_TITLES: dict[VipPlan, str] = {
    VipPlan.ONE_MONTH: "📅 1 місяць",
    VipPlan.THREE_MONTHS: "📒 3 місяці",
    VipPlan.FOREVER: "♾️ Назавжди",
}
#: порядок показу тарифів у клавіатурах
PLAN_ORDER: tuple[VipPlan, ...] = (VipPlan.ONE_MONTH, VipPlan.THREE_MONTHS, VipPlan.FOREVER)


# --------------------------------------------------------------------------- #
#  Фабрики callback-даних
# --------------------------------------------------------------------------- #


class MenuCB(CallbackData, prefix="menu"):
    """Повернутися до головного меню (або скасувати пошук)."""

    action: str = "main"


class CategoriesPageCB(CallbackData, prefix="cats"):
    """Сторінка списку категорій."""

    page: int = 1


class CategoryCB(CallbackData, prefix="cat"):
    """Відкрити купони категорії за її індексом у списку ``list_categories``."""

    index: int
    page: int = 1


class CouponsPageCB(CallbackData, prefix="pg"):
    """Універсальна пагінація списку купонів.

    ``source`` — джерело списку (``top`` / ``category`` / ``search``);
    ``key`` — індекс категорії, бренд-підказка або порожній рядок (тоді
    пошуковий запит береться з FSM-стану хендлера).
    """

    source: str
    key: str = ""
    page: int = 1


class CouponOpenCB(CallbackData, prefix="cpn"):
    """Відкрити картку конкретного купона."""

    coupon_id: int
    source: str = SOURCE_TOP
    key: str = ""
    page: int = 1


class BrandPickCB(CallbackData, prefix="sg"):
    """Підказка «мабуть, ви мали на увазі…» — шукати за назвою бренду."""

    brand: str
    page: int = 1


class VipGateCB(CallbackData, prefix="vpg"):
    """Кнопка «купити VIP» під закритою карткою купона."""

    coupon_id: int = 0


class VipPlansCB(CallbackData, prefix="vpl"):
    """Показати тарифи VIP-підписки."""

    coupon_id: int = 0


class VipPlanDetailsCB(CallbackData, prefix="vplan"):
    """Опис конкретного тарифу."""

    plan: str


class VipPayCB(CallbackData, prefix="vpy"):
    """Одразу створити платіжний інвойс Telegram Stars на обраний тариф.

    ``plan`` — payload інвойса (``vip_1m`` / ``vip_3m`` / ``vip_forever``);
    ``coupon_id`` — до якого купона повернутися після успішної оплати.
    """

    plan: str
    coupon_id: int = 0


class VipPlansInfoCB(CallbackData, prefix="vinfo"):
    """Порівняльна довідка про тарифи (без створення інвойса)."""

    coupon_id: int = 0


# --------------------------------------------------------------------------- #
#  Вспоміжні функції
# --------------------------------------------------------------------------- #


def clip(text: Any, limit: int = MAX_LABEL_CHARS) -> str:
    """Обрізає рядок до ``limit`` символів з багатокрапкою."""
    value = " ".join(str(text or "").split())
    if len(value) <= limit:
        return value
    if limit <= 1:
        return value[:limit]
    return f"{value[: limit - 1].rstrip()}…"


def cb_value(value: Any) -> str:
    """Екранує значення для ``callback_data``: прибирає роздільник ``:``."""
    raw = str(value if value is not None else "")
    return raw.replace("%", "%25").replace(_CALLBACK_SEP, "%3A").replace("|", "%7C")


def unfold_cb_value(value: Any) -> str:
    """Функція, зворотна до :func:`cb_value`."""
    raw = str(value if value is not None else "")
    return raw.replace("%7C", "|").replace("%3A", _CALLBACK_SEP).replace("%25", "%")


def is_menu_text(text: str | None) -> bool:
    """Чи це текст службової кнопки меню (а не пошуковий запит)."""
    return text is not None and text.strip() in MENU_BUTTONS


def safe_http_url(url: Any) -> str | None:
    """Повертає безпечне http(s)-посилання або ``None``.

    ``goto_link`` приходить із зовнішнього API, тому відфільтровуємо
    ``javascript:``, ``data:`` та порожні/биті URL — Telegram приймає у
    ``url``-кнопках лише http/https.
    """
    raw = str(url or "").strip()
    if not raw or len(raw) > 1024:
        return None
    try:
        parsed = urlparse(raw)
    except ValueError:
        return None
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        return None
    return raw


def shop_button_text(discount: Any = None) -> str:
    """Підпис кнопки переходу в магазин (із знижкою, якщо вона коротка)."""
    value = str(discount or "").strip()
    if value and len(value) <= 24:
        return f"{BTN_OPEN_SHOP} · {value}"
    return BTN_OPEN_SHOP


def plan_button_label(plan: VipPlan, price: int | None = None) -> str:
    """Підпис кнопки тарифу: ``📅 1 місяць · 250 ⭐``."""
    title = PLAN_TITLES.get(plan, "⭐ VIP")
    if price is None:
        return title
    return f"{title} · {int(price)} ⭐"


def pay_button_label(plan: VipPlan, price: int) -> str:
    """Підпис кнопки оплати: ``💳 Сплатити 250 ⭐``."""
    return f"{BTN_PAY_PREFIX} {int(price)} ⭐"


def _button(label: str, *, callback: CallbackData | None = None, url: str | None = None) -> InlineKeyboardButton:
    """Створює inline-кнопку і перевіряє ліміт Telegram на ``callback_data``."""
    if callback is not None:
        packed = callback.pack()
        if len(packed.encode("utf-8")) > _CALLBACK_BYTE_LIMIT:
            raise ValueError(
                f"callback_data кнопки {label!r} перевищує {_CALLBACK_BYTE_LIMIT} байт: "
                f"{packed!r} ({len(packed.encode('utf-8'))} байт)"
            )
        return InlineKeyboardButton(text=clip(label), callback_data=packed)
    return InlineKeyboardButton(text=clip(label), url=url or "")


# --------------------------------------------------------------------------- #
#  Пагінація
# --------------------------------------------------------------------------- #


@dataclass(slots=True)
class Pagination:
    """Єдина математика пагінації: сторінки, offset, лічильники."""

    total_items: int
    page_size: int
    page: int

    def __post_init__(self) -> None:
        self.total_items = max(int(self.total_items), 0)
        self.page_size = max(int(self.page_size), 1)
        self.page = self.clamped_page(self.page)

    def clamped_page(self, page: Any) -> int:
        """Обмежує сторінку діапазоном ``1..total_pages`` (для порожнього — 1)."""
        try:
            value = int(page)
        except (TypeError, ValueError):
            return 1
        return min(max(value, 1), self.total_pages)

    @property
    def total_pages(self) -> int:
        return max(1, math.ceil(self.total_items / self.page_size))

    @property
    def offset(self) -> int:
        return (self.page - 1) * self.page_size

    @property
    def has_prev(self) -> bool:
        return self.page > 1

    @property
    def has_next(self) -> bool:
        return self.page < self.total_pages

    @property
    def is_single_page(self) -> bool:
        return self.total_pages <= 1

    @property
    def label(self) -> str:
        """Центральна частина рядка навігації: ``стор. 2/7``."""
        return f"стор. {self.page}/{self.total_pages}"

    def slice(self, items: Sequence[Any]) -> list[Any]:
        """Відрізає вже завантажений список відповідно до поточної сторінки."""
        return list(items[self.offset : self.offset + self.page_size])

    @classmethod
    def build(cls, total_items: int, page: Any, page_size: int = PAGE_SIZE) -> "Pagination":
        """Фабрика з безпечним перетворенням ``page`` (рядок/None/від'ємне)."""
        return cls(total_items=total_items, page_size=page_size, page=page)


# --------------------------------------------------------------------------- #
#  Reply-клавіатура головного меню
# --------------------------------------------------------------------------- #


def main_menu_keyboard(*, placeholder: str = "Оберіть розділ…") -> ReplyKeyboardMarkup:
    """Головне меню: 2 рядки по 2 кнопки.

    Reply-клавіатура повертає звичайне текстове повідомлення, тому фільтри у
    хендлерах порівнюють текст із константами ``BTN_*``.
    """
    rows = [
        [KeyboardButton(text=BTN_SEARCH), KeyboardButton(text=BTN_CATEGORIES)],
        [KeyboardButton(text=BTN_TOP_VIP), KeyboardButton(text=BTN_MY_VIP)],
    ]
    return ReplyKeyboardMarkup(
        keyboard=rows,
        resize_keyboard=True,
        is_persistent=True,
        input_field_placeholder=placeholder,
    )


def main_menu_buttons_row() -> list[KeyboardButton]:
    """Ті самі кнопки одним рядком — знадобиться адмін-інтерфейсу."""
    return [KeyboardButton(text=label) for label in MAIN_MENU_BUTTONS]


# --------------------------------------------------------------------------- #
#  Inline-клавіатури
# --------------------------------------------------------------------------- #


def back_to_menu_keyboard(*, extra: Iterable[InlineKeyboardButton] = ()) -> InlineKeyboardMarkup:
    """Мінімальна клавіатура з поверненням у меню."""
    rows: list[list[InlineKeyboardButton]] = []
    extra_row = list(extra)
    if extra_row:
        rows.append(extra_row)
    rows.append([_button(BTN_MAIN_MENU, callback=MenuCB())])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def search_prompt_keyboard() -> InlineKeyboardMarkup:
    """Клавіатура під час очікування назви бренду у пошуку."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                _button(BTN_CANCEL, callback=MenuCB(action="cancel")),
                _button(BTN_MAIN_MENU, callback=MenuCB()),
            ]
        ]
    )


def categories_pagination_row(pagination: Pagination) -> list[InlineKeyboardButton]:
    """Рядок ``⬅️ Назад | стор. X/Y | Вперед ➡️`` для списку категорій."""
    row: list[InlineKeyboardButton] = []
    if pagination.has_prev:
        row.append(
            _button(
                BTN_PREV,
                callback=CategoriesPageCB(page=pagination.page - 1),
            )
        )
    row.append(_button(pagination.label, callback=CategoriesPageCB(page=pagination.page)))
    if pagination.has_next:
        row.append(
            _button(
                BTN_NEXT,
                callback=CategoriesPageCB(page=pagination.page + 1),
            )
        )
    return row


def categories_keyboard(
    categories: Sequence[tuple[str, int]],
    *,
    page: int = 1,
    page_size: int = CATEGORY_PAGE_SIZE,
) -> InlineKeyboardMarkup:
    """Inline-клавіатура списку категорій з пагінацією.

    :param categories: результат :func:`database.requests.list_categories` —
        ``[("Electronics", 30), ...]``. Індекс у списку стає частиною
        ``callback_data`` (це коротше і надійніше, ніж назва категорії).
    """
    pagination = Pagination.build(len(categories), page, page_size)
    rows: list[list[InlineKeyboardButton]] = []
    current = pagination.slice(categories)

    row: list[InlineKeyboardButton] = []
    for position, (name, total) in enumerate(current, start=pagination.offset):
        label = f"🏷️ {clip(name, 28)} · {total}"
        row.append(_button(label, callback=CategoryCB(index=int(position), page=pagination.page)))
        if len(row) >= 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)

    if not pagination.is_single_page:
        rows.append(categories_pagination_row(pagination))
    rows.append([_button(BTN_MAIN_MENU, callback=MenuCB())])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def coupons_pagination_row(
    pagination: Pagination,
    *,
    source: str,
    key: str = "",
) -> list[InlineKeyboardButton]:
    """Універсальний рядок навігації списку купонів."""
    encoded_key = cb_value(key)
    row: list[InlineKeyboardButton] = []
    if pagination.has_prev:
        row.append(
            _button(
                BTN_PREV,
                callback=CouponsPageCB(source=source, key=encoded_key, page=pagination.page - 1),
            )
        )
    row.append(
        _button(pagination.label, callback=CouponsPageCB(source=source, key=encoded_key, page=pagination.page))
    )
    if pagination.has_next:
        row.append(
            _button(
                BTN_NEXT,
                callback=CouponsPageCB(source=source, key=encoded_key, page=pagination.page + 1),
            )
        )
    return row


def coupon_row_label(coupon: Coupon, *, allow_vip: bool = True) -> str:
    """Підпис кнопки купона у списку: ``🎁 Rozetka · -20%`` / ``🔒 …``."""
    locked = bool(coupon.is_vip) and not allow_vip
    mark = "🔒" if locked else ("⭐" if coupon.is_vip else "🎁")
    brand = clip(coupon.brand_name, 22) or "Купон"
    discount = str(coupon.discount or "").strip()
    detail = clip(discount, 18) if discount else clip(coupon.title, 24)
    return clip(f"{mark} {brand} · {detail}", MAX_LABEL_CHARS)


def coupons_list_keyboard(
    coupons: Sequence[Coupon],
    *,
    pagination: Pagination,
    source: str,
    key: str = "",
    allow_vip: bool = True,
) -> InlineKeyboardMarkup:
    """Клавіатура списку купонів: кнопки-картки + рядок пагінації + меню."""
    rows: list[list[InlineKeyboardButton]] = []
    for coupon in coupons:
        rows.append(
            [
                _button(
                    coupon_row_label(coupon, allow_vip=allow_vip),
                    callback=CouponOpenCB(
                        coupon_id=int(coupon.id),
                        source=source,
                        key=cb_value(key),
                        page=pagination.page,
                    ),
                )
            ]
        )

    if not pagination.is_single_page:
        rows.append(coupons_pagination_row(pagination, source=source, key=key))
    rows.append([_button(BTN_MAIN_MENU, callback=MenuCB())])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def coupon_card_keyboard(
    coupon: Coupon,
    *,
    accessible: bool,
    source: str = SOURCE_TOP,
    key: str = "",
    page: int = 1,
) -> InlineKeyboardMarkup:
    """Клавіатура під карткою купона.

    * є доступ і є коректне посилання → ``🔗 Перейти в магазин`` (url);
    * купон VIP-ексклюзивний, а доступу немає → ``⭐ Купити VIP для доступу``;
    * знизу — повернення до списку (з тією ж сторінкою) та головне меню.
    """
    rows: list[list[InlineKeyboardButton]] = []
    link = safe_http_url(coupon.goto_link)

    if accessible:
        if link:
            rows.append([_button(shop_button_text(coupon.discount), url=link)])
    else:
        rows.append([_button(BTN_BUY_VIP, callback=VipGateCB(coupon_id=int(coupon.id)))])

    navigation: list[InlineKeyboardButton] = []
    if source in VALID_SOURCES:
        navigation.append(
            _button(
                BTN_BACK_TO_LIST,
                callback=CouponsPageCB(source=source, key=cb_value(key), page=max(int(page), 1)),
            )
        )
    navigation.append(_button(BTN_MAIN_MENU, callback=MenuCB()))
    rows.append(navigation)
    return InlineKeyboardMarkup(inline_keyboard=rows)


def vip_plans_keyboard(
    prices: Mapping[VipPlan, int],
    *,
    coupon_id: int = 0,
    extra: Iterable[InlineKeyboardButton] = (),
) -> InlineKeyboardMarkup:
    """Клавіатура тарифів VIP: кнопка тарифу одразу створює інвойс Stars.

    Порядок рядків: додаткові кнопки → три тарифи (оплата) → довідка про
    тарифи → повернення до купона (якщо прийшли з картки) → головне меню.
    """
    rows: list[list[InlineKeyboardButton]] = []
    extra_row = list(extra)
    if extra_row:
        rows.append(extra_row)
    for plan in PLAN_ORDER:
        rows.append(
            [
                _button(
                    plan_button_label(plan, prices.get(plan)),
                    callback=VipPayCB(plan=plan.payload, coupon_id=int(coupon_id)),
                )
            ]
        )
    rows.append([_button(BTN_PLAN_INFO, callback=VipPlansInfoCB(coupon_id=int(coupon_id)))])
    if int(coupon_id) > 0:
        rows.append([_button(BTN_BACK_TO_COUPON, callback=CouponOpenCB(coupon_id=int(coupon_id)))])
    rows.append([_button(BTN_MAIN_MENU, callback=MenuCB())])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def vip_info_keyboard(
    prices: Mapping[VipPlan, int],
    *,
    coupon_id: int = 0,
) -> InlineKeyboardMarkup:
    """Довідка: по кнопці «ℹ️ тариф» на кожен тариф + повернення до тарифів."""
    rows: list[list[InlineKeyboardButton]] = [
        [_button(f"ℹ️ {plan_button_label(plan, prices.get(plan))}", callback=VipPlanDetailsCB(plan=plan.payload))]
        for plan in PLAN_ORDER
    ]
    if int(coupon_id) > 0:
        rows.append([_button(BTN_BACK_TO_COUPON, callback=CouponOpenCB(coupon_id=int(coupon_id)))])
    rows.append([_button(BTN_BACK_TO_PLANS, callback=VipPlansCB(coupon_id=int(coupon_id)))])
    rows.append([_button(BTN_MAIN_MENU, callback=MenuCB())])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def vip_plan_details_keyboard(
    plan: VipPlan,
    price: int,
    *,
    coupon_id: int = 0,
) -> InlineKeyboardMarkup:
    """Екран опису тарифу: кнопка оплати + повернення до тарифів/меню."""
    rows: list[list[InlineKeyboardButton]] = [
        [_button(pay_button_label(plan, price), callback=VipPayCB(plan=plan.payload, coupon_id=int(coupon_id)))],
        [_button(BTN_BACK_TO_PLANS, callback=VipPlansCB(coupon_id=int(coupon_id)))],
        [_button(BTN_MAIN_MENU, callback=MenuCB())],
    ]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def vip_gate_keyboard(
    coupon: Coupon | None = None,
    *,
    prices: Mapping[VipPlan, int] | None = None,
    source: str = SOURCE_TOP,
    key: str = "",
    page: int = 1,
) -> InlineKeyboardMarkup:
    """Клавіатура «за́мка»: одразу тарифи + повернення до купона/списку."""
    extra = [
        _button(
            BTN_BACK_TO_LIST,
            callback=CouponsPageCB(source=source, key=cb_value(key), page=max(int(page), 1)),
        )
    ]
    if prices:
        return vip_plans_keyboard(
            prices,
            coupon_id=int(coupon.id) if coupon is not None else 0,
            extra=extra,
        )
    rows: list[list[InlineKeyboardButton]] = []
    if coupon is not None:
        rows.append([_button(BTN_BUY_VIP, callback=VipPlansCB(coupon_id=int(coupon.id)))])
    rows.append(extra)
    rows.append([_button(BTN_MAIN_MENU, callback=MenuCB())])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def brand_suggestions_keyboard(
    brands: Sequence[tuple[str, int]],
    *,
    page: int = 1,
) -> InlineKeyboardMarkup:
    """Підказки брендів, якщо пошук не знайшов результат."""
    rows: list[list[InlineKeyboardButton]] = []
    row: list[InlineKeyboardButton] = []
    for name, total in brands[: CATEGORY_PAGE_SIZE]:
        short = clip(name, MAX_BRAND_KEY_CHARS)
        row.append(_button(f"🎁 {clip(name, 24)} · {total}", callback=BrandPickCB(brand=cb_value(short), page=page)))
        if len(row) >= 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append(
        [
            _button(BTN_SEARCH, callback=MenuCB(action="search")),
            _button(BTN_MAIN_MENU, callback=MenuCB()),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)
