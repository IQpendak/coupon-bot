"""Моделі SQLAlchemy 2.0 (async) для бота промокодів та VIP-підписки.

Ключові домовленості:
    * всі дати в БД зберігаються в **UTC** (тип :class:`UTCDateTime`), тому
      перевірка "VIP прострочений / активний" коректна незалежно від локального часу;
    * первинні ключі — цілочисельні автоінкрементні; Telegram id лежить окремо
      у полі ``tg_id`` (``BigInteger``, унікальний);
    * ``Coupon.admitad_id`` — унікальний зовнішній id з Admitad API, по ньому
      відбувається оновлення (upsert) під час синхронізації;
    * ``vip_expires_at IS NULL`` при ``is_vip == True`` означає безстроковий VIP.
"""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    TypeDecorator,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

__all__ = [
    "Base",
    "Coupon",
    "Payment",
    "User",
    "UTCDateTime",
    "VipPlan",
    "utcnow",
]


def utcnow() -> datetime:
    """Поточний момент часу у UTC (з ``tzinfo``)."""
    return datetime.now(timezone.utc)


class VipPlan(str, Enum):
    """Тарифи VIP-підписки. Значення — коротка частина ``payload`` інвойса.

    Наприклад ``payload="vip_1m"`` для ``Bot.send_invoice`` (Telegram Stars).
    """

    ONE_MONTH = "1m"
    THREE_MONTHS = "3m"
    FOREVER = "forever"

    @classmethod
    def parse(cls, value: VipPlan | str | None) -> VipPlan | None:
        """Безпечне перетворення рядка (payload, data кнопки) у тариф.

        Повертає ``None``, якщо рядок не відповідає жодному тарифу.
        """
        if value is None:
            return None
        if isinstance(value, VipPlan):
            return value
        raw = str(value).strip().lower().removeprefix("vip_").replace("-", "_")
        aliases: dict[str, VipPlan] = {
            "1m": cls.ONE_MONTH,
            "1month": cls.ONE_MONTH,
            "one_month": cls.ONE_MONTH,
            "month": cls.ONE_MONTH,
            "30d": cls.ONE_MONTH,
            "31d": cls.ONE_MONTH,
            "3m": cls.THREE_MONTHS,
            "3month": cls.THREE_MONTHS,
            "three_months": cls.THREE_MONTHS,
            "quarter": cls.THREE_MONTHS,
            "90d": cls.THREE_MONTHS,
            "93d": cls.THREE_MONTHS,
            "forever": cls.FOREVER,
            "lifetime": cls.FOREVER,
            "permanent": cls.FOREVER,
            "perm": cls.FOREVER,
        }
        return aliases.get(raw)

    @property
    def is_unlimited(self) -> bool:
        """True для безстрокового тарифу (``vip_expires_at = None``)."""
        return self is VipPlan.FOREVER

    @property
    def payload(self) -> str:
        """Значення ``payload`` для платіжного інвойса Telegram Stars."""
        return f"vip_{self.value}"


class UTCDateTime(TypeDecorator):
    """Datetime, який завжди повертається з БД timezone-aware (UTC).

    SQLite не має типу "datetime з таймзоною", тому в стовпці лежить naive-значення
    в UTC, а :class:`TypeDecorator` нормалізує його в обидва боки.
    """

    impl = DateTime
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: Any) -> datetime | None:
        if value is None:
            return None
        if not isinstance(value, datetime):
            raise TypeError(f"Очікувався datetime, отримано {type(value).__name__}")
        if value.tzinfo is None:  # вважаємо, що "наївна" дата вже в UTC
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc).replace(tzinfo=None)

    def process_result_value(self, value: datetime | None, dialect: Any) -> datetime | None:
        if value is None:
            return None
        if not isinstance(value, datetime):
            raise TypeError(f"Очікувався datetime з БД, отримано {type(value).__name__}")
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)


class Base(DeclarativeBase):
    """Базовий declarative-клас проєкту."""

    def as_dict(self) -> dict[str, Any]:
        """Просте представлення об'єкта для логування/відладки."""
        return {column.name: getattr(self, column.name) for column in self.__table__.columns}


