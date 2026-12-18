"""Асинхронні CRUD-операції (шар запитів до бази даних).

Домовленості:
    * перший аргумент будь-якої функції — ``AsyncSession``: це дозволяє групувати
      кілька операцій в одній транзакції та підміняти сесію в тестах;
    * функції читання (``get_* / list_* / count_* / search_*``) нічого не змінюють;
    * функції запису (``register_* / grant_* / upsert_* / create_* / set_* /
      delete_* / deactivate_*``) роблять ``commit()`` самостійно;
    * перевірка "дійсний / не дійсний" базується на UTC та необов'язковому
      параметрі ``now`` — завдяки цьому тести детерміновані.

Хелпери, що починаються з ``_``, є внутрішніми та не імпортуються з інших модулів.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta, timezone
from typing import Any, NamedTuple

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from config import get_settings
from database.models import Coupon, Payment, User, VipPlan, utcnow

__all__ = [
    "SyncStats",
    "coupon_from_admitad",
    # users
    "get_user_by_id",
    "get_user_by_tg_id",
    "register_user",
    "get_or_register_user",
    "update_user_profile",
    "count_users",
    "count_users_created_since",
    "list_users",
    "delete_user",
    # vip
    "grant_vip",
    "set_vip",
    "revoke_vip",
    "refresh_vip_status",
    "deactivate_expired_vip",
    "count_vip_users",
    "list_vip_users",
    "list_expired_vip_users",
    # coupons
    "get_coupon_by_id",
    "get_coupon_by_admitad_id",
    "upsert_coupon",
    "upsert_coupons",
    "update_coupon",
    "set_coupon_active",
    "delete_coupon",
    "search_coupons",
    "count_coupons",
    "get_random_coupon",
    "list_brands",
    "list_categories",
    "deactivate_expired_coupons",
    "delete_expired_coupons",
    "get_all_admitad_ids",
    "set_coupons_active_by_admitad_ids",
    # payments
    "create_payment",
    "create_payment_once",
    "get_payment_by_charge_id",
    "list_user_payments",
    "count_payments",
    "sum_stars",
    "count_paying_users",
    # stats
    "get_admin_stats",
]


class SyncStats(NamedTuple):
    """Результат синхронізації купонів з Admitad."""

    inserted: int = 0
    updated: int = 0
    skipped: int = 0

    @property
    def total(self) -> int:
        return self.inserted + self.updated + self.skipped

    def summary(self) -> str:
        return f"додано: {self.inserted}, оновлено: {self.updated}, пропущено: {self.skipped}"


# --------------------------------------------------------------------------- #
#  Внутрішні хелпери
# --------------------------------------------------------------------------- #

# символ екранування для LIKE, щоб % та _ із запиту вважалися звичайними символами
_LIKE_ESCAPE = "\\"
_MAX_SEARCH_LENGTH = 100

_DATE_FORMATS = (
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%Y-%m-%dT%H:%M",
    "%Y-%m-%d",
    "%d.%m.%Y",
    "%d.%m.%Y %H:%M:%S",
)


def _clean_str(value: Any, max_length: int | None = None) -> str | None:
    """Рядок без пробілів по краях; ``None`` для порожніх значень."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if max_length is not None and len(text) > max_length:
        text = text[:max_length].rstrip()
    return text


def _as_str(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _as_bool(value: Any) -> bool:
    """Толерантне перетворення значень API ("1", "true", "yes") у ``bool``."""
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value).strip().lower() in {"1", "true", "yes", "y", "on"}


def _parse_datetime(value: Any) -> datetime | None:
    """Розбирає дати у форматах Admitad: unix-timestamp, ISO, "YYYY-MM-DD HH:MM:SS".

    Повертає datetime у UTC (з ``tzinfo``) або ``None``, якщо значення некоректне.
    """
    parsed: datetime | None
    if value is None:
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        raw = str(value).strip()
        if not raw:
            return None
        if raw.lstrip("-").isdigit() and len(raw) <= 12:
            try:
                parsed = datetime.fromtimestamp(int(raw), tz=timezone.utc)
            except (OverflowError, OSError, ValueError):
                parsed = None
        else:
            parsed = None
            try:
                parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            except ValueError:
                for fmt in _DATE_FORMATS:
                    try:
                        parsed = datetime.strptime(raw, fmt)
                        break
                    except ValueError:
                        continue
    if parsed is None:
        return None
    if parsed.tzinfo is None:  # Admitad віддає naive-дати в UTC
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _first_key(raw: Mapping[str, Any], *keys: str) -> Any:
    """Перше непорожнє значення серед ключів-альтернатив."""
    for key in keys:
        value = raw.get(key)
        if value not in (None, ""):
            return value
    return None


def _escape_like(term: str) -> str:
    return (
        term.replace(_LIKE_ESCAPE, _LIKE_ESCAPE * 2)
        .replace("%", _LIKE_ESCAPE + "%")
        .replace("_", _LIKE_ESCAPE + "_")
    )


