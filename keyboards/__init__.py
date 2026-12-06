"""Пакет клавіатур бота (Reply/Inline) та фабрик callback-даних.

Публічний API::

    from keyboards.builders import main_menu_keyboard, coupons_list_keyboard
"""

from keyboards.builders import (
    BTN_CATEGORIES,
    BTN_MAIN_MENU,
    BTN_MY_VIP,
    BTN_SEARCH,
    BTN_TOP_VIP,
    MAIN_MENU_BUTTONS,
    main_menu_keyboard,
)

__all__ = [
    "builders",
    "BTN_CATEGORIES",
    "BTN_MAIN_MENU",
    "BTN_MY_VIP",
    "BTN_SEARCH",
    "BTN_TOP_VIP",
    "MAIN_MENU_BUTTONS",
    "main_menu_keyboard",
]
