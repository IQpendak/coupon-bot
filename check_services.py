"""Самоперевірка сервісного шару (крок 2): Admitad-клієнт і планувальник.

Запуск::

    python check_services.py

Скрипт піднімає локальний фейковий сервер Admitad (``aiohttp.web``) на
127.0.0.1, використовує окрему базу ``_selftest_services.db`` і фейковий
``Bot``, тому не потребує інтернету, реального токена бота чи акаунта Admitad.
Перевіряються: OAuth2 + кешування/оновлення токена, пагінація offset/limit,
фільтрація прострочених і відхилених модерацією, правило авто-VIP, приховування
тих купонів, що зникли з API, видалення «мертвих», розсилка про закінчення VIP
та налаштування ``AsyncIOScheduler``.
"""

from __future__ import annotations

import asyncio
import os
import sys
from datetime import timedelta
from typing import Any

os.environ.setdefault("BOT_ENV_FILE", os.devnull)
os.environ.setdefault("BOT_TOKEN", "123456789:SELFTEST-0000000000000000000000000")
os.environ.setdefault("ADMIN_IDS", "11111")
os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///./_selftest_services.db")

# Windows-консоль працює у кодовій сторінці CP866/CP1251 — переводимо stdout у UTF-8
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

# Звіт дублюємо у файл: зовнішні обгортки іноді не передають stdout скрипта
_REPORT_PATH = "_svc_report.txt"
_REPORT = open(_REPORT_PATH, "w", encoding="utf-8")


class _Tee:
    """Пише в оригінальний потік і в файл звіту."""

    def __init__(self, stream: Any) -> None:
        self._stream = stream

    def write(self, data: str) -> int:
        try:
            _REPORT.write(data)
            _REPORT.flush()
        except ValueError:  # звіт уже закрито під час завершення процесу
            pass
        try:
            self._stream.write(data)
        except Exception:  # noqa: BLE001 — консоль може бути закрита
            pass
        return len(data)

    def flush(self) -> None:
        try:
            _REPORT.flush()
        except ValueError:
            pass
        try:
            self._stream.flush()
        except Exception:  # noqa: BLE001
            pass


sys.stdout = _Tee(sys.stdout)


from aiohttp import web  # noqa: E402
from aiogram.exceptions import TelegramForbiddenError  # noqa: E402
from aiogram.methods import SendMessage  # noqa: E402

from config import Settings, get_settings  # noqa: E402
from database import dispose_engine, init_db, session_scope  # noqa: E402
from database.models import Coupon, utcnow  # noqa: E402
from database.requests import (  # noqa: E402
    count_coupons,
    count_vip_users,
    get_coupon_by_admitad_id,
    get_user_by_tg_id,
    register_user,
    search_coupons,
    set_coupon_active,
    set_vip,
)
from services.admitad_api import (  # noqa: E402
    AccessToken,
    AdmitadAPIError,
    AdmitadClient,
    apply_vip_rules,
    extract_discount_percent,
    normalize_admitad_coupon,
    run_coupon_sync,
)
from services.scheduler import (  # noqa: E402
    VIP_EXPIRED_MESSAGE,
    check_vip_expirations,
    create_scheduler,
    shutdown_scheduler,
)

FAILURES: list[str] = []


def check(condition: bool, label: str) -> None:
    """Фіксує результат перевірки та виводить його в консоль."""
    if condition:
        print(f"  [OK]   {label}")
    else:
        FAILURES.append(label)
        print(f"  [FAIL] {label}")


def build_settings(
    base_url: str,
    *,
    website_id: str = "42",
    coupons_path: str = "/coupons/website/{website_id}/",
    fallback_path: str = "",
) -> Settings:
    """Налаштування, що вказують на локальний фейковий API."""
    return Settings(
        ADMITAD_CLIENT_ID="cid",
        ADMITAD_CLIENT_SECRET="csecret",
        ADMITAD_WEBSITE_ID=website_id,
        ADMITAD_COUPONS_PATH=coupons_path,
        ADMITAD_FALLBACK_COUPONS_PATH=fallback_path,
        ADMITAD_API_BASE_URL=base_url,
        ADMITAD_PAGE_SIZE=2,
        ADMITAD_MAX_RETRIES=0,
        ADMITAD_TOKEN_SAFETY_MARGIN=0,
        COUPON_DELETE_GRACE_DAYS=30,
    )


