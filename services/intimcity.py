from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import sys
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urljoin, urlparse

from playwright.async_api import (
    Browser,
    BrowserContext,
    Dialog,
    Error as PlaywrightError,
    Page,
    Playwright,
    Response,
    Route,
    TimeoutError as PlaywrightTimeoutError,
    async_playwright,
)

# Support running both as `python -m services.intimcity` and `python services/intimcity.py`
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from config import Settings, load_settings
from services.parser import (
    CheckReport,
    StatsDiscrepancyError,
    parse_check_result,
)

logger = logging.getLogger(__name__)


class CheckType(StrEnum):
    PHONE = "phone"
    TELEGRAM = "telegram"

    @property
    def label(self) -> str:
        return {
            CheckType.PHONE: "Телефон",
            CheckType.TELEGRAM: "Telegram ID",
        }[self]

    @property
    def site_data_type(self) -> str:
        return {
            CheckType.PHONE: "phone",
            CheckType.TELEGRAM: "telegram_userid",
        }[self]


class RecordStatus(StrEnum):
    NEBIL = "nebil"
    PROHOD = "prohod"
    GEMOR = "gemor"

    @property
    def label(self) -> str:
        return {
            RecordStatus.NEBIL: "⚪ Не были",
            RecordStatus.PROHOD: "🟢 Проходящие",
            RecordStatus.GEMOR: "🔴 Геморы",
        }[self]

    @property
    def site_button_selector(self) -> str:
        return f'input[onclick="setProbivkaProv(\'{self.value}\',\'no\')"]'

    @property
    def confirm_marker(self) -> str:
        return {
            RecordStatus.NEBIL: "НЕ БЫЛИ",
            RecordStatus.PROHOD: "ПРОХОДЯЩИЙ",
            RecordStatus.GEMOR: "ГЕМОРЫ",
        }[self]


class IntimCityError(Exception):
    """Base error for IntimCity service failures."""


class IntimCityAuthError(IntimCityError):
    """Authentication failed or session could not be established."""


class IntimCityTimeoutError(IntimCityError):
    """Timed out waiting for the site or check result."""


class ManualVerificationRequiredError(IntimCityError):
    """Site requested CAPTCHA, 2FA, or another manual confirmation."""


class AccessCodeRequiredError(IntimCityError):
    """The site periodically asks to re-enter the пробивка access code."""


ACCESS_CODE_MARKER = "активируйте код"
ACCESS_CODE_PATH = "/blacklist/access"


MAINTENANCE_PHRASES = (
    "технические работы",
    "технических работ",
    "техническое обслуживание",
    "временно недоступ",
)


def is_maintenance_page(text: str) -> bool:
    """True when the site itself says the service is under maintenance."""
    lowered = text.casefold()
    return any(phrase in lowered for phrase in MAINTENANCE_PHRASES)


class RecordNotInUnmarkedError(IntimCityError):
    """Stored check is no longer on the unmarked list, so it cannot be marked."""


@dataclass(frozen=True)
class FieldSelectors:
    form_selector: str
    input_selector: str
    submit_selector: str


# Confirmed selectors from live HTML of https://rlc.intimcity.cards/blacklist/probiv?auth=none
ADMIN_LOGIN_FORM = 'form[action="/admin_index.php"]'
ADMIN_LOGIN_USER = 'form[action="/admin_index.php"] input[name="NEW_AUTH_USER"]'
ADMIN_LOGIN_PASS = 'form[action="/admin_index.php"] input[name="NEW_AUTH_PW"]'
ADMIN_LOGIN_SUBMIT = 'form[action="/admin_index.php"] input[type="submit"]'

# Confirmed selectors from live authenticated HTML of https://rlc.intimcity.cards/blacklist/probiv
CONFIRMED_CHECK_SELECTORS: dict[CheckType, FieldSelectors] = {
    CheckType.PHONE: FieldSelectors(
        form_selector="form#phone_form",
        input_selector="form#phone_form input#tel",
        submit_selector='form#phone_form input[type="submit"]',
    ),
    CheckType.TELEGRAM: FieldSelectors(
        form_selector="form#telegram_userid_form",
        input_selector="form#telegram_userid_form input#telegram_userid",
        submit_selector='form#telegram_userid_form input[type="submit"]',
    ),
}

# Default neutral category on /blacklist/addn ("Лёгкий гемор — Другое")
DEFAULT_GEMOR_TYPE_RADIO = "#typegemor27"
MAX_COMMENT_LENGTH = 3000

MODAL_DISMISS_SELECTORS = (
    "#win18Modal._shown .win18-btn",
    "#inviteTgModal._shown .standard_window_close",
    '#inviteTgModal._shown input[name="disShow"]',
)

MANUAL_CHALLENGE_SELECTORS = (
    'iframe[src*="recaptcha"]',
    'iframe[src*="hcaptcha"]',
    'iframe[src*="captcha"]',
    'iframe[src*="challenges.cloudflare.com"]',
    ".g-recaptcha",
    ".h-captcha",
    'input[name*="captcha" i]',
    'input[name*="2fa" i]',
    'input[name*="otp" i]',
    "#cf-challenge-running",
)

BLOCKED_RESOURCE_TYPES = {"image", "media", "font"}
BLOCKED_ANALYTICS_HOSTS = (
    "mc.yandex.ru",
    "mc.yandex.com",
    "google-analytics.com",
    "googletagmanager.com",
    "top-fwz1.mail.ru",
)

RESULT_STOP_MARKERS = (
    "Этот телефон на Яндексе",
    "Этот телефон в Гугле",
    "Пользуясь Пробивкой, вы соглашаетесь",
    "Перезванивайте клиентам:",
    "Вернуться в Пробивку",
)

_SITE_ALLOWED_COMMENT_RE = re.compile(r'[^a-zA-Zа-яА-ЯёЁ0-9.,:;+!?()"_\-\n\s]')


def sanitize_site_comment(raw: str) -> str:
    """Apply the same character filter used by IntimCity's prepareText()."""
    cleaned = _SITE_ALLOWED_COMMENT_RE.sub("", raw.strip())
    return cleaned.strip()


def _row_contact_norms(check_type: CheckType, row: dict[str, str]) -> set[str]:
    norms: set[str] = set()
    contact = normalize_contact_for_match(check_type, row.get("contactText", ""))
    if contact:
        norms.add(contact)
    row_href = row.get("href") or ""
    if row_href:
        qs = parse_qs(urlparse(row_href).query)
        raw = ""
        if check_type == CheckType.PHONE and "tel" in qs:
            raw = qs["tel"][0]
        elif check_type == CheckType.TELEGRAM and "telegram_userid" in qs:
            raw = qs["telegram_userid"][0]
        href_norm = normalize_contact_for_match(check_type, raw) if raw else ""
        if href_norm:
            norms.add(href_norm)
    return norms


def normalize_contact_for_match(check_type: CheckType, value: str) -> str:
    """Normalize phone or Telegram ID strictly for matching a target row in #probivTable."""
    digits = re.sub(r"\D", "", value or "")
    if check_type == CheckType.PHONE:
        if len(digits) == 11 and digits.startswith("8"):
            return "7" + digits[1:]
        if len(digits) == 10:
            return "7" + digits
    return digits


def _is_today_date_text(date_text: str) -> bool:
    """Return True when #probivTable row timestamp indicates a check made today."""
    return "сегодня" in (date_text or "").strip().lower()


def _pick_latest_row(rows: list[dict[str, str]]) -> dict[str, str]:
    """Select the newest row by highest numeric ID (falling back to table order)."""
    def _sort_key(item: tuple[int, dict[str, str]]) -> tuple[int, int]:
        idx, row = item
        rid = str(row.get("id") or "").strip()
        return (int(rid) if rid.isdigit() else -1, idx)

    _, chosen = max(enumerate(rows), key=_sort_key)
    return chosen


