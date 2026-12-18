"""Клієнт Admitad Marketing API (aiohttp) та синхронізація купонів із БД.

Як це працює:
    1. ``AdmitadClient`` отримує ``access_token`` через OAuth2
       (``POST /token/``, ``grant_type=client_credentials`` за замовчуванням) і
       кешує його, оновлюючи заздалегідь або у відповідь на ``401``.
    2. ``fetch_and_sync_coupons()`` читає ``GET /coupons/website/{id}/``
       по сторінках (``offset``/``limit``), відфільтровує прострочені та явно
       неактивні купони,
       застосовує правило авто-VIP та зберігає купони через upsert.
    3. Купони, яких немає у відповіді API, приховуються (``is_active=False``),
       а остаточно видалення прострочених робить ``COUPON_DELETE_GRACE_DAYS``.

Усі записи в БД виконуються виключно функціями з ``database/requests.py``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import aiohttp
from sqlalchemy.ext.asyncio import AsyncSession

from config import Settings, get_settings
from database.models import Coupon, utcnow
from database.requests import (
    SyncStats,
    coupon_from_admitad,
    deactivate_expired_coupons,
    delete_expired_coupons,
    get_all_admitad_ids,
    set_coupons_active_by_admitad_ids,
    upsert_coupons,
)
from database.session import session_scope

logger = logging.getLogger(__name__)

__all__ = [
    "AccessToken",
    "AdmitadAPIError",
    "AdmitadAuthError",
    "AdmitadClient",
    "SyncReport",
    "apply_vip_rules",
    "extract_discount_percent",
    "normalize_admitad_coupon",
    "run_coupon_sync",
]

# HTTP-статуси, при яких має сенс повторити запит
_RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
# Стани Admitad, за якими купон уже не можна показувати в боті.
_UNAVAILABLE_STATUSES = frozenset(
    {
        "rejected",
        "declined",
        "banned",
        "archive",
        "archived",
        "trash",
        "expired",
        "disabled",
        "inactive",
        "invalid",
        "removed",
        "deleted",
    }
)
_PERCENT_RE = re.compile(r"(\d{1,3})\s*%")
_BARE_NUMBER_RE = re.compile(r"^\s*(\d{1,3})\s*$")
_DEFAULT_TOKEN_TTL_SECONDS = 3600


class AdmitadAPIError(RuntimeError):
    """Запит до Admitad завершився помилкою."""

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        url: str | None = None,
        payload: Any = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.url = url
        self.payload = payload


class AdmitadAuthError(AdmitadAPIError):
    """Помилка авторизації: неверні креденшели або відкликаний токен."""


@dataclass(slots=True)
class AccessToken:
    """Кешований OAuth2-токен разом з датою його закінчення (UTC)."""

    value: str
    expires_at: datetime

    @classmethod
    def from_payload(
        cls,
        payload: Mapping[str, Any],
        *,
        default_ttl: int = _DEFAULT_TOKEN_TTL_SECONDS,
    ) -> "AccessToken":
        raw_token = payload.get("access_token") or payload.get("accessToken")
        if not raw_token:
            raise AdmitadAuthError(
                "У відповіді Admitad немає поля access_token", payload=payload
            )
        try:
            ttl = int(payload.get("expires_in") or default_ttl)
        except (TypeError, ValueError):
            ttl = default_ttl
        ttl = max(ttl, 60)  # занадто короткий TTL — ознака некоректної відповіді
        return cls(value=str(raw_token), expires_at=utcnow() + timedelta(seconds=ttl))

    def is_expired(self, *, margin_seconds: int = 0, now: datetime | None = None) -> bool:
        """Чи треба оновити токен (з запасом ``margin_seconds`` до кінця терміну)."""
        moment = now or utcnow()
        return moment >= self.expires_at - timedelta(seconds=max(int(margin_seconds), 0))

    def __repr__(self) -> str:  # токен не повинен потрапляти в логи
        return f"<AccessToken value=*** expires_at={self.expires_at:%Y-%m-%d %H:%M:%S}>"


# --------------------------------------------------------------------------- #
#  Нормалізація та правила VIP
# --------------------------------------------------------------------------- #

def _pick(raw: Mapping[str, Any], *keys: str) -> Any:
    """Значення першого непорожнього ключа; підтримує вкладеність ("brand.name")."""
    for key in keys:
        value: Any = raw
        for part in key.split("."):
            if isinstance(value, Mapping):
                value = value.get(part)
            else:
                value = None
                break
        if value not in (None, "", [], {}):
            return value
    return None


def _is_admitad_coupon_unavailable(raw: Mapping[str, Any]) -> bool:
    status = _pick(raw, "status", "moderate_status", "state")
    if isinstance(status, str) and status.strip().lower() in _UNAVAILABLE_STATUSES:
        return True

    false_values = {"0", "false", "no", "off", "inactive", "disabled", "expired", "invalid"}
    for key in ("is_active", "active", "is_valid", "valid", "enabled", "is_enabled"):
        value = _pick(raw, key)
        if value is False or (isinstance(value, (int, float)) and value == 0):
            return True
        if isinstance(value, str) and value.strip().lower() in false_values:
            return True
    return False


def _pick_category(raw: Mapping[str, Any]) -> Any:
    """Категорія купона: рядок, вкладений словник або список ``[{name: ...}]``.

    У відповіді ``GET /coupons/`` категорії приходять списком об'єктів
    (``categories: [{"id": 4, "name": "Shoes"}, ...]``), тому беремо першу назву.
    """
    value = _pick(raw, "category.name", "category_name", "category", "rubric.name")
    if isinstance(value, Mapping):
        value = value.get("name")
    if isinstance(value, (list, tuple)):
        for item in value:
            name = item.get("name") if isinstance(item, Mapping) else item
            if isinstance(name, str) and name.strip():
                return name.strip()
        return None
    if isinstance(value, str) and value.strip():
        return value.strip()

    items = raw.get("categories")
    if isinstance(items, (list, tuple)):
        for item in items:
            name = item.get("name") if isinstance(item, Mapping) else item
            if isinstance(name, str) and name.strip():
                return name.strip()
    return None


def normalize_admitad_coupon(raw: Mapping[str, Any]) -> dict[str, Any] | None:
    """Перетворює запис Coupons API на плоский словник для шару БД.

    Admitad повертає різні форми залежно від ендпоінта: у
    ``/coupons/website/{id}/`` бренд і категорія — вкладені словники, у
    ``/coupons/`` бренд живе в ``campaign.name``, посилання — в
    ``campaign.site_url``, категорії — списком, а VIP-прапорець називається
    ``exclusive``. Тут усе це приводиться до схеми, яку розуміє
    :func:`database.requests.coupon_from_admitad`.
    """
    if not isinstance(raw, Mapping):
        return None

    admitad_id = _pick(raw, "id", "coupon_id", "code_id")
    if admitad_id in (None, ""):
        return None

    if _is_admitad_coupon_unavailable(raw):
        return None

    flat: dict[str, Any] = {
        "id": admitad_id,
        "title": _pick(raw, "name", "title", "coupon_name", "short_name"),
        "description": _pick(raw, "description", "coupon_description", "text"),
        "promocode": _pick(raw, "coupon", "code", "coupon_code", "promocode"),
        "discount": _pick(raw, "discount", "discount_value", "sale", "size"),
        "brand_name": _pick(
            raw,
            "brand.name",
            "brand_name",
            "brand",
            "campaign.name",
            "merchant.name",
            "merchant",
        ),
        "category": _pick_category(raw),
        "goto_link": _pick(
            raw,
            "url",
            "campaign.site_url",
            "landmark_url",
            "goto_link",
            "link",
            "deep_link",
        ),
        "date_end": _pick(raw, "date_end", "end_date", "date_expired", "valid_until"),
        # ``exclusive`` — офіційний прапорець Admitad «ексклюзивний купон»
        "is_vip": _pick(raw, "is_vip", "exclusive", "vip", "premium") or False,
    }
    # страховка: якщо під ключом залишився словник/список без імені — прибираємо
    return {key: value for key, value in flat.items() if not isinstance(value, (Mapping, list, tuple))}


def extract_discount_percent(*sources: Any) -> int | None:
    """Знаходить відсоток знижки серед текстових полів купона.

    Спершу шукаємо явний ``NN%``, якщо не знайшли — розглядаємо значення поля
    ``discount``, яке приходить просто числом ("20"), як відсотки.
    """
    best: int | None = None
    for source in sources:
        if source is None or isinstance(source, (Mapping, list, tuple)):
            continue
        for match in _PERCENT_RE.finditer(str(source)):
            value = int(match.group(1))
            if 0 < value <= 100:
                best = value if best is None else max(best, value)
    if best is not None:
        return best

    for source in sources:
        if source is None or isinstance(source, (Mapping, list, tuple)):
            continue
        match = _BARE_NUMBER_RE.match(str(source))
        if match:
            value = int(match.group(1))
            if 0 < value <= 100:
                return value
    return None


def apply_vip_rules(
    item: Coupon | Mapping[str, Any],
    *,
    min_discount_percent: int = 30,
    keywords: Iterable[str] = (),
) -> tuple[bool, int | None]:
    """Правило авто-VIP: велика знижка АБО ключове слово в тексті купона.

    Повертає ``(чи_VIP, знайдений_відсоток)``.
    """
    if isinstance(item, Coupon):
        title, description, discount, brand = (
            item.title,
            item.description,
            item.discount,
            item.brand_name,
        )
    else:
        title = item.get("title")
        description = item.get("description")
        discount = item.get("discount")
        brand = item.get("brand_name")

    percent = extract_discount_percent(discount, title, description)
    if percent is not None and percent >= int(min_discount_percent):
        return True, percent

    haystack = " ".join(
        part for part in (title, description, discount, brand) if isinstance(part, str)
    ).lower()
    for keyword in keywords:
        if keyword and keyword.lower() in haystack:
            return True, percent
    return False, percent


@dataclass(slots=True)
class SyncReport:
    """Результат однієї синхронізації купонів з Admitad."""

    started_at: datetime
    finished_at: datetime | None = None
    pages: int = 0
    fetched: int = 0
    accepted: int = 0
    skipped_invalid: int = 0
    skipped_expired: int = 0
    inserted: int = 0
    updated: int = 0
    vip_flagged: int = 0
    hidden_missing: int = 0
    hidden_invalid: int = 0
    hidden_expired: int = 0
    deleted_expired: int = 0
    pagination_complete: bool = True

    @property
    def duration_seconds(self) -> float:
        if self.finished_at is None:
            return 0.0
        return (self.finished_at - self.started_at).total_seconds()

    def summary(self) -> str:
        return (
            f"fetched={self.fetched} accepted={self.accepted} "
            f"+{self.inserted}/~{self.updated} vip={self.vip_flagged} "
            f"hidden={self.hidden_missing + self.hidden_invalid + self.hidden_expired} "
            f"deleted={self.deleted_expired} skipped={self.skipped_invalid + self.skipped_expired} "
            f"pages={self.pages} {self.duration_seconds:.1f}s"
        )


# --------------------------------------------------------------------------- #
#  Клієнт Admitad
# --------------------------------------------------------------------------- #

class AdmitadClient:
    """Async-клієнт Admitad Marketing API з кешуванням OAuth2-токена.

    Приклади::

        async with AdmitadClient() as client:
            report = await client.fetch_and_sync_coupons()

        # всередині вже відкритої сесії БД
        async with session_scope() as session:
            report = await client.fetch_and_sync_coupons(session=session)
    """

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        session: aiohttp.ClientSession | None = None,
        timeout: float | None = None,
    ) -> None:
        """
        :param settings: налаштування; за замовчуванням ``get_settings()``.
        :param session: готовий ``aiohttp.ClientSession`` (спільний на застосунок).
            Якщо не передано — створюється власна й закривається у ``close()``.
        :param timeout: перевизначення таймаута запиту.
        """
        self._settings = settings or get_settings()
        self._settings.require_admitad_credentials()

        self._timeout = timeout or self._settings.ADMITAD_REQUEST_TIMEOUT
        self._external_session = session is not None
        self._session = session
        self._token: AccessToken | None = None
        self._token_lock = asyncio.Lock()
        self._closed = False
        self._pagination_complete = True
        self._unavailable_admitad_ids: set[str] = set()
        # URL, з якого фактично прийшли купони (основний або запасний)
        self.active_coupons_url = ""

    # ---------------------------------------------------------------- lifecycle
    @property
    def settings(self) -> Settings:
        return self._settings

    @property
    def is_token_cached(self) -> bool:
        """True, якщо токен уже отримано (зручно для тестів)."""
        return self._token is not None

    async def __aenter__(self) -> "AdmitadClient":
        return self

    async def __aexit__(self, *_exc_info: object) -> None:
        await self.close()

    async def close(self) -> None:
        """Закриває власну HTTP-сесію (чужу не чіпає)."""
        if self._closed:
            return
        self._closed = True
        if self._session is not None and not self._external_session:
            await self._session.close()
        self._session = None

    async def _ensure_session(self) -> aiohttp.ClientSession:
        if self._closed:
            raise AdmitadAPIError("Клієнт уже закрито")
        if self._session is None:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=self._timeout),
                headers={"Accept": "application/json"},
            )
        return self._session

    # ------------------------------------------------------------ автентифікація
    async def get_access_token(self, *, force_refresh: bool = False) -> str:
        """Повертає валідний access_token; кешує та оновлює автоматично."""
        margin = self._settings.ADMITAD_TOKEN_SAFETY_MARGIN
        cached = self._token
        if not force_refresh and cached is not None and not cached.is_expired(margin_seconds=margin):
            return cached.value

        async with self._token_lock:
            cached = self._token
            # повторна перевірка під локом: інша корутина могла вже оновити токен
            if not force_refresh and cached is not None and not cached.is_expired(margin_seconds=margin):
                return cached.value

            token = await self._fetch_access_token()
            self._token = token
            logger.info("Admitad: отримано новий access_token до %s", token.expires_at)
            return token.value

    async def _fetch_access_token(self) -> AccessToken:
        url = self._settings.admitad_token_url
        payload = await self._request_json(
            "POST",
            url,
            data=self._settings.admitad_token_params,
            error_cls=AdmitadAuthError,
            attempts=self._settings.ADMITAD_MAX_RETRIES + 1,
        )
        return AccessToken.from_payload(payload)

    # -------------------------------------------------------------------- HTTP
    async def _request_json(
        self,
        method: str,
        url: str,
        *,
        params: Mapping[str, Any] | None = None,
        data: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
        error_cls: type[AdmitadAPIError] = AdmitadAPIError,
        attempts: int | None = None,
    ) -> dict[str, Any]:
        """HTTP-запит з повторами на 429/5xx та мережевих збоях."""
        http = await self._ensure_session()
        total_attempts = max(
            int(attempts if attempts is not None else self._settings.ADMITAD_MAX_RETRIES + 1),
            1,
        )
        last_error = "невідома помилка"

        for attempt in range(1, total_attempts + 1):
            try:
                async with http.request(
                    method, url, params=params, data=data, headers=headers
                ) as response:
                    text = await response.text()
                    if response.status < 400:
                        return self._parse_json(text, url=url, status=response.status)

                    if response.status in _RETRY_STATUSES and attempt < total_attempts:
                        delay = self._retry_delay(attempt, response)
                        logger.warning(
                            "Admitad %s %s -> HTTP %s, повтор %d/%d через %.1fs",
                            method,
                            url,
                            response.status,
                            attempt,
                            total_attempts - 1,
                            delay,
                        )
                        await asyncio.sleep(delay)
                        continue

                    raise error_cls(
                        f"Admitad повернув HTTP {response.status} для {url}",
                        status=response.status,
                        url=url,
                        payload=self._safe_json(text),
                    )
            except AdmitadAPIError:
                raise
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                last_error = f"{type(exc).__name__}: {exc}"
                if attempt >= total_attempts:
                    raise AdmitadAPIError(
                        f"Мережева помилка під час запиту {url}: {last_error}", url=url
                    ) from exc
                delay = self._retry_delay(attempt)
                logger.warning(
                    "Admitad %s %s -> %s, повтор %d/%d через %.1fs",
                    method,
                    url,
                    last_error,
                    attempt,
                    total_attempts - 1,
                    delay,
                )
                await asyncio.sleep(delay)

        raise AdmitadAPIError(f"Не вдалося отримати відповідь від {url}: {last_error}", url=url)

    def _retry_delay(self, attempt: int, response: aiohttp.ClientResponse | None = None) -> float:
        """Пауза перед повтором: шануємо Retry-After, інакше експоненційна прогресія."""
        if response is not None:
            raw = response.headers.get("Retry-After")
            if raw:
                try:
                    return min(max(float(raw), 0.5), 60.0)
                except ValueError:
                    pass
        base = self._settings.ADMITAD_RETRY_BACKOFF
        return min(base * (2 ** (attempt - 1)), 60.0)

    @staticmethod
    def _safe_json(text: str) -> Any:
        """JSON з відповіді або сирі 500 символів, якщо це не JSON."""
        stripped = (text or "").strip()
        if not stripped:
            return None
        try:
            return json.loads(stripped)
        except ValueError:
            return stripped[:500]

    @classmethod
    def _parse_json(cls, text: str, *, url: str, status: int) -> dict[str, Any]:
        parsed = cls._safe_json(text)
        if not isinstance(parsed, dict):
            raise AdmitadAPIError(
                f"Admitad повернув не-JSON відповідь (HTTP {status}) для {url}",
                status=status,
                url=url,
                payload=parsed,
            )
        return parsed

    async def _authenticated_get(self, url: str, params: Mapping[str, Any]) -> dict[str, Any]:
        """GET з Bearer-токеном; на 401/403 один раз оновлює токен і повторює."""
        token = await self.get_access_token()
        try:
            return await self._request_json(
                "GET", url, params=params, headers={"Authorization": f"Bearer {token}"}
            )
        except AdmitadAPIError as exc:
            if exc.status not in (401, 403):
                raise
            logger.info(
                "Admitad: токен відхилено (HTTP %s), оновлюю та повторюю запит", exc.status
            )
            fresh_token = await self.get_access_token(force_refresh=True)
            return await self._request_json(
                "GET", url, params=params, headers={"Authorization": f"Bearer {fresh_token}"}
            )

    # --------------------------------------------------------- купони з API
    @staticmethod
    def _extract_items(payload: Mapping[str, Any]) -> list[dict[str, Any]]:
        """Список записів у відповіді: Admitad використовує ``data``/``items``."""
        for key in ("data", "items", "results", "coupons"):
            value = payload.get(key)
            if isinstance(value, list):
                return [item for item in value if isinstance(item, dict)]
        return []

    @staticmethod
    def _extract_total(payload: Mapping[str, Any]) -> int | None:
        """Загальна кількість записів для коректного завершення пагінації.

        Admitad кладе лічильник то на верхньому рівні (``count``), то у блок
        ``_meta`` (саме так робить ``GET /coupons/``).
        """
        containers: list[Mapping[str, Any]] = [payload]
        meta = payload.get("_meta")
        if isinstance(meta, Mapping):
            containers.append(meta)
        for container in containers:
            for key in ("count", "total", "total_count"):
                value = container.get(key)
                if isinstance(value, int):
                    return value
                if isinstance(value, str) and value.isdigit():
                    return int(value)
        return None

    async def _fetch_pages(
        self, url: str, base_params: dict[str, Any], limit: int
    ) -> tuple[list[dict[str, Any]], int]:
        """Читає всі сторінки одного ендпоінта: ``(сирі_записи, сторінки)``.

        Пагінація класична для Admitad — ``offset``/``limit``; зупиняємось, коли
        отримали ``count`` записів, коли сторінка порожня або коли вона
        коротша за ``limit``. Кількість сторінок обмежена ``ADMITAD_MAX_PAGES``.
        """
        collected: list[dict[str, Any]] = []
        pages = 0
        offset = 0
        total: int | None = None

        while pages < self._settings.ADMITAD_MAX_PAGES:
            payload = await self._authenticated_get(url, {**base_params, "offset": offset})
            page_items = self._extract_items(payload)
            pages += 1
            collected.extend(page_items)
            if total is None:
                total = self._extract_total(payload)

            if not page_items:
                break
            if total is not None and offset + len(page_items) >= total:
                break
            if len(page_items) < limit:
                break
            offset += len(page_items)
        else:
            self._pagination_complete = False
            logger.warning(
                "Admitad: обірвано пагінацію на ліміті ADMITAD_MAX_PAGES=%s",
                self._settings.ADMITAD_MAX_PAGES,
            )

        return collected, pages

    async def fetch_raw_coupons(
        self,
        *,
        extra_params: Mapping[str, Any] | None = None,
        page_size: int | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        """Читає всі сторінки ендпоінта купонів: ``(сирі_записи, кількість_сторінок)``.

        Якщо основний ендпоінт (напр. ``/coupons/website/{id}/``) повернув
        порожньо, запасний ``ADMITAD_FALLBACK_COUPONS_PATH`` пробується лише
        коли його явно налаштовано.
        """
        limit = int(page_size or self._settings.ADMITAD_PAGE_SIZE)
        base_params: dict[str, Any] = {"limit": limit, "offset": 0, "format": "json"}
        if self._settings.ADMITAD_LANG:
            base_params["lang"] = self._settings.ADMITAD_LANG
        if self._settings.ADMITAD_REGION:
            base_params["region"] = self._settings.ADMITAD_REGION
        if extra_params:
            base_params.update(extra_params)

        self._pagination_complete = True
        primary_url = self._settings.admitad_coupons_url
        collected, pages = await self._fetch_pages(primary_url, base_params, limit)
        self.active_coupons_url = primary_url

        if not collected:
            fallback_url = self._settings.admitad_fallback_coupons_url
            if fallback_url:
                logger.warning(
                    "Admitad: %s повернув 0 купонів — використовується запасний %s",
                    primary_url,
                    fallback_url,
                )
                collected, pages = await self._fetch_pages(fallback_url, base_params, limit)
                if collected:
                    self.active_coupons_url = fallback_url

        return collected, pages

    async def fetch_coupons(
        self,
        *,
        include_expired: bool = False,
        extra_params: Mapping[str, Any] | None = None,
        page_size: int | None = None,
        now: datetime | None = None,
    ) -> tuple[list[Coupon], int, int, int]:
        """Завантажує та нормалізує купони, не зберігаючи їх.

        Повертає ``(купони, сторінки, сирі_записи, відфільтровані)``. Об'єкти
        :class:`Coupon` ще не прив'язані до сесії — їх передають у ``upsert_coupons``.
        """
        moment = now or utcnow()
        raw_items, pages = await self.fetch_raw_coupons(
            extra_params=extra_params, page_size=page_size
        )
        min_percent = self._settings.VIP_MIN_DISCOUNT_PERCENT
        keywords = tuple(self._settings.VIP_KEYWORDS)

        coupons: list[Coupon] = []
        filtered_out = 0
        self._unavailable_admitad_ids = set()
        for raw in raw_items:
            if isinstance(raw, Mapping) and _is_admitad_coupon_unavailable(raw):
                admitad_id = _pick(raw, "id", "coupon_id", "code_id")
                if admitad_id not in (None, ""):
                    self._unavailable_admitad_ids.add(str(admitad_id).strip())
                filtered_out += 1
                continue

            flat = normalize_admitad_coupon(raw)
            coupon = coupon_from_admitad(flat) if flat is not None else None
            if coupon is None:
                filtered_out += 1
                continue
            if not include_expired and coupon.date_end is not None and coupon.date_end <= moment:
                self._unavailable_admitad_ids.add(coupon.admitad_id)
                filtered_out += 1
                continue
            # правило авто-VIP: знижка >= VIP_MIN_DISCOUNT_PERCENT або ключове слово
            wants_vip, _percent = apply_vip_rules(
                coupon, min_discount_percent=min_percent, keywords=keywords
            )
            if wants_vip:
                coupon.is_vip = True
            coupons.append(coupon)

        return coupons, pages, len(raw_items), filtered_out

    # ------------------------------------------------------ синхронізація з БД
    async def _persist(
        self,
        session: AsyncSession,
        coupons: list[Coupon],
        report: SyncReport,
        *,
        now: datetime | None = None,
    ) -> None:
        """Зберігає купони та наводить лад у таблиці ``coupons``."""
        moment = now or utcnow()

        stats = await upsert_coupons(session, coupons, now=moment)
        report.inserted = stats.inserted
        report.updated = stats.updated
        report.skipped_invalid += stats.skipped

        if self._unavailable_admitad_ids:
            report.hidden_invalid = await set_coupons_active_by_admitad_ids(
                session, self._unavailable_admitad_ids, False, now=moment
            )

        # купони, яких Admitad більше не віддає, приховуємо (історія залишається)
        fresh_ids = {coupon.admitad_id for coupon in coupons}
        if not getattr(self, "_pagination_complete", True):
            logger.warning(
                "Admitad: пагінацію не завершено — приховування відсутніх купонів пропущено"
            )
            report.pagination_complete = False
        else:
            stored_ids = await get_all_admitad_ids(session, only_active=True)
            missing = [admitad_id for admitad_id in stored_ids if admitad_id not in fresh_ids]
            if missing and fresh_ids:
                report.hidden_missing = await set_coupons_active_by_admitad_ids(
                    session, missing, False, now=moment
                )
                logger.info(
                    "Admitad: приховано %s купонів, яких більше немає у видачі API",
                    report.hidden_missing,
                )
            elif missing and not fresh_ids:
                empty_site_feed = (
                    report.fetched == 0
                    and self.active_coupons_url == self._settings.admitad_coupons_url
                    and not self._settings.admitad_fallback_coupons_url
                )
                if empty_site_feed:
                    site_ids = [admitad_id for admitad_id in missing if admitad_id.isdecimal()]
                    report.hidden_missing = await set_coupons_active_by_admitad_ids(
                        session, site_ids, False, now=moment
                    )
                    logger.info(
                        "Admitad: сайтова стрічка порожня, резервний ендпоінт вимкнений; "
                        "приховано %s старих купонів",
                        report.hidden_missing,
                    )
                else:
                    logger.warning(
                        "Admitad: API повернув 0 купонів — приховування пропущено, "
                        "щоб не сховати всю базу через помилку API"
                    )

        report.hidden_expired = await deactivate_expired_coupons(session, now=moment)

        grace_days = self._settings.COUPON_DELETE_GRACE_DAYS
        if grace_days > 0:
            report.deleted_expired = await delete_expired_coupons(
                session, grace_days=grace_days, now=moment
            )

    async def fetch_and_sync_coupons(
        self,
        *,
        session: AsyncSession | None = None,
        now: datetime | None = None,
    ) -> SyncReport:
        """Повний цикл: завантажити купони з Admitad і оновити базу даних.

        :param session: власна ``AsyncSession`` (напр. із middleware). Якщо не
            передано — використовується :func:`database.session.session_scope`.
        :returns: :class:`SyncReport` з лічильниками змін для лога/адмін-команди.
        """
        moment = now or utcnow()
        report = SyncReport(started_at=moment)

        coupons, pages, fetched, filtered_out = await self.fetch_coupons(now=moment)
        report.pages = pages
        report.fetched = fetched
        report.accepted = len(coupons)
        report.skipped_invalid = filtered_out
        report.vip_flagged = sum(1 for coupon in coupons if coupon.is_vip)

        if session is not None:
            await self._persist(session, coupons, report, now=moment)
        else:
            async with session_scope() as own_session:
                await self._persist(own_session, coupons, report, now=moment)

        report.finished_at = utcnow()
        logger.info("Admitad sync: %s", report.summary())
        return report


async def run_coupon_sync(
    settings: Settings | None = None,
    *,
    session: AsyncSession | None = None,
    http_session: aiohttp.ClientSession | None = None,
) -> SyncReport | None:
    """Точка входу для планувальника: створює клієнт і запускає синхронізацію.

    Повертає ``None``, якщо креденшелів Admitad не вистачає — тоді бот продовжує
    працювати з тим, що вже є в базі.
    """
    config = settings or get_settings()
    if not config.admitad_is_configured:
        logger.warning(
            "Налаштування Admitad не заповнені (ADMITAD_* у .env) — синхронізацію пропущено"
        )
        return None

    client = AdmitadClient(config, session=http_session)
    try:
        return await client.fetch_and_sync_coupons(session=session)
    finally:
        if http_session is None:
            await client.close()