# --------------------------------------------------------------------------- #
#  Фейковий Admitad Marketing API
# --------------------------------------------------------------------------- #

API_COUPONS: list[dict[str, Any]] = [
    {
        # звичайний купон: brand/category — вкладені словники, як у реального API
        "id": 5001,
        "name": "Знижка 10% на всю електроніку",
        "coupon": "TEN",
        "url": "https://example.com/ten",
        "discount": "10",
        "brand": {"id": 1, "name": "Rozetka"},
        "category": {"id": 2, "name": "Electronics"},
        "date_end": "2099-12-31 23:59:59",
        "status": "active",
    },
    {
        # знижка 40% => спрацьовує правило авто-VIP
        "id": 5002,
        "name": "Сейл 40% на нову колекцію",
        "code": "FORTY",
        "url": "https://example.com/forty",
        "brand_name": "Modnytsia",
        "category_name": "Одяг",
        "date_end": "2099-01-01",
    },
    {
        # ключове слово "ексклюзив" => VIP, поле discount відсутнє
        "id": 5003,
        "name": "Ексклюзивний купон для своїх",
        "code": "EXCL",
        "url": "https://example.com/excl",
        "brand_name": "AliExpress",
        "date_end": "2099-02-01 12:00:00",
    },
    {
        # прострочений => має бути відфільтрований
        "id": 5004,
        "name": "Акція минулого року",
        "code": "OLD",
        "url": "https://example.com/old",
        "brand_name": "OldShop",
        "date_end": "2020-01-01 00:00:00",
    },
    {
        # відхилений модерацією => не зберігається
        "id": 5005,
        "name": "Купон на модерації",
        "code": "REJ",
        "url": "https://example.com/rej",
        "brand_name": "Nope",
        "status": "rejected",
        "date_end": "2099-01-01",
    },
    {
        # VIP-прапорець прийшов прямо з API
        "id": 5006,
        "name": "Купон від рекламодавця",
        "code": "VIPFLAG",
        "url": "https://example.com/vipflag",
        "brand_name": "Brandit",
        "is_vip": True,
        "date_end": "2099-03-01",
    },
]


# Реальна форма відповіді GET /coupons/ (без ID майданчика): бренд у
# ``campaign.name``, посилання у ``campaign.site_url``, категорії списком,
# VIP-прапорець — ``exclusive``, дата в ISO, лічильник у ``_meta``.
REAL_SHAPE_COUPONS: list[dict[str, Any]] = [
    {
        "id": 90001,
        "name": "Знижка 20% на все",
        "description": "Діє на весь асортимент",
        "coupon": "REAL20",
        "discount": "20%",
        "exclusive": False,
        "campaign": {"id": 777, "name": "iHerb", "site_url": "https://www.iherb.com"},
        "categories": [{"id": 4, "name": "Health"}],
        "date_end": "2099-12-14T23:59:00",
    },
    {
        "id": 90002,
        "name": "Ексклюзивний промокод 35%",
        "coupon": "REALEXCL",
        "discount": "35%",
        "exclusive": True,
        "campaign": {"id": 778, "name": "Foxtrot", "site_url": "https://www.foxtrot.com.ua"},
        "categories": [{"id": 9, "name": "Electronics"}, {"id": 12, "name": "Home"}],
        "date_end": "2099-11-01T23:59:00",
    },
    {
        "id": 90003,
        "name": "Купон без кода — за посиланням",
        "discount": "15%",
        "campaign": {"id": 779, "name": "Modnytsia", "site_url": "https://modnytsia.com"},
        "categories": [{"id": 3, "name": "Одяг"}],
        "date_end": "2099-10-10T12:00:00",
    },
    {
        "id": 90004,
        "name": "Минулорічна акція",
        "coupon": "REALOLD",
        "discount": "50%",
        "campaign": {"id": 780, "name": "OldShop", "site_url": "https://old.example"},
        "date_end": "2019-01-01T00:00:00",
    },
    {
        "id": 90005,
        "name": "Без дати закінчення",
        "coupon": "REALNODATE",
        "discount": "25%",
        "campaign": {"id": 781, "name": "EverGreen", "site_url": "https://evergreen.example"},
        "categories": [],
    },
]


