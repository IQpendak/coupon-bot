"""Пакет хендлерів бота.

Модулі:
    * :mod:`handlers.user_handlers` — користувацький інтерфейс: ``/start``,
      категорії, пошук через FSM, топ VIP-купонів, картки купонів;
    * :mod:`handlers.vip_handlers` — VIP-підписка та монетизація через
      Telegram Stars (XTR): тарифи, платіжний інвойс, ``pre_checkout_query``,
      ``successful_payment``;
    * :mod:`handlers.common` — спільні допоміжні функції (реєстрація юзера,
      HTML-екранування, редагування повідомлень, лічильники);
    * :mod:`handlers.admin_handlers` — адмін-панель: статистика БД, ручна
      синхронізація Admitad та масова розсилка (доступ лише для ``ADMIN_IDS``).

Порядок підключення роутерів у ``Dispatcher`` <b>має значення</b>:
``user_router`` містить фолбеки («невідома команда», «нетекстовий вміст»), тому
його підключають останнім. ``admin_router`` — першим: його root-фільтр
``IsAdmin`` не чіпляє чужі оновлення, тому панель нічого не «перехоплює», а
``vip_router`` перед ``user_router``, щоб кнопка «⭐ Мій VIP-статус» і кнопки
тарифів працювали навіть під час активного FSM-пошуку::

    from handlers import admin_router, user_router, vip_router

    dp.include_router(admin_router)
    dp.include_router(vip_router)
    dp.include_router(user_router)
"""

from handlers.admin_handlers import router as admin_router
from handlers.user_handlers import router as user_router
from handlers.vip_handlers import router as vip_router

__all__ = ["admin_router", "user_router", "vip_router"]