class User(Base):
    """Користувач бота."""

    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tg_id: Mapped[int] = mapped_column(BigInteger, nullable=False, unique=True, index=True)
    username: Mapped[str | None] = mapped_column(String(64), default=None, index=True)
    full_name: Mapped[str | None] = mapped_column(String(255), default=None)
    is_vip: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, index=True)
    # None => безстроковий VIP (тариф "forever") або VIP не видавався
    vip_expires_at: Mapped[datetime | None] = mapped_column(UTCDateTime, default=None, index=True)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, nullable=False, default=utcnow, index=True
    )

    payments: Mapped[list[Payment]] = relationship(
        back_populates="user",
        cascade="all, delete-orphan",
        # selectin — щоб ``user.payments`` працював в async-контексті без MissingGreenlet
        lazy="selectin",
    )

    def has_active_vip(self, now: datetime | None = None) -> bool:
        """Чи активний VIP на момент ``now`` (перевірка в пам'яті, без SQL)."""
        if not self.is_vip:
            return False
        if self.vip_expires_at is None:
            return True
        return self.vip_expires_at > (now or utcnow())

    @property
    def vip_is_unlimited(self) -> bool:
        """True, якщо VIP безстроковий."""
        return bool(self.is_vip and self.vip_expires_at is None)

    @property
    def display_name(self) -> str:
        """Зручне ім'я юзера для адмін-повідомлень."""
        name = (self.full_name or "").strip()
        if self.username:
            handle = f"@{self.username}"
            return f"{name} ({handle})" if name else handle
        return name or f"ID {self.tg_id}"

    def __repr__(self) -> str:
        expiry = (
            f"{self.vip_expires_at:%Y-%m-%d %H:%M}" if self.vip_expires_at else "unlimited"
            if self.is_vip
            else "none"
        )
        return (
            f"<User id={self.id} tg_id={self.tg_id} username={self.username!r} "
            f"is_vip={self.is_vip} vip={expiry}>"
        )


class Coupon(Base):
    """Промокод/акція, синхронізована з Admitad (або додана адміном вручну)."""

    __tablename__ = "coupons"
    __table_args__ = (
        Index("ix_coupons_brand_category", "brand_name", "category"),
        Index("ix_coupons_active_date_end", "is_active", "date_end"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    admitad_id: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, index=True)
    brand_name: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    category: Mapped[str | None] = mapped_column(String(128), default=None, index=True)
    title: Mapped[str] = mapped_column(String(512), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, default=None)
    # None => акція без кода (тільки перехід за посиланням)
    promocode: Mapped[str | None] = mapped_column(String(128), default=None, index=True)
    discount: Mapped[str | None] = mapped_column(String(64), default=None)
    goto_link: Mapped[str] = mapped_column(String(1024), nullable=False)
    # None => акція без обмеженого терміну дії
    date_end: Mapped[datetime | None] = mapped_column(UTCDateTime, default=None, index=True)
    # True => купон доступний лише VIP-користувачам
    is_vip: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, index=True)
    # прапорець адміна: False => купон прихований, навіть якщо дата ще не вийшла
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, index=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime, nullable=False, default=utcnow, onupdate=utcnow
    )

    def is_expired(self, now: datetime | None = None) -> bool:
        """Чи вийшов термін дії купона."""
        if self.date_end is None:
            return False
        return self.date_end <= (now or utcnow())

    def is_available(self, now: datetime | None = None) -> bool:
        """Чи можна показувати купон у боті."""
        return bool(self.is_active and not self.is_expired(now))

    def is_visible_for(self, user_is_vip: bool) -> bool:
        """Чи бачить купон користувач із зазначеним статусом VIP."""
        return True if not self.is_vip else bool(user_is_vip)

    def __repr__(self) -> str:
        return (
            f"<Coupon id={self.id} admitad_id={self.admitad_id!r} brand={self.brand_name!r} "
            f"promocode={self.promocode!r} date_end={self.date_end} is_vip={self.is_vip}>"
        )


class Payment(Base):
    """Успішна оплата VIP-підписки у Telegram Stars (XTR)."""

    __tablename__ = "payments"
    __table_args__ = (Index("ix_payments_user_created", "user_id", "created_at"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    amount_stars: Mapped[int] = mapped_column(Integer, nullable=False)
    # наприклад "vip_1m" / "vip_3m" / "vip_forever"
    payload: Mapped[str | None] = mapped_column(String(255), default=None)
    # унікальний id платежу від Telegram — гарантує ідемпотентність обробки
    # ``pre_checkout_query`` / ``message.successful_payment``
    telegram_payment_charge_id: Mapped[str] = mapped_column(
        String(255), nullable=False, unique=True, index=True
    )
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, nullable=False, default=utcnow, index=True
    )

    user: Mapped[User] = relationship(back_populates="payments")

    def __repr__(self) -> str:
        return (
            f"<Payment id={self.id} user_id={self.user_id} amount_stars={self.amount_stars} "
            f"payload={self.payload!r} charge_id={self.telegram_payment_charge_id!r}>"
        )