class FakeAdmitadAPI:
    """Локальний двійник ендпоінтів ``/token/``, ``/coupons/website/{id}/``
    та загального ``/coupons/`` (формат ``_meta`` + ``results``)."""

    def __init__(self, coupons: list[dict[str, Any]], *, reject_first_token: bool = True) -> None:
        self.coupons = coupons
        self.general_coupons: list[dict[str, Any]] = []
        self.reject_first_token = reject_first_token
        self.token_calls = 0
        self.token_params: dict[str, Any] = {}
        self.coupon_calls = 0
        self.last_query: dict[str, str] = {}
        self.issued_tokens: list[str] = []
        self._runner: web.AppRunner | None = None
        self.base_url = ""
        app = web.Application()
        app.router.add_post("/token/", self._handle_token)
        app.router.add_get("/coupons/website/{website_id}/", self._handle_coupons)
        app.router.add_get("/coupons/", self._handle_general_coupons)
        self._app = app

    async def start(self) -> None:
        self._runner = web.AppRunner(self._app, access_log=None)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        host, port = self._runner.addresses[0][:2]
        self.base_url = f"http://{host}:{port}"

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None

    async def _handle_token(self, request: web.Request) -> web.Response:
        form = await request.post()
        self.token_calls += 1
        self.token_params = {key: form.get(key) for key in form}
        if form.get("grant_type") != "client_credentials" or form.get("client_id") != "cid":
            return web.json_response({"error": "invalid_client"}, status=401)
        token = f"t{self.token_calls}"
        self.issued_tokens.append(token)
        return web.json_response(
            {
                "access_token": token,
                "token_type": "Bearer",
                "expires_in": 3600,
                "scope": form.get("scope", ""),
            }
        )

    async def _handle_coupons(self, request: web.Request) -> web.Response:
        self.coupon_calls += 1
        auth = request.headers.get("Authorization", "")
        token = auth.removeprefix("Bearer ").strip()
        # перший виданий токен навмисно відхиляємо — перевірка авто-оновлення на 401
        if not token or (self.reject_first_token and token == "t1"):
            return web.json_response({"error": "invalid_token"}, status=401)

        self.last_query = dict(request.query)
        offset = int(request.query.get("offset", "0"))
        limit = int(request.query.get("limit", "100"))

        if request.match_info["website_id"] == "0":
            # імитація «майданчик є, але купонів для нього ще не схвалили»
            return web.json_response(
                {"_meta": {"count": 0, "limit": limit, "offset": offset}, "results": []}
            )
        if request.match_info["website_id"] != "42":
            return web.json_response({"error": "unknown website"}, status=404)

        return web.json_response(
            {"count": len(self.coupons), "data": self.coupons[offset : offset + limit]}
        )

    async def _handle_general_coupons(self, request: web.Request) -> web.Response:
        """Ендпоінт ``GET /coupons/``: відповідь у реальному форматі Admitad."""
        self.coupon_calls += 1
        auth = request.headers.get("Authorization", "")
        token = auth.removeprefix("Bearer ").strip()
        if not token or (self.reject_first_token and token == "t1"):
            return web.json_response({"error": "invalid_token"}, status=401)

        self.last_query = dict(request.query)
        offset = int(request.query.get("offset", "0"))
        limit = int(request.query.get("limit", "100"))
        return web.json_response(
            {
                "_meta": {"count": len(self.general_coupons)},
                "results": self.general_coupons[offset : offset + limit],
            }
        )


class FakeBot:
    """Заглушка ``aiogram.Bot``: збирає надіслані повідомлення."""

    def __init__(self, blocked_chats: set[int] | None = None) -> None:
        self.sent: list[tuple[int, str]] = []
        self.blocked_chats = set(blocked_chats or ())

    async def send_message(self, chat_id: int, text: str, **_: Any) -> None:
        if int(chat_id) in self.blocked_chats:
            method = SendMessage(chat_id=int(chat_id), text=text)
            raise TelegramForbiddenError(method, "bot was blocked by the user")
        self.sent.append((int(chat_id), text))