def _case_variants(term: str) -> list[str]:
    """Регістрові варіанти слова для пошуку."""
    variants: list[str] = []
    for candidate in (term, term.lower(), term.upper(), term.capitalize(), term.title()):
        value = candidate.strip()
        if value and value not in variants:
            variants.append(value)
    return variants or [term]


def _contains_any(column: ColumnElement[str], term: str) -> ColumnElement[bool]:
    """Умова "містить" без урахування регістру, сумісна з SQLite.

    У SQLite ``LIKE`` ігнорує регістр лише для ASCII, тому для кирилиці колонка
    порівнюється одразу з кількома регістровими варіантами слова.
    """
    patterns = [f"%{_escape_like(variant)}%" for variant in _case_variants(term)]
    return or_(*[column.like(pattern, escape=_LIKE_ESCAPE) for pattern in patterns])


def _coupon_filters(
    *,
    text: str | None = None,
    brand: str | None = None,
    category: str | None = None,
    only_active: bool = True,
    include_expired: bool = False,
    allow_vip: bool = True,
    vip_only: bool = False,
    now: datetime | None = None,
) -> list[ColumnElement[bool]]:
    """SQL-умови для вибірки купонів (спільні для search/count/random)."""
    conditions: list[ColumnElement[bool]] = []

    if only_active:
        conditions.append(Coupon.is_active.is_(True))

    if not include_expired:
        moment = now or utcnow()
        conditions.append(or_(Coupon.date_end.is_(None), Coupon.date_end > moment))

    if not allow_vip:
        conditions.append(Coupon.is_vip.is_(False))
    if vip_only:
        conditions.append(Coupon.is_vip.is_(True))

    brand_name = _clean_str(brand)
    if brand_name:
        conditions.append(_contains_any(Coupon.brand_name, brand_name))

    category_name = _clean_str(category)
    if category_name:
        conditions.append(_contains_any(Coupon.category, category_name))

    search_text = _clean_str(text, _MAX_SEARCH_LENGTH)
    if search_text:
        conditions.append(
            or_(
                _contains_any(Coupon.title, search_text),
                _contains_any(Coupon.brand_name, search_text),
                _contains_any(Coupon.promocode, search_text),
                _contains_any(Coupon.discount, search_text),
                _contains_any(Coupon.description, search_text),
                _contains_any(Coupon.category, search_text),
            )
        )

    return conditions


def _scalar_int(result: Any) -> int:
    """Безпечне перетворення результату агрегатного запиту у ``int``."""
    return int(result or 0)


# --------------------------------------------------------------------------- #
#  Користувачі
# --------------------------------------------------------------------------- #

async def get_user_by_id(session: AsyncSession, user_id: int) -> User | None:
    """Юзер за первинним ключем таблиці ``users``."""
    return await session.get(User, int(user_id))


async def get_user_by_tg_id(session: AsyncSession, tg_id: int) -> User | None:
    """Юзер за Telegram ID."""
    statement = select(User).where(User.tg_id == int(tg_id))
    return (await session.execute(statement)).scalar_one_or_none()


async def register_user(
    session: AsyncSession,
    tg_id: int,
    username: str | None = None,
    full_name: str | None = None,
) -> User:
    """Створює юзера, а якщо він уже є — оновлює актуальні дані профілю."""
    user = await get_user_by_tg_id(session, tg_id)
    if user is None:
        user = User(
            tg_id=int(tg_id),
            username=_clean_str(username, 64),
            full_name=_clean_str(full_name, 255),
        )
        session.add(user)
    else:
        new_username = _clean_str(username, 64)
        if new_username and new_username != user.username:
            user.username = new_username
        new_full_name = _clean_str(full_name, 255)
        if new_full_name and new_full_name != user.full_name:
            user.full_name = new_full_name
    await session.commit()
    return user


async def get_or_register_user(
    session: AsyncSession,
    tg_id: int,
    username: str | None = None,
    full_name: str | None = None,
) -> tuple[User, bool]:
    """Повертає ``(user, is_new)`` — зручно для мідлварі та хендлера ``/start``.

    На відміну від чистого "get or create", профіль існуючого юзера теж
    оновлюється: користувач може змінити ``username`` чи ім'я, а бот має
    тримати актуальні дані.
    """
    is_new = await get_user_by_tg_id(session, tg_id) is None
    user = await register_user(session, tg_id, username, full_name)
    return user, is_new


async def update_user_profile(
    session: AsyncSession,
    tg_id: int,
    username: str | None = None,
    full_name: str | None = None,
) -> User | None:
    """Оновлює профіль існуючого юзера (не створює нового)."""
    user = await get_user_by_tg_id(session, tg_id)
    if user is None:
        return None
    new_username = _clean_str(username, 64)
    if new_username is not None:
        user.username = new_username
    new_full_name = _clean_str(full_name, 255)
    if new_full_name is not None:
        user.full_name = new_full_name
    await session.commit()
    return user


async def count_users(session: AsyncSession) -> int:
    """Загальна кількість зареєстрованих юзерів."""
    return _scalar_int(await session.scalar(select(func.count()).select_from(User)))


