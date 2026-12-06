"""Пакет бази даних: моделі SQLAlchemy 2.0, async-engine та CRUD-функції.

Публічний API пакета::

    from database import Base, Coupon, Payment, User, VipPlan, init_db, session_scope

CRUD-операції імпортуються явно з підмодуля, щоб не перевантажувати пакет::

    from database.requests import register_user, search_coupons
"""

from database.models import Base, Coupon, Payment, User, VipPlan

# Експорти з ``database.session`` підвантажуються лениво (PEP 562): це розриває
# цикл імпортів config -> database.models -> database/__init__ -> database.session -> config.
_LAZY_SESSION_EXPORTS = frozenset(
    {
        "dispose_engine",
        "get_engine",
        "get_session",
        "get_session_factory",
        "init_db",
        "init_engine",
        "session_scope",
    }
)


def __getattr__(name: str):
    """Динамічно імпортує функції ``database.session`` при першому зверненні."""
    if name in _LAZY_SESSION_EXPORTS:
        from database import session as _session_module

        return getattr(_session_module, name)
    raise AttributeError(f"модуль {__name__!r} не має атрибута {name!r}")


def __dir__() -> list[str]:
    return sorted(__all__)


__all__ = [
    # models
    "Base",
    "Coupon",
    "Payment",
    "User",
    "VipPlan",
    # session / engine
    "dispose_engine",
    "get_engine",
    "get_session",
    "get_session_factory",
    "init_db",
    "init_engine",
    "session_scope",
]