# --------------------------------------------------------------------------- #
#  1. Чисті перевірки парсингу та правил (без мережі)
# --------------------------------------------------------------------------- #

def check_parsing_rules() -> None:
    print("\n[1] Нормалізація даних Admitad і правило авто-VIP")
    check(extract_discount_percent("10", "Знижка 40% на все") == 40, "відсоток із текстових полів")
    check(extract_discount_percent(None, "Промокод без відсотків") is None, "немає відсотка -> None")

    flat = normalize_admitad_coupon(API_COUPONS[0])
    check(flat is not None and flat["brand_name"] == "Rozetka", "вкладений brand -> brand_name")
    check(flat is not None and flat["promocode"] == "TEN", "поле coupon -> promocode")
    check(normalize_admitad_coupon(API_COUPONS[4]) is None, "status=rejected відфільтровано")
    check(
        normalize_admitad_coupon({**API_COUPONS[0], "status": "disabled"}) is None,
        "status=disabled відфільтровано",
    )
    check(
        normalize_admitad_coupon({**API_COUPONS[0], "is_active": False}) is None,
        "is_active=false відфільтровано",
    )

    big = apply_vip_rules(
        {"title": "Сейл 40%", "discount": None, "description": None, "brand_name": "X"},
        min_discount_percent=30,
        keywords=("exclusive",),
    )
    check(big[0] and big[1] == 40, "знижка 40% => VIP")
    word = apply_vip_rules(
        {"title": "Ексклюзивний купон", "discount": "10", "description": None, "brand_name": "X"},
        min_discount_percent=30,
        keywords=("ексклюзив",),
    )
    check(word[0], "ключове слово 'ексклюзив' => VIP")
    small = apply_vip_rules(
        {"title": "Знижка 10%", "discount": "10", "description": None, "brand_name": "X"},
        min_discount_percent=30,
        keywords=("ексклюзив",),
    )
    check(not small[0], "знижка 10% => не VIP")

    alive = AccessToken(value="SECRET-TOKEN-123", expires_at=utcnow() + timedelta(minutes=5))
    check(not alive.is_expired(margin_seconds=60), "токен ще дійсний")
    check(alive.is_expired(margin_seconds=3600), "токен оновлюється заздалегідь (margin)")
    dead = AccessToken(value="SECRET-TOKEN-123", expires_at=utcnow() - timedelta(seconds=1))
    check(dead.is_expired(), "прострочений токен позначається")
    check("SECRET-TOKEN-123" not in repr(alive), "токен не потрапляє в repr")


# --------------------------------------------------------------------------- #
#  2. Клієнт Admitad: авторизація, пагінація, синхронізація з БД
# --------------------------------------------------------------------------- #