async def count_users_created_since(session: AsyncSession, since: datetime) -> int:
    """Скільки юзерів з'явилося після ``since``."""
    statement = select(func.count()).select_from(User).where(User.created_at >= since)
    return _scalar_int(await session.scalar(statement))


async def list_users(
    session: AsyncSession,
    limit: int = 50,
    offset: int = 0,
    newest_first: bool = True,
) -> list[User]:
    """Список юзерів для адмін-команди ``/users``."""
    ordering = User.created_at.desc() if newest_first else User.created_at.asc()
    statement = select(User).order_by(ordering, User.id.desc()).limit(int(limit)).offset(int(offset))
    return list((await session.scalars(statement)).all())


async def delete_user(session: AsyncSession, user_id: int) -> bool:
    """Видаляє юзера разом з його платежами (FK ``ON DELETE CASCADE``)."""
    user = await session.get(User, int(user_id))
    if user is None:
        return False
    await session.delete(user)
    await session.commit()
    return True


# --------------------------------------------------------------------------- #
#  VIP-підписка
# --------------------------------------------------------------------------- #

async def grant_vip(
    session: AsyncSession,
    user: User,
    plan: VipPlan | str,
    *,
    days: int | None = None,
    now: datetime | None = None,
    commit: bool = True,
) -> User:
    """Активує або продовжує VIP-підписку.

    Продовження накопичується: якщо VIP ще активний, нові дні додаються до
    чинної дати ``vip_expires_at``. Для :attr:`VipPlan.FOREVER` встановлюється
    безстроковий VIP (``vip_expires_at = None``).

    :param plan: тариф (``VipPlan`` або рядок на кшталт ``"vip_1m"``).
    :param days: тривалість у днях; якщо не передано — береться з налаштувань
        (``VIP_DAYS_1M`` / ``VIP_DAYS_3M``).
    """
    resolved_plan = VipPlan.parse(plan)
    if resolved_plan is None:
        raise ValueError(f"Невідомий VIP-тариф: {plan!r}")

    moment = now or utcnow()
    if resolved_plan.is_unlimited:
        user.is_vip = True
        user.vip_expires_at = None
    else:
        duration = days if days is not None else get_settings().vip_days(resolved_plan)
        if duration is None or int(duration) <= 0:
            raise ValueError(f"Некоректна тривалість тарифу {resolved_plan.value!r}: {duration!r}")
        base = moment
        if user.is_vip and user.vip_expires_at is not None and user.vip_expires_at > moment:
            base = user.vip_expires_at  # залишок чинної підписки не зникає
        user.vip_expires_at = base + timedelta(days=int(duration))
        user.is_vip = True

    if commit:
        await session.commit()
    else:
        await session.flush()
    return user


async def set_vip(
    session: AsyncSession,
    user: User,
    expires_at: datetime | None,
    *,
    is_vip: bool = True,
) -> User:
    """Примусово встановлює статус VIP (адмін-команди на кшталт ``/givevip``)."""
    user.is_vip = bool(is_vip)
    user.vip_expires_at = expires_at
    await session.commit()
    return user


async def revoke_vip(session: AsyncSession, user: User) -> User:
    """Вимикає VIP у юзера."""
    user.is_vip = False
    user.vip_expires_at = None
    await session.commit()
    return user


async def refresh_vip_status(session: AsyncSession, user: User, now: datetime | None = None) -> User:
    """Знімає прапорець VIP, якщо підписка прострочена.

    Викликається в обробниках, щоб статус у пам'яті збігався з фактичним навіть
    до того, як відпрацює планувальник.
    """
    moment = now or utcnow()
    if user.is_vip and user.vip_expires_at is not None and user.vip_expires_at <= moment:
        user.is_vip = False
        await session.commit()
    return user


async def deactivate_expired_vip(session: AsyncSession, now: datetime | None = None) -> int:
    """Масово вимикає прострочений VIP. Повертає кількість оновлених юзерів."""
    moment = now or utcnow()
    statement = (
        update(User)
        .where(
            User.is_vip.is_(True),
            User.vip_expires_at.is_not(None),
            User.vip_expires_at <= moment,
        )
        .values(is_vip=False)
    )
    result = await session.execute(statement)
    await session.commit()
    return int(result.rowcount or 0)


async def count_vip_users(
    session: AsyncSession,
    *,
    only_active: bool = True,
    now: datetime | None = None,
) -> int:
    """Кількість VIP-юзерів (``only_active=False`` — також прострочених)."""
    conditions: list[ColumnElement[bool]] = [User.is_vip.is_(True)]
    if only_active:
        moment = now or utcnow()
        conditions.append(or_(User.vip_expires_at.is_(None), User.vip_expires_at > moment))
    statement = select(func.count()).select_from(User).where(*conditions)
    return _scalar_int(await session.scalar(statement))


