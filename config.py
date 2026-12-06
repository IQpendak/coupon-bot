"""Централізовані налаштування застосунку.

Єдине джерело конфігурації — змінні оточення або файл ``.env``
(зразок: ``.env.example``). Валідацію виконує ``pydantic-settings``, тому
незаповнені чи некоректні значення видно одразу при старті, а не в рантаймі.

Використання::

    from config import get_settings

    settings = get_settings()               # значення кешується
    if settings.is_admin(event.from_user.id):
        ...
"""

from __future__ import annotations

import logging
import os
import re
from functools import lru_cache
from typing import Annotated, Any, Literal

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from database.models import VipPlan

__all__ = ["Settings", "get_settings"]

logger = logging.getLogger(__name__)

# Файл з налаштуваннями можна замінити змінною оточення: самоперевірки та
# деплой-скрипти запускаються з BOT_ENV_FILE=/dev/null, щоб випадково не
# прочитати бойовий .env (наприклад, з ще не заповненими ADMITAD_*).
_ENV_FILE = os.getenv("BOT_ENV_FILE", ".env")

# ADMIN_IDS можна задавати як "123,456", "123 456", "123;456" або JSON-масив
_INT_LIST_SPLITTER = re.compile(r"[,;\s]+")

# списки слів (VIP_KEYWORDS) розділяємо лише комокою/крапкою з комою,
# бо ключове слово може містити пробіл ("only for vip")
_KEYWORD_SPLITTER = re.compile(r"[,;]+")

_LOG_LEVELS = frozenset({"CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG"})

# префікси URL, які працюють з SQLAlchemy async-engine
_ASYNC_DB_SCHEMES = ("sqlite+aiosqlite", "postgresql+asyncpg", "mysql+aiomysql", "mariadb+asyncmy")