async def check_admitad_sync(api: FakeAdmitadAPI) -> None:
    print("\n[2] AdmitadClient: OAuth2, пагінація, upsert у БД")
    settings = build_settings(api.base_url)
    await init_db()

    client = AdmitadClient(settings)
    try:
        first = await client.fetch_and_sync_coupons()
        print(f"    report 1: {first.summary()}")
        check(first.pages == 3, f"пагінація offset/limit: pages={first.pages}")
        check(first.fetched == 6 and first.accepted == 4, f"fetched={first.fetched}, accepted={first.accepted}")
        check(first.skipped_invalid == 2, "відфільтровано 2 записи (прострочений + відхилений)")
        check(first.inserted == 4 and first.updated == 0, f"перший прохід: +{first.inserted}")
        check(first.vip_flagged == 3, f"авто-VIP позначено {first.vip_flagged} купони")
        check(api.token_calls == 2, f"токен: 1 видача + 1 через HTTP 401 = {api.token_calls}")
        check(
            api.token_params.get("scope")
            == "coupons coupons_for_website advcampaigns_for_website",
            "scope у запиті за токеном (включно з coupons_for_website)",
        )
        check(
            api.last_query.get("limit") == "2" and api.last_query.get("offset") == "4",
            f"параметри пагінації: {api.last_query}",
        )

        async with session_scope() as session:
            check(await count_coupons(session) == 4, "у БД 4 активні купони")
            check(await get_coupon_by_admitad_id(session, "5004") is None, "прострочений не збережено")
            check(await get_coupon_by_admitad_id(session, "5005") is None, "відхилений модерацією не збережено")
            forty = await get_coupon_by_admitad_id(session, "5002")
            check(forty is not None and forty.is_vip is True, "знижка 40% => is_vip=True")
            nested = await get_coupon_by_admitad_id(session, "5001")
            check(
                nested is not None
                and nested.brand_name == "Rozetka"
                and nested.category == "Electronics",
                "вкладені brand/category збережено у колонки",
            )
            check(len(await search_coupons(session, vip_only=True)) == 3, "3 VIP-ексклюзиви")
            check(len(await search_coupons(session, allow_vip=False)) == 1, "звичайний юзер бачить 1 купон")

            session.add(
                Coupon(
                    admitad_id="MANUAL",
                    brand_name="DeadShop",
                    title="Давня акція",
                    promocode="DEAD",
                    goto_link="https://example.com/dead",
                    date_end=utcnow() - timedelta(days=40),
                    is_active=True,
                )
            )
            await session.commit()
            returning = await get_coupon_by_admitad_id(session, "5001")
            check(returning is not None, "купон 5001 знайдено перед повторною синхронізацією")
            if returning is not None:
                await set_coupon_active(session, int(returning.id), False)

        # API прибрав купон 5006 та змінив умову по 5001
        api.coupons = [item for item in API_COUPONS if item["id"] != 5006]
        api.coupons[0]["name"] = "Знижка 15% на все"
        api.coupons[0]["discount"] = "15"

        second = await client.fetch_and_sync_coupons()
        print(f"    report 2: {second.summary()}")
        check(second.inserted == 0 and second.updated == 3, f"другий прохід: оновлено {second.updated}")
        check(api.token_calls == 2, "токен закешовано: нових запитів за токеном немає")
        check(second.hidden_missing == 2, f"приховано купонів, яких немає в API: {second.hidden_missing}")
        check(second.deleted_expired == 1, "давній купон видалено (COUPON_DELETE_GRACE_DAYS=30)")

        async with session_scope() as session:
            gone = await get_coupon_by_admitad_id(session, "5006")
            check(gone is not None and gone.is_active is False, "купон, що зник з API, приховано")
            changed = await get_coupon_by_admitad_id(session, "5001")
            check(changed is not None and changed.discount == "15", "поле discount оновлено")
            check(
                changed is not None and changed.is_active is True,
                "купон, що повернувся у видачу API, знову активний",
            )
            check(await get_coupon_by_admitad_id(session, "MANUAL") is None, "давній купон видалено")
            check(await count_coupons(session) == 3, "активних купонів після другого проходу: 3")

        # Навіть якщо єдиний запис API явно вимкнений, відповідний купон треба сховати.
        api.coupons = [{**API_COUPONS[0], "status": "disabled"}]
        third = await client.fetch_and_sync_coupons()
        check(third.accepted == 0 and third.hidden_invalid == 1, "явно вимкнений купон приховано")
        async with session_scope() as session:
            disabled = await get_coupon_by_admitad_id(session, "5001")
            check(disabled is not None and disabled.is_active is False, "disabled купон більше не активний")
            if disabled is not None:
                await set_coupon_active(session, int(disabled.id), True)
        api.coupons = [item for item in API_COUPONS if item["id"] != 5006]

        bad_client = AdmitadClient(build_settings(api.base_url, website_id="999"))
        try:
            await bad_client.fetch_and_sync_coupons()
            check(False, "помилка API має підніматися вгору")
        except AdmitadAPIError as exc:
            check(exc.status == 404, f"HTTP 404 => AdmitadAPIError(status={exc.status})")
        finally:
            await bad_client.close()
    finally:
        await client.close()

    report = await run_coupon_sync(settings)
    check(report is not None and report.accepted == 3, "run_coupon_sync() — готова точка входу")


# --------------------------------------------------------------------------- #
#  2b. Загальний ендпоінт GET /coupons/ (реальний формат Admitad)
# --------------------------------------------------------------------------- #