async def list_vip_users(
    session: AsyncSession,
    *,
    only_active: bool = True,
    limit: int = 100,
    offset: int = 0,
    now: datetime | None = None,
) -> list[User]:
    """VIP-юзери, відсортовані за датою закінчення підписки (безстрокові — перші)."""
    conditions: list[ColumnElement[bool]] = [User.is_vip.is_(True)]
    if only_active:
        moment = now or utcnow()
        conditions.append(or_(User.vip_expires_at.is_(None), User.vip_expires_at > moment))
    statement = (
        select(User)
        .where(*conditions)
        .order_by(User.vip_expires_at.is_(None).desc(), User.vip_expires_at.asc(), User.id.desc())
        .limit(int(limit))
        .offset(int(offset))
    )
    return list((await session.scalars(statement)).all())


async def list_expired_vip_users(
    session: AsyncSession,
    *,
    now: datetime | None = None,
    limit: int = 500,
    offset: int = 0,
) -> list[User]:
    """Юзери з активним прапорцем VIP, у яких підписка вже прострочена.

    Потрібно планувальнику: спершу надсилаємо повідомлення про закінчення
    підписки, потім :func:`deactivate_expired_vip` знімає ``is_vip`` — завдяки
    цьому користувач отримує рівно одне повідомлення про закінчення.
    """
    moment = now or utcnow()
    statement = (
        select(User)
        .where(
            User.is_vip.is_(True),
            User.vip_expires_at.is_not(None),
            User.vip_expires_at <= moment,
        )
        .order_by(User.vip_expires_at.asc(), User.id.asc())
        .limit(int(limit))
        .offset(int(offset))
    )
    return list((await session.scalars(statement)).all())


# --------------------------------------------------------------------------- #
#  Купони: додавання та оновлення
# --------------------------------------------------------------------------- #

# Admitad періодично змінює назви полів у відповіді, тому передбачаємо
# ключі-альтернативи: якщо API щось перейменує, достатньо додати ключ сюди.
_ID_KEYS = ("id", "coupon_id", "code_id")
_BRAND_KEYS = ("brand_name", "brand", "merchant", "advertiser_name")
_TITLE_KEYS = ("name", "title", "coupon_name")
_PROMOCODE_KEYS = ("code", "coupon", "coupon_code", "promocode", "promocode_code")
_LINK_KEYS = ("url", "goto_link", "link", "landmark_url", "deep_link")
_DESCRIPTION_KEYS = ("description", "coupon_description", "text")
_DISCOUNT_KEYS = ("discount", "discount_value", "sale", "size")
_CATEGORY_KEYS = ("category_name", "category", "rubric_name")
_DATE_END_KEYS = ("date_end", "end_date", "date_expired", "valid_until")
_VIP_KEYS = ("is_vip", "vip", "premium")

# поля, які оновлюються під час синхронізації з Admitad
_SYNC_FIELDS = (
    "brand_name",
    "category",
    "title",
    "description",
    "promocode",
    "discount",
    "goto_link",
    "date_end",
    "is_vip",
)
# поля купона, доступні для ручного редагування адміном
_EDITABLE_FIELDS = frozenset((*_SYNC_FIELDS, "is_active"))
# обов'язкові текстові поля — їх не можна "очистити"
_REQUIRED_TEXT_FIELDS = frozenset({"brand_name", "title", "goto_link"})
_TEXT_LIMITS: dict[str, int | None] = {
    "brand_name": 255,
    "category": 128,
    "title": 512,
    "description": None,
    "promocode": 128,
    "discount": 64,
    "goto_link": 1024,
}
# скільки значень можна передати в одному запиті до SQLite
_SQL_IN_CHUNK = 400


def coupon_from_admitad(raw: Mapping[str, Any]) -> Coupon | None:
    """Будує :class:`Coupon` із "сирої" відповіді Admitad Coupons API.

    Повертає ``None``, якщо запис неможливо показати в боті: немає id, немає
    ані кода, ані назви, або відсутнє клікабельне посилання.
    Об'єкт у сесію не додається — це роблять :func:`upsert_coupon` та
    :func:`upsert_coupons`.
    """
    admitad_id = _first_key(raw, *_ID_KEYS)
    if admitad_id is None:
        return None

    promocode = _clean_str(_first_key(raw, *_PROMOCODE_KEYS), _TEXT_LIMITS["promocode"])
    title = _clean_str(_first_key(raw, *_TITLE_KEYS), _TEXT_LIMITS["title"])
    if not promocode and not title:
        return None

    goto_link = _clean_str(_first_key(raw, *_LINK_KEYS), _TEXT_LIMITS["goto_link"])
    if not goto_link:
        return None

    brand_name = (
        _clean_str(_first_key(raw, *_BRAND_KEYS), _TEXT_LIMITS["brand_name"])
        or _clean_str(title, _TEXT_LIMITS["brand_name"])
        or "Без бренду"
    )
    description = _clean_str(_first_key(raw, *_DESCRIPTION_KEYS))
    if description and description == title:
        description = None  # не дублюємо той самий текст у повідомленні

    return Coupon(
        admitad_id=_as_str(admitad_id)[:64],
        brand_name=brand_name,
        category=_clean_str(_first_key(raw, *_CATEGORY_KEYS), _TEXT_LIMITS["category"]),
        title=title or promocode or brand_name,
        description=description,
        promocode=promocode,
        discount=_clean_str(_first_key(raw, *_DISCOUNT_KEYS), _TEXT_LIMITS["discount"]),
        goto_link=goto_link,
        date_end=_parse_datetime(_first_key(raw, *_DATE_END_KEYS)),
        is_vip=_as_bool(_first_key(raw, *_VIP_KEYS)),
        is_active=True,
    )