def select_unambiguous_record(
    check_type: CheckType,
    query_value: str,
    before_ids: set[str],
    after_rows: list[dict[str, str]],
) -> tuple[str | None, bool, str | None]:
    """Identify the exact target row ID in #probivTable without guessing.

    Returns (record_id, is_ambiguous, searchn_url).
    """
    expected_type = check_type.site_data_type
    target_norm = normalize_contact_for_match(check_type, query_value)
    if not target_norm:
        return None, True, None

    matching: list[dict[str, str]] = []
    for row in after_rows:
        if row.get("dataType") != expected_type:
            continue
        row_norm = normalize_contact_for_match(check_type, row.get("contactText", ""))
        href_norm = ""
        href = row.get("href") or ""
        if href:
            qs = parse_qs(urlparse(href).query)
            if check_type == CheckType.PHONE and "tel" in qs:
                href_norm = normalize_contact_for_match(check_type, qs["tel"][0])
            elif check_type == CheckType.TELEGRAM and "telegram_userid" in qs:
                href_norm = normalize_contact_for_match(check_type, qs["telegram_userid"][0])

        if target_norm in {row_norm, href_norm}:
            matching.append(row)

    new_matching = [r for r in matching if r["id"] not in before_ids]
    if len(new_matching) >= 1:
        chosen = new_matching[0] if len(new_matching) == 1 else _pick_latest_row(new_matching)
        return chosen["id"], False, chosen.get("href") or None

    if len(new_matching) == 0 and len(matching) == 1:
        chosen = matching[0]
        return chosen["id"], False, chosen.get("href") or None

    # Repeated same-day checks on IntimCity reuse today's unmarked row rather than creating a new one.
    # If older unmarked rows from previous days also exist, pick the latest row marked "Сегодня".
    if len(new_matching) == 0 and len(matching) > 1:
        today_matching = [
            r for r in matching if _is_today_date_text(r.get("dateText", ""))
        ]
        if today_matching:
            chosen = _pick_latest_row(today_matching)
            return chosen["id"], False, chosen.get("href") or None

    return None, True, None


def _safe_error_text(exc: BaseException) -> str:
    """First line of an error with long digit runs masked, so phones never reach logs."""
    first_line = (str(exc).strip().splitlines() or [""])[0]
    masked = re.sub(r"\d{6,}", "#", first_line)[:200]
    return f"{type(exc).__name__}: {masked}"