async def check_general_endpoint(api: FakeAdmitadAPI) -> None:
    """Перевірка шляху ``ADMITAD_COUPONS_PATH=/coupons/`` без ID майданчика."""
    print("\n[2b] Реальний формат GET /coupons/ (_meta + results, campaign.categories)")

    general = build_settings(api.base_url, website_id="", coupons_path="/coupons/")
    website = build_settings(api.base_url)
    check(general.admitad_needs_website_id is False, "для /coupons/ ID майданчика не потрібен")
    check(website.admitad_needs_website_id is True, "для /coupons/website/{}/ ID майданчика потрібен")
    check(general.admitad_is_configured is True, "порожній ADMITAD_WEBSITE_ID допустимий для /coupons/")
    check(
        general.admitad_coupons_url.endswith("/coupons/"),
        f"URL ендпоінта: {general.admitad_coupons_url}",
    )

    flat = normalize_admitad_coupon(REAL_SHAPE_COUPONS[1])
    check(flat is not None and flat["brand_name"] == "Foxtrot", "campaign.name -> brand_name")
    check(
        flat is not None and flat["goto_link"] == "https://www.foxtrot.com.ua",
        "campaign.site_url -> goto_link",
    )
    check(flat is not None and flat["category"] == "Electronics", "categories[] -> category")
    check(flat is not None and flat["is_vip"] is True, "exclusive -> is_vip")

    api.general_coupons = list(REAL_SHAPE_COUPONS)
    client = AdmitadClient(general)
    try:
        report = await client.fetch_and_sync_coupons()
    finally:
        await client.close()
    print(f"    report: {report.summary()}")

    check(report.pages == 3, f"пагінація за '_meta.count': pages={report.pages}")
    check(report.fetched == 5, f"прочитано 5 записів: fetched={report.fetched}")
    check(report.accepted == 4, "4 прийнято (прострочений відфільтровано)")
    check(report.inserted == 4 and report.updated == 0, f"вставлено 4: +{report.inserted}")
    check(report.vip_flagged == 1, f"exclusive => 1 VIP-купон: {report.vip_flagged}")
    check(report.hidden_missing >= 3, f"купони попереднього проходу приховано: {report.hidden_missing}")

    async with session_scope() as session:
        check(await get_coupon_by_admitad_id(session, "90004") is None, "прострочений не збережено")
        real = await get_coupon_by_admitad_id(session, "90002")
        check(
            real is not None
            and real.brand_name == "Foxtrot"
            and real.category == "Electronics"
            and real.goto_link == "https://www.foxtrot.com.ua"
            and real.is_vip is True,
            "полями campaign/categories/exclusive мапнуться у колонки",
        )
        check(
            real is not None and real.date_end is not None and real.date_end.year == 2099,
            f"ISO-дата '2099-11-01T23:59:00' розпізнана: {getattr(real, 'date_end', None)}",
        )
        nodate = await get_coupon_by_admitad_id(session, "90005")
        check(nodate is not None and nodate.date_end is None, "купон без date_end збережено")
        nocoded = await get_coupon_by_admitad_id(session, "90003")
        check(nocoded is not None and nocoded.promocode is None, "купон без кода збережено")
        check(await count_coupons(session) == 4, f"активних купонів після sync: 4")


# --------------------------------------------------------------------------- #
#  2c. Auto-fallback: порожній website-ендпоінт => загальна стрічка
# --------------------------------------------------------------------------- #