def _coupon_payload(item: Coupon | Mapping[str, Any] | None) -> Coupon | None:
    """Нормалізує вхідні дані (модель або dict з API) в об'єкт :class:`Coupon`."""
    if isinstance(item, Coupon):
        return item
    if isinstance(item, Mapping):
        return coupon_from_admitad(item)
    return None


def _apply_coupon_changes(target: Coupon, source: Coupon, *, now: datetime | None = None) -> None:
    """Копіює актуальні поля з ``source`` у ``target`` та активує купон з API.

    Якщо Admitad знову повернув купон, прихований через попередню відсутність,
    його потрібно знову показувати.
    """
    for field in _SYNC_FIELDS:
        setattr(target, field, getattr(source, field))
    target.is_active = True
    target.updated_at = now or utcnow()


async def get_coupon_by_id(session: AsyncSession, coupon_id: int) -> Coupon | None:
    """Купон за первинним ключем."""
    return await session.get(Coupon, int(coupon_id))


async def get_coupon_by_admitad_id(session: AsyncSession, admitad_id: str) -> Coupon | None:
    """Купон за зовнішнім id з Admitad."""
    statement = select(Coupon).where(Coupon.admitad_id == _as_str(admitad_id)[:64])
    return (await session.execute(statement)).scalar_one_or_none()


async def upsert_coupon(
    session: AsyncSession,
    item: Coupon | Mapping[str, Any],
    *,
    now: datetime | None = None,
) -> tuple[Coupon, bool]:
    """Створює або оновлює один купон. Повертає ``(coupon, created)``."""
    coupon = _coupon_payload(item)
    if coupon is None:
        raise ValueError("Не вдалося розібрати дані купона: бракує обов'язкових полів")

    existing = await get_coupon_by_admitad_id(session, coupon.admitad_id)
    if existing is None:
        session.add(coupon)
        await session.commit()
        return coupon, True

    _apply_coupon_changes(existing, coupon, now=now)
    await session.commit()
    return existing, False


async def upsert_coupons(
    session: AsyncSession,
    items: Iterable[Coupon | Mapping[str, Any]],
    *,
    now: datetime | None = None,
) -> SyncStats:
    """Пакетна синхронізація купонів — основна функція для задачі з Admitad.

    Замість N перевірок "чи є такий купон" робиться одна вибірка по
    ``admitad_id`` (чанками, щоб не впертися в ліміт параметрів SQLite).
    Дублікати в межах одного виклику об'єднуються — залишається останній.
    """
    moment = now or utcnow()
    unique: dict[str, Coupon] = {}
    skipped = 0

    for raw in items:
        coupon = _coupon_payload(raw)
        if coupon is None:
            skipped += 1
            continue
        unique[coupon.admitad_id] = coupon

    if not unique:
        return SyncStats(inserted=0, updated=0, skipped=skipped)

    admitad_ids = list(unique)
    existing_map: dict[str, Coupon] = {}
    for start in range(0, len(admitad_ids), _SQL_IN_CHUNK):
        chunk = admitad_ids[start : start + _SQL_IN_CHUNK]
        statement = select(Coupon).where(Coupon.admitad_id.in_(chunk))
        for coupon in (await session.scalars(statement)).all():
            existing_map[coupon.admitad_id] = coupon

    inserted = updated = 0
    for coupon in unique.values():
        existing = existing_map.get(coupon.admitad_id)
        if existing is None:
            session.add(coupon)
            inserted += 1
        else:
            _apply_coupon_changes(existing, coupon, now=moment)
            updated += 1

    await session.commit()
    return SyncStats(inserted=inserted, updated=updated, skipped=skipped)


async def update_coupon(session: AsyncSession, coupon_id: int, **changes: Any) -> Coupon | None:
    """Часткове оновлення полів купона (ручне редагування адміном)."""
    coupon = await session.get(Coupon, int(coupon_id))
    if coupon is None:
        return None

    unknown = set(changes) - _EDITABLE_FIELDS
    if unknown:
        raise ValueError(f"Невідомі поля купона: {', '.join(sorted(unknown))}")

    for field, raw_value in changes.items():
        if field == "date_end":
            setattr(coupon, field, _parse_datetime(raw_value))
        elif field in {"is_vip", "is_active"}:
            setattr(coupon, field, _as_bool(raw_value))
        else:
            value = _clean_str(raw_value, _TEXT_LIMITS.get(field))
            if value is None and field in _REQUIRED_TEXT_FIELDS:
                continue  # обов'язкове поле не можна очистити
            setattr(coupon, field, value)

    coupon.updated_at = utcnow()
    await session.commit()
    return coupon