class IntimCityService:
    """Lightweight Playwright client reusing a single browser session."""

    def __init__(self, settings: Settings, headless: bool | None = None) -> None:
        self._settings = settings
        self._headless = settings.headless if headless is None else headless
        self._lock = asyncio.Lock()
        self._playwright: Playwright | None = None
        self._browser: Browser | None = None
        self._context: BrowserContext | None = None
        self._page: Page | None = None
        self._stage = ""

    async def start(self) -> None:
        async with self._lock:
            await self._ensure_browser_locked()

    async def close(self) -> None:
        async with self._lock:
            await self._close_browser_locked()

    async def _close_browser_locked(self) -> None:
        for obj_name in ("_page", "_context", "_browser"):
            obj = getattr(self, obj_name, None)
            if obj is not None:
                try:
                    await obj.close()
                except Exception:
                    pass
                setattr(self, obj_name, None)
        if self._playwright is not None:
            try:
                await self._playwright.stop()
            except Exception:
                pass
            self._playwright = None

    async def _ensure_browser_locked(self, force_restart: bool = False) -> Page:
        if force_restart:
            await self._close_browser_locked()

        if self._page is not None and not self._page.is_closed():
            return self._page

        await self._close_browser_locked()
        self._settings.session_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self._settings.session_dir, 0o700)
        except OSError:
            pass

        self._playwright = await async_playwright().start()
        self._browser = await self._playwright.chromium.launch(
            headless=self._headless,
            args=[
                "--no-sandbox",
                "--disable-setuid-sandbox",
                "--disable-dev-shm-usage",
                "--no-first-run",
            ],
        )

        context_kwargs: dict[str, Any] = {
            "viewport": {"width": 1280, "height": 860},
            "locale": "ru-RU",
            "ignore_https_errors": False,
        }
        if self._settings.storage_state_path.exists():
            context_kwargs["storage_state"] = str(self._settings.storage_state_path)

        self._context = await self._browser.new_context(**context_kwargs)
        self._context.set_default_timeout(self._settings.request_timeout_ms)
        self._context.set_default_navigation_timeout(self._settings.request_timeout_ms)

        if self._headless:
            await self._context.route("**/*", self._route_filter)

        self._page = await self._context.new_page()
        return self._page

    @staticmethod
    async def _route_filter(route: Route) -> None:
        request = route.request
        url_lower = request.url.lower()
        if any(host in url_lower for host in BLOCKED_ANALYTICS_HOSTS):
            await route.abort()
            return
        if request.resource_type in BLOCKED_RESOURCE_TYPES:
            if any(k in url_lower for k in ("captcha", "recaptcha", "challenge")):
                await route.continue_()
            else:
                await route.abort()
            return
        await route.continue_()

    async def _save_storage_state_locked(self) -> None:
        if self._context is None:
            return
        self._settings.session_dir.mkdir(parents=True, exist_ok=True)
        await self._context.storage_state(path=str(self._settings.storage_state_path))
        try:
            os.chmod(self._settings.storage_state_path, 0o600)
        except OSError:
            pass

    async def _dismiss_modals(self, page: Page) -> None:
        try:
            await page.evaluate(
                """(selectors) => {
                    for (const sel of selectors) {
                        const el = document.querySelector(sel);
                        if (el && (el.offsetWidth || el.offsetHeight || el.getClientRects().length)) {
                            el.click();
                        }
                    }
                }""",
                list(MODAL_DISMISS_SELECTORS),
            )
        except PlaywrightError:
            pass

    async def _has_manual_challenge(self, page: Page) -> bool:
        url_lower = page.url.lower()
        if any(
            marker in url_lower
            for marker in (
                "captcha",
                "challenge",
                "auth.intimcity.cards",
                "/2fa",
                "2fa?",
                "2fa=",
            )
        ):
            return True
        try:
            return bool(
                await page.evaluate(
                    """(selectors) => {
                        if (document.getElementById('2fa_code')) return true;
                        const text = ((document.body && document.body.innerText) || '').toLowerCase();
                        if (text.includes('подтверждение входа') && text.includes('код подтверждения')) {
                            return true;
                        }
                        for (const sel of selectors) {
                            const el = document.querySelector(sel);
                            if (el && (el.offsetWidth || el.offsetHeight || el.getClientRects().length)) {
                                return true;
                            }
                        }
                        return false;
                    }""",
                    list(MANUAL_CHALLENGE_SELECTORS),
                )
            )
        except PlaywrightError:
            return False

    async def _is_login_required(self, page: Page) -> bool:
        url_lower = page.url.lower()
        if "auth.intim-city.lol" in url_lower or "auth=none" in url_lower:
            return True
        try:
            return bool(
                await page.evaluate(
                    """(sel) => {
                        const el = document.querySelector(sel);
                        return !!(el && (el.offsetWidth || el.offsetHeight || el.getClientRects().length));
                    }""",
                    ADMIN_LOGIN_USER,
                )
            )
        except PlaywrightError:
            return False

    async def _wait_for_meta_refresh(self, page: Page) -> None:
        """Follow server meta-refresh redirects (e.g. auth.intim-city.lol -> ?auth=none)."""
        for _ in range(3):
            if "auth.intim-city.lol" not in page.url.lower():
                break
            try:
                await page.wait_for_url(
                    lambda url: "auth.intim-city.lol" not in url.lower(),
                    timeout=min(self._settings.request_timeout_ms, 10000),
                )
            except PlaywrightTimeoutError:
                break
            await page.wait_for_load_state("domcontentloaded")

    def _origin_for(self, page: Page) -> str:
        """Stay on the mirror the site actually opened. Auth hosts stay on the configured one."""
        configured = urlparse(self._settings.intimcity_url)
        fallback = f"{configured.scheme}://{configured.netloc}"
        current = urlparse(page.url or "")
        host = (current.hostname or "").lower()
        if current.scheme not in {"http", "https"} or not current.netloc:
            return fallback
        if host.startswith("auth.") or host.endswith("intim-city.lol"):
            return fallback
        return f"{current.scheme}://{current.netloc}"

    def _check_page_url(self, page: Page) -> str:
        configured = urlparse(self._settings.intimcity_url)
        path = configured.path or "/blacklist/probiv"
        query = f"?{configured.query}" if configured.query else ""
        return f"{self._origin_for(page)}{path}{query}"

    def _on_check_page(self, page: Page) -> bool:
        target_path = urlparse(self._settings.intimcity_url).path.rstrip("/")
        current = page.url or ""
        return (
            urlparse(current).path.rstrip("/") == target_path
            and "auth=none" not in current.lower()
        )

    async def _open_target_page_locked(self, page: Page) -> None:
        for attempt in range(2):
            try:
                await page.goto(self._check_page_url(page), wait_until="domcontentloaded")
                break
            except PlaywrightError as exc:
                if attempt == 0 and "interrupted by another navigation" in str(exc).lower():
                    logger.info("Target navigation interrupted by post-login redirect; retrying once.")
                    try:
                        await page.wait_for_load_state("domcontentloaded", timeout=10000)
                    except PlaywrightError:
                        pass
                    continue
                raise
        await self._wait_for_meta_refresh(page)
        await self._dismiss_modals(page)

    async def _perform_login_locked(self, page: Page) -> None:
        self._settings.validate_intimcity()
        await self._dismiss_modals(page)

        if await self._has_manual_challenge(page):
            raise ManualVerificationRequiredError(
                "Сайт запросил CAPTCHA или дополнительное подтверждение. "
                "Пройдите проверку вручную в браузере."
            )

        login_input = page.locator(ADMIN_LOGIN_USER).first
        password_input = page.locator(ADMIN_LOGIN_PASS).first
        submit_btn = page.locator(ADMIN_LOGIN_SUBMIT).first

        login_visible = False
        try:
            await login_input.wait_for(state="visible", timeout=3000)
            login_visible = True
        except PlaywrightTimeoutError:
            login_visible = False

        if not login_visible:
            # Fallback: stale cookies on auth.intim-city.lol prevent redirect to /admin.php.
            # Clear expired cookies and re-open /admin.php so the site redirects cleanly to the login form.
            if self._context is not None:
                await self._context.clear_cookies()
            admin_url = f"{self._origin_for(page)}/admin.php"
            logger.info(
                "Admin login form not visible on %s; cleared cookies and navigating to %s",
                page.url,
                admin_url,
            )
            await page.goto(admin_url, wait_until="domcontentloaded")
            await self._wait_for_meta_refresh(page)
            await self._dismiss_modals(page)
            if await self._has_manual_challenge(page):
                raise ManualVerificationRequiredError(
                    "Сайт запросил CAPTCHA или дополнительное подтверждение. "
                    "Пройдите проверку вручную в браузере."
                )
            try:
                await login_input.wait_for(state="visible", timeout=10000)
            except PlaywrightTimeoutError as exc:
                raise IntimCityAuthError(
                    "Форма входа в личный кабинет не найдена на странице."
                ) from exc

        await login_input.fill(self._settings.intimcity_login)
        await password_input.fill(self._settings.intimcity_password)

        try:
            async with page.expect_navigation(
                wait_until="domcontentloaded",
                timeout=self._settings.request_timeout_ms,
            ):
                await submit_btn.click()
        except PlaywrightTimeoutError:
            await page.wait_for_load_state("domcontentloaded")

        await self._wait_for_meta_refresh(page)
        await self._dismiss_modals(page)

        if await self._has_manual_challenge(page):
            raise ManualVerificationRequiredError(
                "После входа IntimCity запросил код из письма (2FA). "
                "Пройдите подтверждение один раз и сохраните сессию."
            )

        await self._open_target_page_locked(page)

        if await self._has_manual_challenge(page):
            raise ManualVerificationRequiredError(
                "IntimCity запросил код из письма (2FA) для доступа к проверкам."
            )

        if await self._is_login_required(page):
            raise IntimCityAuthError(
                "Не удалось авторизоваться. Проверьте логин и пароль сервиса."
            )

        # Guard: guest /user.php without the check form is not a usable session.
        if "user.php" in page.url.lower() and not await page.locator(
            "form#phone_form"
        ).first.is_visible(timeout=1500):
            raise ManualVerificationRequiredError(
                "Сессия IntimCity не даёт доступ к форме проверки. "
                "Нужен повторный вход с кодом из письма (2FA)."
            )

        await self._save_storage_state_locked()
        logger.info("IntimCity session authenticated and saved.")

    async def ensure_authenticated(self) -> tuple[str, str]:
        """Ensure an active authorized session on INTIMCITY_URL. Returns (url, title)."""
        async with self._lock:
            page = await self._ensure_browser_locked()
            try:
                await self._open_target_page_locked(page)
                if await self._has_manual_challenge(page):
                    raise ManualVerificationRequiredError(
                        "Сайт запросил CAPTCHA или дополнительное подтверждение."
                    )
                if await self._is_login_required(page):
                    logger.info("IntimCity session missing or expired; authenticating...")
                    await self._perform_login_locked(page)
                else:
                    await self._save_storage_state_locked()
                return page.url, await page.title()
            except PlaywrightTimeoutError as exc:
                raise IntimCityTimeoutError(
                    "Превышено время ожидания ответа."
                ) from exc
            except PlaywrightError as exc:
                logger.warning("Playwright connection error; restarting browser.")
                await self._close_browser_locked()
                raise IntimCityError(
                    "Ошибка соединения. Попробуйте повторить запрос."
                ) from exc

    async def manual_login_and_save(self, wait_timeout_sec: int = 300) -> tuple[str, str]:
        """Open a visible browser window for manual CAPTCHA/2FA login and save the session."""
        async with self._lock:
            self._headless = False
            page = await self._ensure_browser_locked(force_restart=True)
            await self._open_target_page_locked(page)

            if (
                self._settings.intimcity_login
                and self._settings.intimcity_password
                and await page.locator(ADMIN_LOGIN_USER).first.is_visible(timeout=1500)
            ):
                await page.locator(ADMIN_LOGIN_USER).first.fill(
                    self._settings.intimcity_login
                )
                await page.locator(ADMIN_LOGIN_PASS).first.fill(
                    self._settings.intimcity_password
                )

            target_path = urlparse(self._settings.intimcity_url).path.rstrip("/")
            deadline = asyncio.get_running_loop().time() + wait_timeout_sec
            while asyncio.get_running_loop().time() < deadline:
                if page.is_closed():
                    raise IntimCityAuthError("Окно браузера было закрыто до завершения входа.")
                cur_url = page.url
                cur_path = urlparse(cur_url).path.rstrip("/")
                on_target = cur_path == target_path and "auth=none" not in cur_url.lower()
                if on_target and not await self._is_login_required(page):
                    await self._save_storage_state_locked()
                    return page.url, await page.title()
                if (
                    "admin_index.php" in cur_url.lower()
                    and not await self._is_login_required(page)
                    and not await self._has_manual_challenge(page)
                ):
                    await self._open_target_page_locked(page)
                    if not await self._is_login_required(page):
                        await self._save_storage_state_locked()
                        return page.url, await page.title()
                await asyncio.sleep(1.0)

            raise IntimCityTimeoutError("Время ожидания ручного входа истекло.")

    async def diagnose_probiv_page(self) -> dict[str, Any]:
        """Inspect confirmed check forms on the authenticated /blacklist/probiv page."""
        await self.ensure_authenticated()
        async with self._lock:
            page = await self._ensure_browser_locked()
            snapshot: dict[str, Any] = await page.evaluate(
                """() => {
                    const targetFormIds = ['phone_form', 'telegram_userid_form'];
                    const forms = targetFormIds.map((fid) => {
                        const form = document.getElementById(fid);
                        if (!form) return { id: fid, found: false };
                        const fields = Array.from(form.querySelectorAll('input, button, select')).map((el) => ({
                            tag: el.tagName.toLowerCase(),
                            type: el.getAttribute('type') || '',
                            name: el.getAttribute('name') || '',
                            id: el.id || '',
                            className: el.className || '',
                            maxlength: el.getAttribute('maxlength') || '',
                            placeholder: el.getAttribute('placeholder') || '',
                            visible: !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length),
                        }));
                        return {
                            id: fid,
                            found: true,
                            action: form.getAttribute('action') || '',
                            method: form.getAttribute('method') || '',
                            target: form.getAttribute('target') || '',
                            fields,
                        };
                    });
                    return {
                        url: location.href,
                        title: document.title,
                        forms,
                    };
                }"""
            )
            return snapshot

    async def _read_probiv_table_rows_locked(self, page: Page) -> list[dict[str, str]]:
        """Read all unmarked check rows from #probivTable on /blacklist/probiv."""
        return await page.evaluate(
            """() => {
                const rows = [];
                for (const cb of document.querySelectorAll('#probivTable input.cbprob')) {
                    const id = String(cb.value || '').trim();
                    if (!id) continue;
                    const tr = document.getElementById('rowProbiv' + id) || cb.closest('tr');
                    const span = document.getElementById('rowProbivText' + id);
                    const link = tr ? tr.querySelector('a[href*="/blacklist/searchn"]') : null;
                    let dateText = '';
                    if (tr) {
                        for (const td of tr.querySelectorAll('td')) {
                            const txt = (td.innerText || '').trim();
                            if (/^(?:сегодня|вчера|\\d{2}\\.\\d{2})(?:\\s|$)/i.test(txt)) {
                                dateText = txt;
                                break;
                            }
                        }
                    }
                    rows.push({
                        id,
                        dataType: String(cb.getAttribute('data-type') || '').trim(),
                        contactText: span ? (span.innerText || '').trim() : (link ? (link.innerText || '').trim() : ''),
                        href: link ? link.href : '',
                        dateText,
                    });
                }
                return rows;
            }"""
        )

    @staticmethod
    async def _needs_access_code(page: Page) -> bool:
        if ACCESS_CODE_PATH in page.url:
            return True
        try:
            return bool(
                await page.evaluate(
                    "(marker) => !!document.body && (document.body.innerText || '').includes(marker)",
                    ACCESS_CODE_MARKER,
                )
            )
        except PlaywrightError:
            return False

    async def _enter_access_code_locked(self, page: Page) -> None:
        """Re-enter the пробивка access code on the main tab and keep the session."""
        code = self._settings.intimcity_access_code
        if not code:
            logger.warning("IntimCity asks for the access code, INTIMCITY_ACCESS_CODE is not set.")
            raise IntimCityError(
                "Сайт запросил код доступа к пробивке, а код боту не задан."
            )
        self._stage = "ввод кода доступа"
        await page.goto(
            f"{self._origin_for(page)}{ACCESS_CODE_PATH}", wait_until="domcontentloaded"
        )
        submit = page.get_by_role("button", name="Ввести код").first
        form = page.locator("form", has=submit).first
        field = form.locator(
            "input:not([type=hidden]):not([type=submit]):not([type=button]):not([type=checkbox])"
        ).first
        await field.fill(code)
        try:
            async with page.expect_navigation(
                wait_until="domcontentloaded",
                timeout=self._settings.request_timeout_ms,
            ):
                await submit.click()
        except PlaywrightTimeoutError:
            pass
        body = await page.evaluate("() => document.body ? document.body.innerText : ''")
        rejected = "Не верный код" in body
        if not rejected:
            await self._open_target_page_locked(page)
            rejected = await self._needs_access_code(page)
        if rejected:
            logger.warning("IntimCity rejected the configured access code.")
            raise IntimCityError("Сайт не принял код доступа к пробивке.")
        await self._save_storage_state_locked()
        logger.info("IntimCity access code accepted.")

    async def _log_result_page_shape(self, result_page: Page) -> None:
        """Describe a result page without history sections; digits are masked."""
        try:
            shape = await result_page.evaluate(
                """() => {
                    const body = document.body;
                    const text = body ? (body.innerText || '') : '';
                    return {
                        title: document.title || '',
                        text_len: text.length,
                        children: body ? body.children.length : 0,
                        ids: body ? Array.from(body.querySelectorAll('[id]')).slice(0, 25).map((e) => e.id) : [],
                        head: text.replace(/\\s+/g, ' ').slice(0, 300),
                    };
                }"""
            )
        except PlaywrightError:
            logger.warning("Result page shape unavailable.")
            return
        parsed = urlparse(result_page.url)
        mask = lambda value: re.sub(r"\d{4,}", "#", str(value))
        logger.warning(
            "Result page has no history sections: url=%s%s title=%r text_len=%s "
            "children=%s ids=%s head=%r",
            parsed.netloc,
            parsed.path,
            mask(shape.get("title")),
            shape.get("text_len"),
            shape.get("children"),
            mask(",".join(shape.get("ids") or [])),
            mask(shape.get("head")),
        )

    async def _wait_and_extract_searchn_payload(self, result_page: Page) -> dict[str, Any]:
        """Wait for /blacklist/searchn content and extract structured stats & reviews DOM."""
        await result_page.wait_for_function(
            """(stopMarkers) => {
                // The site streams this page; reading it mid-load yields zero stats.
                if (!document.body || document.readyState === 'loading') return false;
                if (location.href === 'about:blank') return false;
                if (document.getElementById('tblusersprobivka')) return true;
                const text = (document.body.innerText || '');
                if (text.includes('активируйте код')) return true;
                if (text.includes('Поиск в списке проверявшихся') || text.includes('Поиск в списке геморов')) {
                    return true;
                }
                const kids = Array.from(document.body.children);
                const anchorIdx = kids.findIndex(
                    (el) => (el.classList && el.classList.contains('probiv_everyday'))
                        || el.id === 'car_form'
                );
                const tail = anchorIdx >= 0 ? kids.slice(anchorIdx + 1) : kids;
                for (const el of tail) {
                    const tag = el.tagName.toLowerCase();
                    if (tag === 'script' || tag === 'style' || tag === 'br' || tag === 'form') continue;
                    if (el.id === 'UnbindList' || el.id === 'flashcontent' || el.id === 'oPersistDiv') continue;
                    const t = (el.innerText || '').trim();
                    if (!t) continue;
                    if (stopMarkers.some((m) => t.includes(m))) break;
                    return true;
                }
                return false;
            }""",
            arg=list(RESULT_STOP_MARKERS),
            timeout=self._settings.request_timeout_ms,
        )
        if await self._needs_access_code(result_page):
            raise AccessCodeRequiredError("Сайт запросил код доступа к пробивке.")
        try:
            await result_page.wait_for_function(
                """() => !!document.getElementById('tblusersprobivka')
                    || (document.body.innerText || '').includes('Поиск в списке проверявшихся')
                    || (document.body.innerText || '').includes('Поиск в списке геморов')""",
                timeout=5000,
            )
        except PlaywrightTimeoutError:
            await self._log_result_page_shape(result_page)

        return await result_page.evaluate(
            """() => {
                const kids = Array.from(document.body.children);
                const checkedDiv = kids.find(
                    (el) => el.querySelector('#tblusersprobivka')
                        || (el.innerText || '').includes('Поиск в списке проверявшихся')
                );

                let declaredTotalText = '';
                let notFoundInChecked = false;
                if (checkedDiv) {
                    const clone = checkedDiv.cloneNode(true);
                    clone.querySelectorAll('#tblusersinfo, #tblusersprobivka, #timeline, script, style').forEach((n) => n.remove());
                    declaredTotalText = (clone.innerText || '').trim();
                    const lower = declaredTotalText.toLowerCase();
                    notFoundInChecked = lower.includes('ничего не найдено') || lower.includes('не проверялся');
                }

                const probivkaRows = [];
                const publicNotes = [];
                const tbl = document.getElementById('tblusersprobivka');
                if (tbl) {
                    for (const div of tbl.querySelectorAll('.add_comm')) {
                        const rowText = (div.innerText || '').trim();
                        if (rowText) {
                            probivkaRows.push(rowText);
                        }
                        const noteEl = div.querySelector('.bgcolorlightyellow, .pometka_txt, .user_comm');
                        if (noteEl) {
                            const noteText = (noteEl.innerText || '').trim();
                            if (noteText) {
                                const m = rowText.match(/^(\\d{2}\\.\\d{2}\\.\\d{4})/);
                                publicNotes.push({
                                    date: m ? m[1] : '',
                                    text: noteText,
                                });
                            }
                        }
                    }
                }

                const gemorDiv = kids.find(
                    (el) => (el.innerText || '').includes('Поиск в списке геморов')
                );
                const gemorEntries = [];
                if (gemorDiv) {
                    const innerTables = gemorDiv.querySelectorAll('table table');
                    for (const table of innerTables) {
                        const rows = table.querySelectorAll(':scope > tbody > tr, :scope > tr');
                        if (rows.length === 0) continue;
                        const header = (rows[0].innerText || '').trim();
                        let bodyText = '';
                        const extraComments = [];

                        if (rows.length >= 2) {
                            const bodyTd = rows[1].querySelector('td');
                            if (bodyTd) {
                                const italicEls = Array.from(bodyTd.querySelectorAll(':scope > i'));
                                const textParts = [];
                                for (const iEl of italicEls) {
                                    const rawI = (iEl.innerText || '').trim();
                                    if (!rawI) continue;
                                    // Skip the metadata <i> that only displays contact info
                                    if (/^(Телефон|Telegram|Телеграм|Адрес|E-mail|Skype|Авто)\\s*:/i.test(rawI)) {
                                        continue;
                                    }
                                    const iClone = iEl.cloneNode(true);
                                    // Remove trailing author nickname <span> if other review text exists
                                    const directSpans = Array.from(iClone.querySelectorAll(':scope > span'));
                                    if (directSpans.length > 0) {
                                        const lastSpan = directSpans[directSpans.length - 1];
                                        const beforeRemove = (iClone.textContent || '').trim();
                                        const spanText = (lastSpan.textContent || '').trim();
                                        if (beforeRemove.length > spanText.length) {
                                            lastSpan.remove();
                                        }
                                    }
                                    iClone.querySelectorAll('br').forEach((br) => br.replaceWith('\\n'));
                                    const cleaned = (iClone.textContent || '').trim();
                                    if (cleaned) {
                                        textParts.push(cleaned);
                                    }
                                }
                                bodyText = textParts.join('\\n').trim();
                            }
                        }

                        // Capture any extra reply/rebuttal rows inside the gemor table
                        for (let r = 2; r < rows.length; r++) {
                            const txt = (rows[r].innerText || '').trim();
                            if (!txt) continue;
                            if (txt.includes('Прокомментировать') && txt.includes('Опровергнуть')) continue;
                            extraComments.push(txt);
                        }

                        if (header || bodyText) {
                            gemorEntries.push({
                                header,
                                body_text: bodyText,
                                extra_comments: extraComments,
                            });
                        }
                    }
                }

                return {
                    declared_total_text: declaredTotalText,
                    not_found_in_checked: notFoundInChecked,
                    probivka_rows: probivkaRows,
                    gemor_entries: gemorEntries,
                    public_notes: publicNotes,
                };
            }"""
        )

    async def _is_probiv_page_ready_locked(self, page: Page, field: FieldSelectors) -> bool:
        """Check if the existing tab is already on an authenticated /blacklist/probiv with the form visible."""
        target_path = urlparse(self._settings.intimcity_url).path.rstrip("/")
        cur_url = page.url or ""
        if urlparse(cur_url).path.rstrip("/") != target_path or "auth=none" in cur_url.lower():
            return False
        if await self._is_login_required(page) or await self._has_manual_challenge(page):
            return False
        try:
            return bool(
                await page.evaluate(
                    """([inputSel, submitSel]) => {
                        const inp = document.querySelector(inputSel);
                        const btn = document.querySelector(submitSel);
                        const vis = (el) => !!(el && (el.offsetWidth || el.offsetHeight || el.getClientRects().length));
                        return vis(inp) && vis(btn);
                    }""",
                    [field.input_selector, field.submit_selector],
                )
            )
        except PlaywrightError:
            return False

    async def check(self, check_type: CheckType, query_value: str) -> CheckReport:
        """Execute a check and immediately resolve the unmarked record_id."""
        report, before_ids = await self.check_fast(check_type, query_value)
        record_id, record_ambiguous, searchn_url = await self.resolve_record_id(
            check_type=check_type,
            query_value=query_value,
            before_ids=before_ids,
        )
        return CheckReport(
            check_type=report.check_type,
            query=report.query,
            stats=report.stats,
            reviews=report.reviews,
            record_id=record_id,
            record_ambiguous=record_ambiguous,
            searchn_url=searchn_url,
        )

    async def check_fast(
        self,
        check_type: CheckType,
        query_value: str,
        *,
        queue_wait_sec: float = 25.0,
    ) -> tuple[CheckReport, set[str]]:
        """Execute a check with minimal latency, returning (report, before_ids) immediately."""
        field = CONFIRMED_CHECK_SELECTORS[check_type]

        try:
            await asyncio.wait_for(self._lock.acquire(), timeout=queue_wait_sec)
        except asyncio.TimeoutError as exc:
            raise IntimCityTimeoutError(
                "Сейчас очередь проверок занята. Попробуйте ещё раз через минуту."
            ) from exc

        try:
            for attempt in range(2):
                try:
                    return await self._run_check_once_locked(
                        check_type=check_type,
                        field=field,
                        query_value=query_value,
                        force_reload=(attempt > 0),
                    )
                except IntimCityAuthError:
                    if attempt == 1:
                        raise
                    logger.info("Retrying check after re-authentication.")
                except StatsDiscrepancyError as exc:
                    raise IntimCityError(str(exc)) from exc
                except PlaywrightTimeoutError as exc:
                    stage = self._stage or "неизвестно"
                    page_url = self._page.url if self._page is not None else ""
                    logger.warning(
                        "IntimCity check timed out at stage %r (url=%s, attempt=%d): %s",
                        stage,
                        page_url,
                        attempt + 1,
                        exc,
                    )
                    await self._close_browser_locked()
                    # Не ретраим таймаут — лучше быстро отдать VOID/ПЕРВАХОД.
                    raise IntimCityTimeoutError(
                        f"Сервис не ответил в установленный таймаут.\n"
                        f"Этап: {stage}"
                    ) from exc
                except PlaywrightError as exc:
                    logger.warning(
                        "IntimCity browser error stage=%r attempt=%d: %s",
                        self._stage or "неизвестно",
                        attempt + 1,
                        _safe_error_text(exc),
                    )
                    await self._close_browser_locked()
                    if attempt == 1:
                        raise IntimCityError(
                            "Потеряно соединение. Попробуйте ещё раз."
                        ) from exc
                    logger.warning("Recovering Playwright browser after error.")

            raise IntimCityError("Не удалось завершить проверку.")
        finally:
            self._lock.release()

    async def keep_warm(self) -> None:
        """Keep the idle browser and session alive so a user check never starts cold."""
        if self._lock.locked():
            return
        field = CONFIRMED_CHECK_SELECTORS[CheckType.PHONE]
        async with self._lock:
            try:
                page = await self._ensure_browser_locked()
                await asyncio.wait_for(page.evaluate("1"), timeout=5)
                self._stage = "поддержание сессии"
                await self._open_target_page_locked(page)
                if await self._is_login_required(page):
                    await self._perform_login_locked(page)
                if await self._needs_access_code(page):
                    await self._enter_access_code_locked(page)
                if await self._is_probiv_page_ready_locked(page, field):
                    await self._save_storage_state_locked()
                    return
                logger.warning("Keep-warm: check form is not ready on %s.", page.url)
            except ManualVerificationRequiredError:
                logger.warning("Keep-warm: IntimCity requires manual verification (2FA).")
            except IntimCityError as exc:
                logger.warning("Keep-warm: %s", exc)
            except Exception as exc:
                logger.warning(
                    "Keep-warm failed, restarting browser: %s", _safe_error_text(exc)
                )
                await self._close_browser_locked()

    async def probe_search(self) -> bool:
        """Confirm the search form itself answers. An open homepage is not enough."""
        field = CONFIRMED_CHECK_SELECTORS[CheckType.PHONE]
        try:
            await asyncio.wait_for(self._lock.acquire(), timeout=20)
        except asyncio.TimeoutError:
            return False
        try:
            page = await self._ensure_browser_locked()
            self._stage = "проверка поиска"
            await self._open_target_page_locked(page)
            if await self._page_is_maintenance(page):
                return False
            if await self._is_login_required(page):
                await self._perform_login_locked(page)
            if await self._page_is_maintenance(page) or not self._on_check_page(page):
                return False
            await page.locator(field.input_selector).first.wait_for(
                state="visible",
                timeout=8000,
            )
            return await self._is_probiv_page_ready_locked(page, field)
        except Exception:
            logger.warning("Search probe did not reach the check form.")
            return False
        finally:
            self._lock.release()

    async def _page_is_maintenance(self, page: Page) -> bool:
        try:
            text = await page.evaluate(
                "() => ((document.body && document.body.innerText) || '').slice(0, 4000)"
            )
        except PlaywrightError:
            return False
        return is_maintenance_page(str(text or ""))

    async def resolve_record_id(
        self,
        check_type: CheckType,
        query_value: str,
        before_ids: set[str],
        force_reload: bool = False,
    ) -> tuple[str | None, bool, str | None]:
        """Resolve the newly created unmarked row ID on /blacklist/probiv after a check."""
        async with self._lock:
            try:
                page = await self._ensure_browser_locked()
                target_path = urlparse(self._settings.intimcity_url).path.rstrip("/")
                on_probiv = (
                    urlparse(page.url or "").path.rstrip("/") == target_path
                    and "auth=none" not in (page.url or "").lower()
                )

                need_goto = force_reload or not on_probiv
                if not need_goto:
                    try:
                        await page.wait_for_function(
                            "() => !window.__probivReloadMarker && !!document.getElementById('probivTable')",
                            timeout=4500,
                        )
                    except (PlaywrightTimeoutError, PlaywrightError):
                        # Native reload either didn't fire yet or destroyed execution context mid-wait
                        need_goto = True

                if need_goto:
                    await self._open_target_page_locked(page)

                if await self._is_login_required(page):
                    await self._perform_login_locked(page)

                after_rows = await self._read_probiv_table_rows_locked(page)
                record_id, ambiguous, searchn_url = select_unambiguous_record(
                    check_type=check_type,
                    query_value=query_value,
                    before_ids=before_ids,
                    after_rows=after_rows,
                )

                # If native reload returned stale DOM before the server persisted the row, reload once cleanly
                if record_id is None and not need_goto:
                    await self._open_target_page_locked(page)
                    if await self._is_login_required(page):
                        await self._perform_login_locked(page)
                    after_rows = await self._read_probiv_table_rows_locked(page)
                    record_id, ambiguous, searchn_url = select_unambiguous_record(
                        check_type=check_type,
                        query_value=query_value,
                        before_ids=before_ids,
                        after_rows=after_rows,
                    )

                return record_id, ambiguous, searchn_url
            except PlaywrightError:
                logger.warning("Could not refresh #probivTable to identify record_id.")
                return None, True, None

    async def _run_check_once_locked(
        self,
        check_type: CheckType,
        field: FieldSelectors,
        query_value: str,
        force_reload: bool = False,
    ) -> tuple[CheckReport, set[str]]:
        self._stage = "запуск браузера"
        page = await self._ensure_browser_locked()

        if force_reload or not await self._is_probiv_page_ready_locked(page, field):
            self._stage = "открытие страницы пробивки"
            await self._open_target_page_locked(page)
            if await self._has_manual_challenge(page):
                raise ManualVerificationRequiredError(
                    "Сайт запросил CAPTCHA или дополнительное подтверждение. "
                    "Требуется ручное прохождение."
                )
            if await self._is_login_required(page):
                self._stage = "вход в личный кабинет"
                await self._perform_login_locked(page)
            if await self._page_is_maintenance(page):
                raise IntimCityError("Сайт вернул страницу технических работ.")
        else:
            await self._dismiss_modals(page)
            if await self._page_is_maintenance(page):
                raise IntimCityError("Сайт вернул страницу технических работ.")

        if not self._on_check_page(page):
            logger.warning(
                "Check opened %s instead of the form page; signing in again.",
                page.url,
            )
            self._stage = "вход в личный кабинет"
            await self._perform_login_locked(page)

        if await self._needs_access_code(page):
            await self._enter_access_code_locked(page)

        self._stage = "форма проверки"
        input_loc = page.locator(field.input_selector).first
        submit_loc = page.locator(field.submit_selector).first
        try:
            await input_loc.wait_for(state="visible", timeout=8000)
        except PlaywrightTimeoutError:
            logger.warning(
                "Check form is not visible on %s; signing in again.",
                page.url,
            )
            if await self._has_manual_challenge(page):
                raise ManualVerificationRequiredError(
                    "IntimCity запросил подтверждение входа (код из письма). "
                    "Нужно один раз пройти 2FA и сохранить сессию."
                )
            self._stage = "вход в личный кабинет"
            await self._perform_login_locked(page)
            if await self._has_manual_challenge(page):
                raise ManualVerificationRequiredError(
                    "IntimCity запросил подтверждение входа (код из письма). "
                    "Нужно один раз пройти 2FA и сохранить сессию."
                )
            self._stage = "форма проверки"
            input_loc = page.locator(field.input_selector).first
            submit_loc = page.locator(field.submit_selector).first
            await input_loc.wait_for(state="visible")

        before_rows = await self._read_probiv_table_rows_locked(page)
        before_ids = {r["id"] for r in before_rows}
        await input_loc.fill(query_value)

        # Mark current document so resolve_record_id can detect when the site's 1s reload finishes
        try:
            await page.evaluate("() => { window.__probivReloadMarker = Date.now(); }")
        except PlaywrightError:
            pass

        dialog_messages: list[str] = []

        async def _on_dialog(dialog: Dialog) -> None:
            dialog_messages.append(dialog.message)
            try:
                await dialog.dismiss()
            except PlaywrightError:
                pass

        page.on("dialog", _on_dialog)
        result_page: Page | None = None
        self._stage = "открытие окна результата"
        try:
            popup_task = asyncio.create_task(
                page.wait_for_event("popup", timeout=self._settings.request_timeout_ms)
            )
            try:
                await submit_loc.click()
                if dialog_messages:
                    popup_task.cancel()
                    raise IntimCityError(f"Сайт отклонил ввод: {dialog_messages[0]}")
                result_page = await popup_task
            except PlaywrightTimeoutError:
                if dialog_messages:
                    raise IntimCityError(f"Сайт отклонил ввод: {dialog_messages[0]}")
                raise
            finally:
                if not popup_task.done():
                    popup_task.cancel()
        finally:
            page.remove_listener("dialog", _on_dialog)

        self._stage = "загрузка результата"
        try:
            await result_page.wait_for_load_state(
                "domcontentloaded",
                timeout=self._settings.request_timeout_ms,
            )
            await self._wait_for_meta_refresh(result_page)

            if await self._has_manual_challenge(result_page):
                raise ManualVerificationRequiredError(
                    "Во время проверки сайт запросил CAPTCHA или ручное подтверждение."
                )

            if await self._is_login_required(result_page):
                raise IntimCityAuthError(
                    "Сессия истекла во время выполнения запроса."
                )
            if await self._page_is_maintenance(result_page):
                raise IntimCityError("Сайт вернул страницу технических работ.")

            self._stage = "ожидание данных результата"
            try:
                payload = await self._wait_and_extract_searchn_payload(result_page)
            except AccessCodeRequiredError:
                await self._enter_access_code_locked(page)
                raise IntimCityAuthError("Код доступа введён, повторяю проверку.")
            stats, reviews = parse_check_result(payload)
        finally:
            try:
                await result_page.close()
            except Exception:
                pass

        report = CheckReport(
            check_type=check_type.value,
            query=query_value,
            stats=stats,
            reviews=reviews,
            record_id=None,
            record_ambiguous=False,
            searchn_url=None,
        )
        return report, before_ids

    async def apply_status_and_comment(
        self,
        check_type: CheckType,
        query_value: str,
        record_id: str | None,
        status: RecordStatus,
        comment: str | None = None,
        searchn_url: str | None = None,
    ) -> tuple[CheckReport | None, str]:
        """Submit status and optional comment ('Пометка') to IntimCity and verify persistence."""
        if not record_id:
            raise IntimCityError(
                "Невозможно однозначно определить целевую запись. "
                "Операция остановлена, чтобы не изменить посторонние записи."
            )

        raw_comment = (comment or "").strip()
        if len(raw_comment) > MAX_COMMENT_LENGTH:
            raise IntimCityError(
                f"Комментарий превышает допустимую длину ({MAX_COMMENT_LENGTH} символов)."
            )
        clean_comment = sanitize_site_comment(raw_comment) if raw_comment else ""
        if raw_comment and not clean_comment:
            raise IntimCityError(
                "Комментарий содержит только неподдерживаемые сайтом символы."
            )
        if status == RecordStatus.GEMOR and not clean_comment:
            raise IntimCityError(
                "Для статуса «Геморы» нужно указать комментарий с описанием."
            )

        async with self._lock:
            for attempt in range(2):
                try:
                    return await self._apply_status_once_locked(
                        check_type=check_type,
                        query_value=query_value,
                        record_id=record_id,
                        status=status,
                        clean_comment=clean_comment,
                        searchn_url=searchn_url,
                    )
                except IntimCityAuthError:
                    if attempt == 1:
                        raise
                    logger.info("Retrying status save after re-authentication.")
                except PlaywrightTimeoutError as exc:
                    raise IntimCityTimeoutError(
                        "Превышено время ожидания при сохранении статуса."
                    ) from exc
                except PlaywrightError as exc:
                    await self._close_browser_locked()
                    if attempt == 1:
                        raise IntimCityError(
                            "Ошибка соединения при сохранении статуса."
                        ) from exc
                    logger.warning("Recovering Playwright browser during status save.")

        raise IntimCityError("Не удалось сохранить статус.")

    async def _save_pometka_locked(
        self,
        page: Page,
        record_id: str,
        clean_comment: str,
    ) -> None:
        """Save comment via the site's native 'Пометка' UI (saveCommProbivka -> POST /blacklist)."""
        tr_edit = page.locator(f"#trEdit{record_id}")
        textarea = page.locator(f"#comprobiv{record_id}")
        save_btn = page.locator(f"#btnComm{record_id}")

        if not await tr_edit.is_visible(timeout=400):
            toggle_cell = page.locator(f"#rowProbiv{record_id} td._unmarked-punches").first
            await toggle_cell.click()
            await textarea.wait_for(state="visible")

        await textarea.fill(clean_comment)
        await textarea.dispatch_event("change")

        def _is_save_comment_response(resp: Response) -> bool:
            if resp.request.method != "POST":
                return False
            path = urlparse(resp.url).path.rstrip("/")
            if path != "/blacklist":
                return False
            post_data = resp.request.post_data or ""
            return "a=savecomprobivka" in post_data and f"id={record_id}" in post_data

        dialog_errors: list[str] = []

        async def _on_dialog(dialog: Dialog) -> None:
            dialog_errors.append(dialog.message)
            try:
                await dialog.dismiss()
            except PlaywrightError:
                pass

        page.on("dialog", _on_dialog)
        try:
            async with page.expect_response(
                _is_save_comment_response,
                timeout=self._settings.request_timeout_ms,
            ) as resp_info:
                await save_btn.click()
            response = await resp_info.value
        finally:
            page.remove_listener("dialog", _on_dialog)

        if dialog_errors:
            raise IntimCityError(f"Сайт отклонил сохранение пометки: {dialog_errors[0]}")

        if response.status != 200:
            raise IntimCityError(
                f"Ошибка сохранения пометки (HTTP {response.status})."
            )

        try:
            data = await response.json()
        except Exception as exc:
            raise IntimCityError(
                "Не удалось подтвердить сохранение пометки: некорректный ответ сервера."
            ) from exc

        if not isinstance(data, dict) or data.get("res") is not True:
            mess = data.get("mess") if isinstance(data, dict) else ""
            raise IntimCityError(
                f"Сохранение пометки не подтверждено{f': {mess}' if mess else '.'}"
            )

        # Wait for site JS callback to reset #commChange{record_id} to 'no'
        await page.wait_for_function(
            """(rid) => {
                const el = document.getElementById('commChange' + rid);
                return !el || el.value === 'no';
            }""",
            arg=record_id,
            timeout=5000,
        )

    async def _select_only_target_checkbox_locked(self, page: Page, record_id: str) -> None:
        """Uncheck all rows and check strictly record_id, verifying single selection."""
        selected_ids: list[str] = await page.evaluate(
            """(rid) => {
                const all = Array.from(document.querySelectorAll('#probivTable input.cbprob'));
                for (const cb of all) {
                    const isTarget = String(cb.value) === String(rid);
                    cb.checked = isTarget;
                    if (isTarget) {
                        cb.setAttribute('checked', 'checked');
                    } else {
                        cb.removeAttribute('checked');
                    }
                }
                return all.filter((cb) => cb.checked).map((cb) => String(cb.value));
            }""",
            record_id,
        )
        if selected_ids != [record_id]:
            raise IntimCityError(
                "Не удалось изолировать целевую запись в таблице проверок. "
                "Операция остановлена во избежание изменения чужих записей."
            )

    async def _apply_status_once_locked(
        self,
        check_type: CheckType,
        query_value: str,
        record_id: str,
        status: RecordStatus,
        clean_comment: str,
        searchn_url: str | None,
    ) -> tuple[CheckReport | None, str]:
        page = await self._ensure_browser_locked()
        await self._open_target_page_locked(page)

        if await self._has_manual_challenge(page):
            raise ManualVerificationRequiredError(
                "Сайт запросил CAPTCHA или дополнительное подтверждение."
            )

        if await self._is_login_required(page):
            await self._perform_login_locked(page)

        # Strict target verification before any write operation
        rows = await self._read_probiv_table_rows_locked(page)
        target_row = next((r for r in rows if r["id"] == record_id), None)
        if target_row is None:
            target_norm = normalize_contact_for_match(check_type, query_value)
            matches = [
                row
                for row in rows
                if row.get("dataType") == check_type.site_data_type
                and target_norm
                and target_norm in _row_contact_norms(check_type, row)
            ]
            if len(matches) == 1:
                target_row = matches[0]
                record_id = str(target_row["id"])
            else:
                raise RecordNotInUnmarkedError(
                    "Эта проверка уже не числится среди неотвеченных."
                )

        if target_row.get("dataType") != check_type.site_data_type:
            raise IntimCityError(
                "Тип целевой записи на сайте не совпадает с типом проверки. Операция остановлена."
            )

        target_norm = normalize_contact_for_match(check_type, query_value)
        row_norm = normalize_contact_for_match(check_type, target_row.get("contactText", ""))
        row_href = target_row.get("href") or ""
        href_norm = ""
        if row_href:
            qs = parse_qs(urlparse(row_href).query)
            if check_type == CheckType.PHONE and "tel" in qs:
                href_norm = normalize_contact_for_match(check_type, qs["tel"][0])
            elif check_type == CheckType.TELEGRAM and "telegram_userid" in qs:
                href_norm = normalize_contact_for_match(check_type, qs["telegram_userid"][0])

        if target_norm not in {row_norm, href_norm}:
            raise IntimCityError(
                "Контакт целевой записи на сайте не совпадает с проверяемым идентификатором. "
                "Операция остановлена."
            )

        verify_url = row_href or searchn_url

        # Step 1: Save comment ('Пометка') via native IntimCity AJAX endpoint before status submit
        if clean_comment:
            await self._save_pometka_locked(page, record_id, clean_comment)

        # Step 2: Select strictly the verified target record and submit status
        await self._select_only_target_checkbox_locked(page, record_id)

        unexpected_alerts: list[str] = []

        async def _on_status_dialog(dialog: Dialog) -> None:
            msg = dialog.message or ""
            if dialog.type == "confirm" and status.confirm_marker in msg.upper():
                await dialog.accept()
            else:
                unexpected_alerts.append(msg)
                await dialog.dismiss()

        status_btn = page.locator(status.site_button_selector).first
        await status_btn.wait_for(state="visible")

        page.on("dialog", _on_status_dialog)
        try:
            async with page.expect_navigation(
                wait_until="domcontentloaded",
                timeout=self._settings.request_timeout_ms,
            ):
                await status_btn.click()
        finally:
            page.remove_listener("dialog", _on_status_dialog)

        if unexpected_alerts:
            raise IntimCityError(
                f"Изменение статуса отклонено: {unexpected_alerts[0]}"
            )

        await self._wait_for_meta_refresh(page)
        if await self._has_manual_challenge(page):
            raise ManualVerificationRequiredError(
                "Во время сохранения статуса сайт запросил CAPTCHA или ручное подтверждение."
            )
        if await self._is_login_required(page):
            raise IntimCityAuthError(
                "Сессия истекла при попытке сохранения статуса."
            )

        # Step 2b: For 'Геморы', complete the native /blacklist/addn?idprob={record_id} form
        if status == RecordStatus.GEMOR:
            if "/blacklist/addn" not in urlparse(page.url).path:
                raise IntimCityError(
                    "Не удалось открыть форму для статуса «Геморы»."
                )

            form_idprob = await page.locator("#addgemor input#idprob").first.input_value()
            if str(form_idprob).strip() != str(record_id):
                raise IntimCityError(
                    "Идентификатор записи в форме добавления гемора не совпадает с целевым. "
                    "Операция остановлена."
                )

            await page.locator("#addgemor textarea#txt").first.fill(clean_comment)
            await page.locator(f"#addgemor {DEFAULT_GEMOR_TYPE_RADIO}").first.check()

            try:
                async with page.expect_navigation(
                    wait_until="domcontentloaded",
                    timeout=self._settings.request_timeout_ms,
                ):
                    await page.locator("#submitBtnAddGemor").first.click()
            except PlaywrightTimeoutError:
                val_errors: list[str] = await page.evaluate(
                    """() => Array.from(document.querySelectorAll('#addgemor label.error'))
                        .filter((el) => el.offsetWidth || el.offsetHeight)
                        .map((el) => (el.innerText || '').trim())
                        .filter(Boolean)"""
                )
                if val_errors:
                    raise IntimCityError(
                        f"Форма отклонила отправку: {'; '.join(val_errors)}"
                    )
                raise

            await self._wait_for_meta_refresh(page)
            if await self._is_login_required(page):
                raise IntimCityAuthError("Сессия истекла при отправке формы.")

        # Step 3: Verify actual persistence on /blacklist/probiv (record must no longer be unmarked)
        await self._open_target_page_locked(page)
        if await self._is_login_required(page):
            await self._perform_login_locked(page)

        remaining_rows = await self._read_probiv_table_rows_locked(page)
        if any(r["id"] == record_id for r in remaining_rows):
            raise IntimCityError(
                "Не удалось подтвердить сохранение: "
                "запись осталась в списке неотмеченных проверок."
            )

        # Step 4: Read-only verification via signed searchn URL (nph=...) to refresh live stats
        updated_report: CheckReport | None = None
        if verify_url and "/blacklist/searchn" in verify_url and "nph=" in verify_url:
            full_verify_url = urljoin(self._settings.intimcity_url, verify_url)
            await page.goto(full_verify_url, wait_until="domcontentloaded")
            await self._wait_for_meta_refresh(page)
            if not await self._is_login_required(page) and not await self._has_manual_challenge(page):
                try:
                    payload = await self._wait_and_extract_searchn_payload(page)
                    updated_stats, updated_reviews = parse_check_result(payload)
                    updated_report = CheckReport(
                        check_type=check_type.value,
                        query=query_value,
                        stats=updated_stats,
                        reviews=updated_reviews,
                        record_id=None,
                        record_ambiguous=False,
                        searchn_url=full_verify_url,
                    )
                except (StatsDiscrepancyError, PlaywrightError):
                    logger.warning("Read-only post-save stats refresh skipped due to parse/load error.")

        note_parts = [f"✅ Статус сохранён: {status.label}"]
        if clean_comment:
            note_parts.append(f"💬 Комментарий: {clean_comment}")
        return updated_report, "\n".join(note_parts)