async def check_endpoint_fallback(api: FakeAdmitadAPI) -> None:
    """Перевіряє fallback лише коли його явно налаштовано."""
    print("\n[2c] Auto-fallback на ADMITAD_FALLBACK_COUPONS_PATH")

    default_site = build_settings(api.base_url, website_id="0")
    check(default_site.admitad_fallback_coupons_url == "", "fallback вимкнений за замовчуванням")
    empty_site = build_settings(api.base_url, website_id="0", fallback_path="/coupons/")
    check(empty_site.admitad_fallback_coupons_url.endswith("/coupons/"), "fallback URL побудовано")
    no_fallback = Settings(
        ADMITAD_CLIENT_ID="cid",
        ADMITAD_CLIENT_SECRET="csecret",
        ADMITAD_WEBSITE_ID="0",
        ADMITAD_API_BASE_URL=api.base_url,
        ADMITAD_FALLBACK_COUPONS_PATH="",
    )
    check(no_fallback.admitad_fallback_coupons_url == "", "порожній рядок вимикає fallback")

    api.general_coupons = list(REAL_SHAPE_COUPONS)
    client = AdmitadClient(empty_site)
    try:
        report = await client.fetch_and_sync_coupons()
        used_url = client.active_coupons_url
    finally:
        await client.close()
    print(f"    report: {report.summary()}")
    print(f"    source: {used_url}")

    check(used_url.endswith("/coupons/"), "дані взято з запасного ендпоінта")
    check(report.fetched == 5 and report.accepted == 4, f"fallback віддав {report.fetched} записів")
    check(report.inserted == 0 and report.updated == 4, f"купони [2b] оновлено, а не продубльовано: ~{report.updated}")
    check(report.hidden_missing == 0, "немає хибного приховування")

    async with session_scope() as session:
        check(await count_coupons(session) == 4, f"у БД досі 4 активні купони: {await count_coupons(session)}")
        session.add(
            Coupon(
                admitad_id="MANUAL_KEEP",
                brand_name="ManualShop",
                title="Ручна пропозиція",
                goto_link="https://example.com/manual",
                is_active=True,
            )
        )
        await session.commit()

    client = AdmitadClient(no_fallback)
    try:
        empty_report = await client.fetch_and_sync_coupons()
    finally:
        await client.close()
    check(
        empty_report.hidden_missing == 4,
        f"порожня сайтова стрічка приховала старі купони: {empty_report.hidden_missing}",
    )
    async with session_scope() as session:
        check(await count_coupons(session) == 1, "ручний запис лишився активним")
        check(
            (await get_coupon_by_admitad_id(session, "90001")) is not None,
            "прихований купон залишився в історії",
        )


# --------------------------------------------------------------------------- #
#  3. Закінчення VIP-підписок: розсилка + вимкнення статусу
# --------------------------------------------------------------------------- #

async def check_vip_expiry_flow() -> None:
    print("\n[3] Закінчення VIP-підписок (fake Bot)")
    moment = utcnow()
    async with session_scope() as session:
        expired_once = await register_user(session, 801, "expired_one", "One")
        await set_vip(session, expired_once, moment - timedelta(hours=2), is_vip=True)
        blocked_user = await register_user(session, 802, "blocked_user", "Two")
        await set_vip(session, blocked_user, moment - timedelta(hours=1), is_vip=True)
        forever_user = await register_user(session, 803, "forever_user", "Three")
        await set_vip(session, forever_user, None, is_vip=True)
        fresh_user = await register_user(session, 804, "fresh_user", "Four")
        await set_vip(session, fresh_user, moment + timedelta(days=20), is_vip=True)
        print(
            f"    тестові юзери: 801/802 прострочені, 803 безстроковий, "
            f"804 активний ще {20} дн."
        )

    bot = FakeBot(blocked_chats={802})
    result = await check_vip_expirations(bot, now=moment)
    print(f"    result: {result}")
    check(result["found"] == 2, f"знайдено прострочених: {result['found']}")
    check(
        result["notified"] == 1 and result["failed"] == 1,
        f"повідомлено={result['notified']}, не вдалося={result['failed']} (юзер заблокував бота)",
    )
    check(result["deactivated"] == 2, f"статус VIP знято у {result['deactivated']} юзерів")
    check([chat for chat, _ in bot.sent] == [801], "повідомлення отримав саме юзер 801")
    check(bool(bot.sent) and VIP_EXPIRED_MESSAGE in bot.sent[0][1], "текст — повідомлення про закінчення")

    async with session_scope() as session:
        cleared = await get_user_by_tg_id(session, 801)
        check(cleared is not None and cleared.is_vip is False, "у юзера 801 прапорець is_vip знято")
        check(await count_vip_users(session, now=moment) == 2, "VIP залишився у безстрокового та свіжого")
    again = await check_vip_expirations(bot, now=moment)
    check(again["found"] == 0 and len(bot.sent) == 1, "повторний запуск нікому не пище повторно")