async def set_coupon_active(
    session: AsyncSession,
    coupon_id: int,
    is_active: bool,
) -> Coupon | None:
    """Показує або приховує купон (модерація без видалення)."""
    coupon = await session.get(Coupon, int(coupon_id))
    if coupon is None:
        return None
    coupon.is_active = bool(is_active)
    coupon.updated_at = utcnow()
    await session.commit()
    return coupon


async def delete_coupon(session: AsyncSession, coupon_id: int) -> bool:
    """Видаляє купон. Повертає ``True``, якщо запис існував."""
    result = await session.execute(delete(Coupon).where(Coupon.id == int(coupon_id)))
    await session.commit()
    return int(result.rowcount or 0) > 0


# --------------------------------------------------------------------------- #
#  Купони: пошук, вибірки, обслуговування
# --------------------------------------------------------------------------- #

async def search_coupons(
    session: AsyncSession,
    *,
    text: str | None = None,
    brand: str | None = None,
    category: str | None = None,
    only_active: bool = True,
    include_expired: bool = False,
    allow_vip: bool = True,
    vip_only: bool = False,
    limit: int = 20,
    offset: int = 0,
    now: datetime | None = None,
) -> list[Coupon]:
    """Пошук купонів за текстом / брендом / категорією.

    :param allow_vip: ``False`` — прибрати VIP-ексклюзиви (для звичайних юзерів).
    :param vip_only: ``True`` — показати лише VIP-ексклюзиви.
    Сортування: спочатку ті, у яких швидше закінчується термін дії.
    """
    conditions = _coupon_filters(
        text=text,
        brand=brand,
        category=category,
        only_active=only_active,
        include_expired=include_expired,
        allow_vip=allow_vip,
        vip_only=vip_only,
        now=now,
    )
    statement = (
        select(Coupon)
        .where(*conditions)
        .order_by(Coupon.date_end.is_(None), Coupon.date_end.asc(), Coupon.id.desc())
        .limit(int(limit))
        .offset(int(offset))
    )
    return list((await session.scalars(statement)).all())


async def count_coupons(
    session: AsyncSession,
    *,
    text: str | None = None,
    brand: str | None = None,
    category: str | None = None,
    only_active: bool = True,
    include_expired: bool = False,
    allow_vip: bool = True,
    vip_only: bool = False,
    now: datetime | None = None,
) -> int:
    """Кількість купонів, що задовольняють ті самі фільтри, що й :func:`search_coupons`."""
    conditions = _coupon_filters(
        text=text,
        brand=brand,
        category=category,
        only_active=only_active,
        include_expired=include_expired,
        allow_vip=allow_vip,
        vip_only=vip_only,
        now=now,
    )
    statement = select(func.count()).select_from(Coupon).where(*conditions)
    return _scalar_int(await session.scalar(statement))


async def get_random_coupon(
    session: AsyncSession,
    *,
    user_is_vip: bool = False,
    text: str | None = None,
    brand: str | None = None,
    category: str | None = None,
    exclude_ids: Iterable[int] = (),
    now: datetime | None = None,
) -> Coupon | None:
    """Випадковий доступний купон (команда ``/random``, щоденна розсилка)."""
    conditions = _coupon_filters(
        text=text,
        brand=brand,
        category=category,
        allow_vip=user_is_vip,
        now=now,
    )
    excluded = [int(value) for value in exclude_ids]
    if excluded:
        conditions.append(Coupon.id.notin_(excluded))

    statement = select(Coupon).where(*conditions).order_by(func.random()).limit(1)
    return (await session.scalars(statement)).first()


async def list_brands(
    session: AsyncSession,
    *,
    only_active: bool = True,
    include_expired: bool = False,
    limit: int = 100,
    now: datetime | None = None,
) -> list[tuple[str, int]]:
    """Бренди з кількістю купонів: ``[("Rozetka", 12), ...]`` — для клавіатури."""
    conditions = _coupon_filters(
        only_active=only_active,
        include_expired=include_expired,
        now=now,
    )
    statement = (
        select(Coupon.brand_name, func.count(Coupon.id))
        .where(*conditions)
        .group_by(Coupon.brand_name)
        .order_by(func.count(Coupon.id).desc(), Coupon.brand_name.asc())
        .limit(int(limit))
    )
    return [(str(brand), int(total)) for brand, total in (await session.execute(statement)).all()]


async def list_categories(
    session: AsyncSession,
    *,
    only_active: bool = True,
    include_expired: bool = False,
    limit: int = 100,
    now: datetime | None = None,
) -> list[tuple[str, int]]:
    """Категорії з кількістю купонів: ``[("Electronics", 30), ...]``."""
    conditions = _coupon_filters(
        only_active=only_active,
        include_expired=include_expired,
        now=now,
    )
    conditions.append(Coupon.category.is_not(None))
    statement = (
        select(Coupon.category, func.count(Coupon.id))
        .where(*conditions)
        .group_by(Coupon.category)
        .order_by(func.count(Coupon.id).desc(), Coupon.category.asc())
        .limit(int(limit))
    )
    return [
        (str(category), int(total))
        for category, total in (await session.execute(statement)).all()
        if category
    ]