async def _cli_main(args: argparse.Namespace) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    settings = load_settings()

    if args.check_env:
        print(f"ENV file: {settings.session_dir.parent / '.env'}")
        print(f"INTIMCITY_URL: {settings.intimcity_url}")
        print(f"INTIMCITY_LOGIN задан: {'да' if bool(settings.intimcity_login) else 'нет'}")
        print(f"INTIMCITY_PASSWORD задан: {'да' if bool(settings.intimcity_password) else 'нет'}")
        print(f"BOT_TOKEN задан: {'да' if bool(settings.bot_token) else 'нет'}")
        print(f"ALLOWED_USER_IDS настроено: {len(settings.allowed_user_ids)}")
        return 0

    service = IntimCityService(settings, headless=not (args.headed or args.manual_login))
    try:
        if args.manual_login:
            print("Открываю браузер для ручной авторизации / прохождения CAPTCHA...")
            url, title = await service.manual_login_and_save()
            print("Авторизация IntimCity успешна")
            print(f"Открыта страница: {url} | Заголовок: {title}")
            return 0

        try:
            url, title = await service.ensure_authenticated()
        except ManualVerificationRequiredError as exc:
            print(f"Требуется ручное подтверждение: {exc}")
            print("Открываю окно браузера для ручного прохождения...")
            url, title = await service.manual_login_and_save()

        print("Авторизация IntimCity успешна")
        print(f"Открыта страница: {url} | Заголовок: {title}")

        if args.diagnose:
            snapshot = await service.diagnose_probiv_page()
            print("\n=== ПОДТВЕРЖДЁННЫЕ ФОРМЫ ПРОВЕРКИ ===")
            print(json.dumps(snapshot, ensure_ascii=False, indent=2))
        return 0
    except IntimCityError as exc:
        print(f"Ошибка IntimCity: {exc}", file=sys.stderr)
        return 1
    except ValueError as exc:
        print(f"Ошибка конфигурации: {exc}", file=sys.stderr)
        return 2
    finally:
        await service.close()


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Тест авторизации и диагностика селекторов IntimCity"
    )
    parser.add_argument(
        "--check-env",
        action="store_true",
        help="Проверить загрузку переменных .env без вывода секретов",
    )
    parser.add_argument(
        "--test-auth",
        action="store_true",
        help="Проверить авторизацию через Playwright и открытие страницы проверки",
    )
    parser.add_argument(
        "--diagnose",
        action="store_true",
        help="Выполнить авторизацию и вывести подтверждённые HTML-формы страницы проверки",
    )
    parser.add_argument(
        "--manual-login",
        action="store_true",
        help="Открыть браузер для ручного входа / CAPTCHA и сохранить сессию",
    )
    parser.add_argument(
        "--headed",
        action="store_true",
        help="Запустить браузер с видимым окном",
    )
    return parser.parse_args()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_cli_main(_parse_args())))