# --------------------------------------------------------------------------- #
#  4. Налаштування планувальника
# --------------------------------------------------------------------------- #

async def check_scheduler_wiring() -> None:
    print("\n[4] AsyncIOScheduler: задачі та інтервали")
    settings = get_settings()
    bot = FakeBot()

    scheduler = create_scheduler(bot, settings, run_sync_immediately=False)
    jobs = {job.id: job for job in scheduler.get_jobs()}
    check(
        set(jobs) == {"admitad_coupon_sync", "vip_expiry_check"},
        f"задачі створені: {sorted(jobs)}",
    )
    sync_interval = getattr(jobs["admitad_coupon_sync"].trigger, "interval", None)
    vip_interval = getattr(jobs["vip_expiry_check"].trigger, "interval", None)
    check(
        sync_interval == timedelta(minutes=settings.COUPON_SYNC_INTERVAL_MINUTES),
        f"інтервал синхронізації купонів = {sync_interval}",
    )
    check(
        vip_interval == timedelta(minutes=settings.VIP_EXPIRY_CHECK_INTERVAL_MINUTES),
        f"інтервал перевірки VIP = {vip_interval}",
    )
    check(jobs["vip_expiry_check"].kwargs.get("bot") is bot, "бот переданий у задачу VIP")

    scheduler.start()
    scheduled = [job for job in scheduler.get_jobs() if job.next_run_time is not None]
    check(scheduler.running and len(scheduled) == 2, "обидві задачі заплановані після start()")
    for job in scheduler.get_jobs():
        print(f"    {job.id:<22} next_run_time={job.next_run_time}")
    await shutdown_scheduler(scheduler)
    check(not scheduler.running, "shutdown_scheduler коректно зупинив планувальник")

    eager = create_scheduler(bot, settings, run_sync_immediately=True)
    check(len(eager.get_jobs()) == 2, "варіант із негайним першим запуском працює")
    await shutdown_scheduler(eager)


# --------------------------------------------------------------------------- #
#  Головний запуск
# --------------------------------------------------------------------------- #

def _reset_services_database() -> None:
    """Видаляє тестову БД, щоб перевірка завжди починалася з чистої."""
    path = get_settings().DATABASE_URL.split(":///")[-1]
    for suffix in ("", "-shm", "-wal"):
        try:
            os.remove(path + suffix)
        except FileNotFoundError:
            pass


async def main() -> int:
    print("=" * 74)
    print("Самоперевірка сервісного шару: Admitad API + фоновий планувальник")
    print("=" * 74)
    settings = get_settings()
    print(f"DATABASE_URL: {settings.DATABASE_URL}")
    print(
        f"Інтервали: купони {settings.COUPON_SYNC_INTERVAL_MINUTES} хв, "
        f"VIP {settings.VIP_EXPIRY_CHECK_INTERVAL_MINUTES} хв, "
        f"auto-VIP >= {settings.VIP_MIN_DISCOUNT_PERCENT}% {settings.VIP_KEYWORDS}"
    )

    check_parsing_rules()

    api = FakeAdmitadAPI(list(API_COUPONS))
    await api.start()
    try:
        print(f"\nФейковий Admitad API запущено: {api.base_url}")
        await check_admitad_sync(api)
        await check_general_endpoint(api)
        await check_endpoint_fallback(api)
    finally:
        await api.stop()

    await check_vip_expiry_flow()
    await check_scheduler_wiring()

    await dispose_engine()
    print("\n" + "=" * 74)
    if FAILURES:
        print(f"ПРОВАЛЕНО ПЕРЕВІРОК: {len(FAILURES)}")
        for label in FAILURES:
            print(f"  - {label}")
        return 1
    print("САМОПЕРЕВІРКА СЕРВІСІВ ПРОЙШЛА УСПІШНО")
    return 0


if __name__ == "__main__":
    _reset_services_database()
    try:
        _exit_code = asyncio.run(main())
    except BaseException:  # noqa: BLE001
        import traceback

        print("\n" + traceback.format_exc())
        _exit_code = 2
    finally:
        with open("_svc_done.txt", "w", encoding="utf-8") as marker:
            marker.write(f"exit={_exit_code}\n")
        _REPORT.close()
    raise SystemExit(_exit_code)