async def deactivate_expired_coupons(session: AsyncSession, now: datetime | None = None) -> int:
    """Приховує купони з вичерпаним терміном дії (історія залишається в БД)."""
    moment = now or utcnow()
    statement = (
        update(Coupon)
        .where(
            Coupon.is_active.is_(True),
            Coupon.date_end.is_not(None),
            Coupon.date_end <= moment,
        )
        .values(is_active=False, updated_at=moment)
    )
    result = await session.execute(statement)
    await session.commit()
    return int(result.rowcount or 0)


async def delete_expired_coupons(
    session: AsyncSession,
    *,
    grace_days: int = 7,
    now: datetime | None = None,
) -> int:
    """Видаляє купони, термін дії яких закінчився давніше за ``grace_days``."""
    moment = now or utcnow()
    cutoff = moment - timedelta(days=max(int(grace_days), 0))
    statement = delete(Coupon).where(Coupon.date_end.is_not(None), Coupon.date_end <= cutoff)
    result = await session.execute(statement)
    await session.commit()
    return int(result.rowcount or 0)


async def get_all_admitad_ids(session: AsyncSession, *, only_active: bool = False) -> list[str]:
    """Всі ``admitad_id`` з таблиці — для порівняння з черговою відповіддю API."""
    statement = select(Coupon.admitad_id)
    if only_active:
        statement = statement.where(Coupon.is_active.is_(True))
    return [str(value) for value in (await session.scalars(statement)).all()]


async def set_coupons_active_by_admitad_ids(
    session: AsyncSession,
    admitad_ids: Iterable[str],
    is_active: bool,
    *,
    now: datetime | None = None,
) -> int:
    """Масово показує/приховує купони за списком ``admitad_id``.

    Використовується після синхронізації: купони, які Admitad прибрав зі свого
    списку, позначаються ``is_active = False`` (історія не видаляється).
    """
    identifiers = [str(value) for value in admitad_ids if value]
    if not identifiers:
        return 0

    moment = now or utcnow()
    target = bool(is_active)
    affected = 0
    for start in range(0, len(identifiers), _SQL_IN_CHUNK):
        chunk = identifiers[start : start + _SQL_IN_CHUNK]
        statement = (
            update(Coupon)
            .where(Coupon.admitad_id.in_(chunk), Coupon.is_active.is_(not target))
            .values(is_active=target, updated_at=moment)
        )
        result = await session.execute(statement)
        affected += int(result.rowcount or 0)

    await session.commit()
    return affected


# --------------------------------------------------------------------------- #
#  Платежі у Telegram Stars (XTR)
# --------------------------------------------------------------------------- #

async def get_payment_by_charge_id(
    session: AsyncSession,
    telegram_payment_charge_id: str,
) -> Payment | None:
    """Платіж за унікальним id платежу від Telegram."""
    statement = select(Payment).where(
        Payment.telegram_payment_charge_id == _as_str(telegram_payment_charge_id)[:255]
    )
    return (await session.execute(statement)).scalar_one_or_none()


async def create_payment(
    session: AsyncSession,
    *,
    user_id: int,
    amount_stars: int,
    payload: str | None,
    telegram_payment_charge_id: str,
    commit: bool = True,
) -> Payment:
    """Зберігає успішний платіж.

    Функція ідемпотентна: якщо Telegram повторно надішле той самий
    ``telegram_payment_charge_id``, новий запис не створюється — повертається
    наявний. Це гарантує, що VIP не буде нараховано двічі.
    """
    charge_id = _as_str(telegram_payment_charge_id)
    if not charge_id:
        raise ValueError("telegram_payment_charge_id не може бути порожнім")

    existing = await get_payment_by_charge_id(session, charge_id)
    if existing is not None:
        return existing

    payment = Payment(
        user_id=int(user_id),
        amount_stars=int(amount_stars),
        payload=_clean_str(payload, 255),
        telegram_payment_charge_id=charge_id[:255],
    )
    session.add(payment)
    try:
        if commit:
            await session.commit()
        else:
            await session.flush()
    except IntegrityError:
        # перегонка двох однакових подій від Telegram: повертаємо запис конкурента
        await session.rollback()
        saved = await get_payment_by_charge_id(session, charge_id)
        if saved is None:
            raise
        return saved
    return payment