class Settings(BaseSettings):
    """Налаштування бота, Admitad, VIP-тарифів та бази даних."""

    model_config = SettingsConfigDict(
        env_file=_ENV_FILE,
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # ------------------------------- Telegram -------------------------------
    BOT_TOKEN: str = Field(default="", repr=False)
    # NoDecode вимикає JSON-декодування, тому валідатор нижче бачить сирий рядок
    ADMIN_IDS: Annotated[list[int], NoDecode] = Field(default_factory=list)

    # ------------------------------- Admitad --------------------------------
    ADMITAD_CLIENT_ID: str = Field(default="", repr=False)
    ADMITAD_CLIENT_SECRET: str = Field(default="", repr=False)
    # знадобиться лише якщо ADMITAD_GRANT_TYPE=refresh_token
    ADMITAD_REFRESH_TOKEN: str = Field(default="", repr=False)
    ADMITAD_WEBSITE_ID: str = Field(default="")
    ADMITAD_API_BASE_URL: str = "https://api.admitad.com"
    ADMITAD_TOKEN_PATH: str = "/token/"
    ADMITAD_COUPONS_PATH: str = "/coupons/website/{website_id}/"
    # Запасний ендпоінт: ``/coupons/website/{id}/`` видає лише ті купони, які
    # Admitad схвалив конкретно для вашого майданчика (їх може бути 0), а
    # загальна стрічка ``/coupons/`` — завжди щось дає. Якщо основний шлях
    # повернув порожньо, клієнт автоматично пробує запасний.
    ADMITAD_FALLBACK_COUPONS_PATH: str = "/coupons/"
    # необов'язковий регіон запиту (UA, PL, ...); порожньо — як вирішить API
    ADMITAD_REGION: str = ""
    ADMITAD_GRANT_TYPE: Literal["client_credentials", "refresh_token"] = "client_credentials"
    # ``coupons_for_website`` обов'язковий для /coupons/website/{id}/ — без нього
    # Admitad відповідає 403 "insufficient scope"
    ADMITAD_SCOPE: str = "coupons coupons_for_website advcampaigns_for_website"
    ADMITAD_LANG: str = "uk"
    ADMITAD_PAGE_SIZE: int = Field(default=100, ge=1, le=1000)
    # захист від нескінченного циклу пагінації
    ADMITAD_MAX_PAGES: int = Field(default=50, ge=1, le=1000)
    ADMITAD_REQUEST_TIMEOUT: float = Field(default=30.0, gt=0)
    ADMITAD_MAX_RETRIES: int = Field(default=3, ge=0, le=10)
    # множник експоненційної паузи між повторами (1.5 -> 1.5с, 3.0с, 6.0с)
    ADMITAD_RETRY_BACKOFF: float = Field(default=1.5, gt=0)
    # оновлювати токен за N секунд до фактичного закінчення терміну дії
    ADMITAD_TOKEN_SAFETY_MARGIN: int = Field(default=300, ge=0)

    # ------------------------- VIP (Telegram Stars / XTR) --------------------
    VIP_PRICE_1M: int = Field(default=250, ge=1)
    VIP_PRICE_3M: int = Field(default=650, ge=1)
    VIP_PRICE_FOREVER: int = Field(default=1500, ge=1)
    VIP_DAYS_1M: int = Field(default=31, ge=1)
    VIP_DAYS_3M: int = Field(default=93, ge=1)
    # автоматична позначка is_vip для купонів: знижка не менше за цей відсоток
    VIP_MIN_DISCOUNT_PERCENT: int = Field(default=30, ge=1, le=100)
    # або якщо в назві/описі/знижці трапляється одне з цих слів
    VIP_KEYWORDS: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["ексклюзив", "эксклюзив", "exclusive"]
    )

    # ------------------------------- Database -------------------------------
    DATABASE_URL: str = "sqlite+aiosqlite:///./coupon_bot.db"
    SQL_ECHO: bool = False

    # --------------------------- Scheduler / service ------------------------
    # інтервал синхронізації купонів з Admitad
    COUPON_SYNC_INTERVAL_MINUTES: int = Field(default=180, ge=1)
    # інтервал перевірки прострочених VIP-підписок
    VIP_EXPIRY_CHECK_INTERVAL_MINUTES: int = Field(default=60, ge=1)
    # запустити першу синхронізацію одразу після старту бота
    RUN_COUPON_SYNC_ON_START: bool = True
    # через скільки днів після закінчення терміну купон остаточно видаляється
    COUPON_DELETE_GRACE_DAYS: int = Field(default=30, ge=0)
    TIMEZONE: str = "Europe/Kyiv"
    LOG_LEVEL: str = "INFO"

    # ------------------------------ валідатори ------------------------------
    @field_validator(
        "BOT_TOKEN",
        "ADMITAD_CLIENT_ID",
        "ADMITAD_CLIENT_SECRET",
        "ADMITAD_REFRESH_TOKEN",
        "ADMITAD_WEBSITE_ID",
        "ADMITAD_API_BASE_URL",
        "ADMITAD_TOKEN_PATH",
        "ADMITAD_COUPONS_PATH",
        "ADMITAD_FALLBACK_COUPONS_PATH",
        "ADMITAD_REGION",
        "ADMITAD_GRANT_TYPE",
        "ADMITAD_SCOPE",
        "ADMITAD_LANG",
        "DATABASE_URL",
        "TIMEZONE",
        mode="before",
    )
    @classmethod
    def _strip_strings(cls, value: Any) -> Any:
        return "" if value is None else str(value).strip()

    @field_validator("ADMIN_IDS", mode="before")
    @classmethod
    def _parse_admin_ids(cls, value: Any) -> Any:
        """Приймає "111,222", "111 222", 111 або [111, 222]."""
        if value is None or value == "":
            return []
        if isinstance(value, bool):
            raise ValueError("ADMIN_IDS не може бути булевим значенням")
        if isinstance(value, int):
            return [value]
        if isinstance(value, str):
            parts = [part for part in _INT_LIST_SPLITTER.split(value.strip()) if part]
            try:
                return [int(part) for part in parts]
            except ValueError as exc:  # нецифрові частини
                raise ValueError(
                    f"ADMIN_IDS має містити лише числові Telegram ID через кому: {value!r}"
                ) from exc
        if isinstance(value, (list, tuple, set, frozenset)):
            return [int(item) for item in value]
        raise ValueError(f"Некоректне значення ADMIN_IDS: {value!r}")

    @field_validator("VIP_KEYWORDS", mode="before")
    @classmethod
    def _parse_keywords(cls, value: Any) -> Any:
        """Приймає "ексклюзив, exclusive" або список; приводить до нижнього регістру."""
        if value is None or value == "":
            return []
        if isinstance(value, str):
            parts = _KEYWORD_SPLITTER.split(value)
        elif isinstance(value, (list, tuple, set, frozenset)):
            parts = [str(item) for item in value]
        else:
            raise ValueError(f"Некоректне значення VIP_KEYWORDS: {value!r}")
        unique: list[str] = []
        for part in parts:
            keyword = part.strip().lower()
            if keyword and keyword not in unique:
                unique.append(keyword)
        return unique

    @field_validator("ADMITAD_WEBSITE_ID", mode="after")
    @classmethod
    def _check_website_id(cls, value: str) -> str:
        """ID майданчика зазвичай числовий, але в кабінеті Admitad трапляється
        рядок-токен. Це лише формальність: API сам відповість 404, якщо ID
        невірний. Ламати старт бота через таке некоректно — попереджаємо.
        """
        if value and not value.isdigit():
            logger.warning(
                "ADMITAD_WEBSITE_ID не схожий на числовий ID майданчика (%r). "
                "Перевір значення в кабінеті Admitad — запити до API можуть повертати 404.",
                value[:24],
            )
        return value

    @field_validator("LOG_LEVEL", mode="before")
    @classmethod
    def _normalize_log_level(cls, value: Any) -> Any:
        level = str(value or "INFO").strip().upper()
        if level not in _LOG_LEVELS:
            raise ValueError(f"LOG_LEVEL має бути одним з: {', '.join(sorted(_LOG_LEVELS))}")
        return level

    @field_validator("DATABASE_URL", mode="before")
    @classmethod
    def _check_database_url(cls, value: Any) -> Any:
        url = str(value or "").strip()
        if not url:
            raise ValueError("DATABASE_URL не може бути порожнім")
        if not url.startswith(_ASYNC_DB_SCHEMES):
            raise ValueError(
                "DATABASE_URL має використовувати async-драйвер, наприклад "
                "sqlite+aiosqlite:///./coupon_bot.db (отримано: "
                f"{url!r})"
            )
        return url

    @model_validator(mode="after")
    def _validate_runtime_values(self) -> "Settings":
        """Фатальні перевірки: без цього бот не може працювати."""
        if not self.BOT_TOKEN:
            raise ValueError(
                "BOT_TOKEN не задано. Скопіюйте .env.example у .env і вкажіть "
                "токен, виданий @BotFather."
            )
        if ":" not in self.BOT_TOKEN or len(self.BOT_TOKEN) < 20:
            raise ValueError(
                "BOT_TOKEN виглядає некоректно (очікується формат "
                "'123456789:AA...'). Перевірте значення у .env."
            )
        if self.VIP_PRICE_FOREVER < self.VIP_PRICE_1M:
            raise ValueError("VIP_PRICE_FOREVER має бути не дешевшим за VIP_PRICE_1M")
        if self.VIP_PRICE_3M < self.VIP_PRICE_1M:
            raise ValueError("VIP_PRICE_3M має бути не дешевшим за VIP_PRICE_1M")
        return self

    # ------------------------------- Telegram -------------------------------
    @property
    def admin_ids(self) -> frozenset[int]:
        """Множина Telegram ID адміністраторів."""
        return frozenset(self.ADMIN_IDS)

    def is_admin(self, tg_id: int | None) -> bool:
        """Чи є користувач адміністратором."""
        return tg_id is not None and int(tg_id) in self.admin_ids

    @property
    def bot_token_masked(self) -> str:
        """Токен без секретної частини — безпечно для логів."""
        head = self.BOT_TOKEN.split(":", 1)[0] if self.BOT_TOKEN else "<empty>"
        return f"{head}:********"

    # --------------------------------- VIP ----------------------------------
    @property
    def vip_prices(self) -> dict[VipPlan, int]:
        """Ціна тарифу у Telegram Stars."""
        return {
            VipPlan.ONE_MONTH: self.VIP_PRICE_1M,
            VipPlan.THREE_MONTHS: self.VIP_PRICE_3M,
            VipPlan.FOREVER: self.VIP_PRICE_FOREVER,
        }

    @property
    def vip_plan_days(self) -> dict[VipPlan, int | None]:
        """Тривалість тарифу у днях (``None`` — безстроково)."""
        return {
            VipPlan.ONE_MONTH: self.VIP_DAYS_1M,
            VipPlan.THREE_MONTHS: self.VIP_DAYS_3M,
            VipPlan.FOREVER: None,
        }

    @property
    def vip_plans(self) -> tuple[VipPlan, ...]:
        """Тарифи у порядку показу в меню."""
        return (VipPlan.ONE_MONTH, VipPlan.THREE_MONTHS, VipPlan.FOREVER)

    def vip_price(self, plan: VipPlan | str) -> int:
        return self.vip_prices[self.resolve_plan(plan)]

    def vip_days(self, plan: VipPlan | str) -> int | None:
        return self.vip_plan_days[self.resolve_plan(plan)]

    @staticmethod
    def resolve_plan(plan: VipPlan | str | None) -> VipPlan:
        """Рядок/payload -> VipPlan; кидає ``ValueError`` для невідомого значення."""
        resolved = VipPlan.parse(plan)
        if resolved is None:
            raise ValueError(f"Невідомий VIP-тариф: {plan!r}")
        return resolved

    # ------------------------------- Admitad --------------------------------
    @property
    def admitad_needs_website_id(self) -> bool:
        """Чи потрібен ``ADMITAD_WEBSITE_ID`` для поточного шаблону ендпоінта.

        Admitad видає купони двома шляхами:
        ``/coupons/website/{website_id}/`` (потрібен ID майданчика і scope
        ``coupons_for_website``) або загальний ``/coupons/`` (scope ``coupons``).
        Тому вимога до ID виводиться з шаблону, а не жорстко.
        """
        return "{website_id}" in self.ADMITAD_COUPONS_PATH

    @property
    def admitad_is_configured(self) -> bool:
        """Чи достатньо креденшелів для запитів до Admitad API."""
        required = [
            self.ADMITAD_CLIENT_ID,
            self.ADMITAD_CLIENT_SECRET,
        ]
        if self.admitad_needs_website_id:
            required.append(self.ADMITAD_WEBSITE_ID)
        if self.ADMITAD_GRANT_TYPE == "refresh_token":
            required.append(self.ADMITAD_REFRESH_TOKEN)
        return all(required)

    def require_admitad_credentials(self) -> None:
        """Кидає зрозумілу помилку, якщо налаштувань Admitad бракує."""
        required: dict[str, str] = {
            "ADMITAD_CLIENT_ID": self.ADMITAD_CLIENT_ID,
            "ADMITAD_CLIENT_SECRET": self.ADMITAD_CLIENT_SECRET,
        }
        if self.admitad_needs_website_id:
            required["ADMITAD_WEBSITE_ID"] = self.ADMITAD_WEBSITE_ID
        if self.ADMITAD_GRANT_TYPE == "refresh_token":
            required["ADMITAD_REFRESH_TOKEN"] = self.ADMITAD_REFRESH_TOKEN
        missing = [name for name, value in required.items() if not value]
        if missing:
            raise RuntimeError(
                "Не заповнено налаштування Admitad: "
                + ", ".join(missing)
                + ". Додайте їх у .env (зразок — .env.example). Якщо у вашому "
                  "акаунті немає прав coupons_for_website, використайте "
                  "ADMITAD_COUPONS_PATH=/coupons/ — тоді ADMITAD_WEBSITE_ID не потрібен."
            )

    @property
    def admitad_api_base(self) -> str:
        """Базовий URL Marketing API без завершального слеша."""
        return self.ADMITAD_API_BASE_URL.rstrip("/")

    @property
    def admitad_token_url(self) -> str:
        """OAuth2 ендпоінт видачі access_token."""
        return f"{self.admitad_api_base}{self.ADMITAD_TOKEN_PATH}"

    @property
    def admitad_coupons_url(self) -> str:
        """Ендпоінт списку купонів конкретного майданчика."""
        return self.admitad_url_for_path(self.ADMITAD_COUPONS_PATH)

    @property
    def admitad_fallback_coupons_url(self) -> str:
        """Запасний ендпоінт (порожній рядок, якщо fallback вимкнено)."""
        if not self.ADMITAD_FALLBACK_COUPONS_PATH.strip():
            return ""
        if self.ADMITAD_FALLBACK_COUPONS_PATH == self.ADMITAD_COUPONS_PATH:
            return ""
        return self.admitad_url_for_path(self.ADMITAD_FALLBACK_COUPONS_PATH)

    def admitad_url_for_path(self, path: str) -> str:
        """Будує повний URL з довільного шаблону шляху купонного ендпоінта."""
        template = (path or "").strip() or "/coupons/"
        if "{website_id}" not in template:
            return f"{self.admitad_api_base}{template}"
        return (
            f"{self.admitad_api_base}"
            f"{template.format(website_id=self.ADMITAD_WEBSITE_ID)}"
        )

    @property
    def admitad_token_params(self) -> dict[str, str]:
        """Параметри POST-запиту за access_token (client_credentials або refresh_token)."""
        params = {
            "grant_type": self.ADMITAD_GRANT_TYPE,
            "client_id": self.ADMITAD_CLIENT_ID,
            "client_secret": self.ADMITAD_CLIENT_SECRET,
            "scope": self.ADMITAD_SCOPE,
        }
        if self.ADMITAD_GRANT_TYPE == "refresh_token":
            params["refresh_token"] = self.ADMITAD_REFRESH_TOKEN
        return params

    # ------------------------------- Database -------------------------------
    @property
    def is_sqlite(self) -> bool:
        return self.DATABASE_URL.startswith("sqlite")


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Повертає кешований екземпляр налаштувань."""
    return Settings()


def reload_settings() -> Settings:
    """Скидає кеш (корисно в тестах після зміни змінних оточення)."""
    get_settings.cache_clear()
    return get_settings()