async def create_payment_once(
    session: AsyncSession,
    *,
    user_id: int,
    amount_stars: int,
    payload: str | None,
    telegram_payment_charge_id: str,
) -> tuple[Payment, bool]:
    """Create a payment with a pending transaction and report whether it is new.

    The caller controls the final commit. This lets payment recording and VIP
    activation finish atomically in one session transaction.
    """
    charge_id = _as_str(telegram_payment_charge_id)
    if not charge_id:
        raise ValueError("telegram_payment_charge_id не може бути порожнім")
    existing = await get_payment_by_charge_id(session, charge_id)
    if existing is not None:
        return existing, False

    payment = Payment(
        user_id=int(user_id),
        amount_stars=int(amount_stars),
        payload=_clean_str(payload, 255),
        telegram_payment_charge_id=charge_id[:255],
    )
    session.add(payment)
    try:
        await session.flush()
    except IntegrityError:
        await session.rollback()
        saved = await get_payment_by_charge_id(session, charge_id)
        if saved is None:
            raise
        return saved, False
    return payment, True


async def list_user_payments(
    session: AsyncSession,
    user_id: int,
    limit: int = 20,
    offset: int = 0,
) -> list[Payment]:
    """Історія платежів юзера (свіжі попереду)."""
    statement = (
        select(Payment)
        .where(Payment.user_id == int(user_id))
        .order_by(Payment.created_at.desc(), Payment.id.desc())
        .limit(int(limit))
        .offset(int(offset))
    )
    return list((await session.scalars(statement)).all())


async def count_payments(session: AsyncSession, since: datetime | None = None) -> int:
    """Кількість платежів (``since`` — лише новіші за вказану дату)."""
    statement = select(func.count()).select_from(Payment)
    if since is not None:
        statement = statement.where(Payment.created_at >= since)
    return _scalar_int(await session.scalar(statement))


async def sum_stars(session: AsyncSession, since: datetime | None = None) -> int:
    """Сумарна кількість зарахованих Telegram Stars (XTR)."""
    statement = select(func.coalesce(func.sum(Payment.amount_stars), 0))
    if since is not None:
        statement = statement.where(Payment.created_at >= since)
    return _scalar_int(await session.scalar(statement))


async def count_paying_users(session: AsyncSession, since: datetime | None = None) -> int:
    """Скільки різних юзерів хоч раз платили."""
    statement = select(func.count(func.distinct(Payment.user_id)))
    if since is not None:
        statement = statement.where(Payment.created_at >= since)
    return _scalar_int(await session.scalar(statement))


# --------------------------------------------------------------------------- #
#  Статистика для адміна
# --------------------------------------------------------------------------- #

async def get_admin_stats(
    session: AsyncSession,
    *,
    now: datetime | None = None,
    window_days: int = 7,
    top_brands_limit: int = 5,
) -> dict[str, Any]:
    """Зведена статистика для адмін-команди ``/stats``.

    Ключі словника можна напряму вставляти в текст повідомлення; значення —
    цілі числа, дата або список пар ``(назва, кількість)``.
    """
    moment = now or utcnow()
    window_start = moment - timedelta(days=max(int(window_days), 1))

    expired_vip = _scalar_int(
        await session.scalar(
            select(func.count())
            .select_from(User)
            .where(
                User.is_vip.is_(True),
                User.vip_expires_at.is_not(None),
                User.vip_expires_at <= moment,
            )
        )
    )
    unlimited_vip = _scalar_int(
        await session.scalar(
            select(func.count())
            .select_from(User)
            .where(User.is_vip.is_(True), User.vip_expires_at.is_(None))
        )
    )
    stale_coupons = _scalar_int(
        await session.scalar(
            select(func.count())
            .select_from(Coupon)
            .where(
                Coupon.is_active.is_(True),
                Coupon.date_end.is_not(None),
                Coupon.date_end <= moment,
            )
        )
    )
    new_coupons = _scalar_int(
        await session.scalar(
            select(func.count()).select_from(Coupon).where(Coupon.created_at >= window_start)
        )
    )
    brands_total = _scalar_int(
        await session.scalar(select(func.count(func.distinct(Coupon.brand_name))))
    )

    return {
        "collected_at": moment,
        "window_days": int(window_days),
        # юзери
        "users_total": await count_users(session),
        "users_new_24h": await count_users_created_since(session, moment - timedelta(days=1)),
        f"users_new_{window_days}d": await count_users_created_since(session, window_start),
        # VIP-підписка
        "vip_active": await count_vip_users(session, only_active=True, now=moment),
        "vip_all_time": await count_vip_users(session, only_active=False, now=moment),
        "vip_unlimited": unlimited_vip,
        "vip_expired": expired_vip,
        # купони
        "coupons_total": await count_coupons(session, only_active=False, include_expired=True),
        "coupons_available": await count_coupons(session),
        "coupons_vip_only": await count_coupons(session, vip_only=True),
        f"coupons_new_{window_days}d": new_coupons,
        "coupons_stale": stale_coupons,
        "brands_total": brands_total,
        "top_brands": await list_brands(session, limit=top_brands_limit),
        # платежі
        "payments_total": await count_payments(session),
        f"payments_{window_days}d": await count_payments(session, window_start),
        "stars_total": await sum_stars(session),
        f"stars_{window_days}d": await sum_stars(session, window_start),
        "paying_users": await count_paying_users(session),
    }








