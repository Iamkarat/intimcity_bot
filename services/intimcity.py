from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from playwright.async_api import (
    Browser,
    BrowserContext,
    Dialog,
    Error as PlaywrightError,
    Page,
    Playwright,
    Route,
    TimeoutError as PlaywrightTimeoutError,
    async_playwright,
)

# Support running both as `python -m services.intimcity` and `python services/intimcity.py`
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config import Settings, load_settings

logger = logging.getLogger(__name__)


class CheckType(StrEnum):
    PHONE = "phone"
    TELEGRAM = "telegram"
    MAMBA = "mamba"

    @property
    def label(self) -> str:
        return {
            CheckType.PHONE: "Телефон",
            CheckType.TELEGRAM: "Telegram ID",
            CheckType.MAMBA: "Мамба ID",
        }[self]


class IntimCityError(Exception):
    """Base error for IntimCity service failures."""


class IntimCityAuthError(IntimCityError):
    """Authentication failed or session could not be established."""


class IntimCityTimeoutError(IntimCityError):
    """Timed out waiting for the site or check result."""


class ManualVerificationRequiredError(IntimCityError):
    """Site requested CAPTCHA, 2FA, or another manual confirmation."""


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
    CheckType.MAMBA: FieldSelectors(
        form_selector="form#mamba_form",
        input_selector="form#mamba_form input#mamba",
        submit_selector='form#mamba_form input[type="submit"]',
    ),
}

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

# Static boilerplate blocks rendered after the actual check result on /blacklist/searchn
RESULT_STOP_MARKERS = (
    "Этот телефон на Яндексе",
    "Этот телефон в Гугле",
    "Пользуясь Пробивкой, вы соглашаетесь",
    "Перезванивайте клиентам:",
    "Вернуться в Пробивку",
)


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
        for selector in MODAL_DISMISS_SELECTORS:
            locator = page.locator(selector).first
            try:
                if await locator.is_visible(timeout=200):
                    await locator.click(timeout=1000)
            except PlaywrightError:
                continue

    async def _has_manual_challenge(self, page: Page) -> bool:
        url_lower = page.url.lower()
        if any(
            marker in url_lower
            for marker in ("captcha", "challenge", "auth.intimcity.cards")
        ):
            return True
        for selector in MANUAL_CHALLENGE_SELECTORS:
            try:
                if await page.locator(selector).first.is_visible(timeout=200):
                    return True
            except PlaywrightError:
                continue
        return False

    async def _is_login_required(self, page: Page) -> bool:
        url_lower = page.url.lower()
        if "auth.intim-city.lol" in url_lower or "auth=none" in url_lower:
            return True
        try:
            if await page.locator(ADMIN_LOGIN_USER).first.is_visible(timeout=400):
                return True
        except PlaywrightError:
            pass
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

    async def _open_target_page_locked(self, page: Page) -> None:
        await page.goto(self._settings.intimcity_url, wait_until="domcontentloaded")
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

        if not await login_input.is_visible(timeout=3000):
            raise IntimCityAuthError(
                "Форма входа в личный кабинет не найдена на странице."
            )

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
                "После отправки формы входа сайт запросил CAPTCHA или 2FA. "
                "Пройдите подтверждение вручную."
            )

        await self._open_target_page_locked(page)

        if await self._has_manual_challenge(page):
            raise ManualVerificationRequiredError(
                "Для доступа к странице проверки требуется ручное подтверждение (CAPTCHA/2FA)."
            )

        if await self._is_login_required(page):
            raise IntimCityAuthError(
                "Не удалось авторизоваться в IntimCity. Проверьте INTIMCITY_LOGIN и INTIMCITY_PASSWORD в .env."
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
                    "Превышено время ожидания ответа от сайта IntimCity."
                ) from exc
            except PlaywrightError as exc:
                logger.warning("Playwright connection error; restarting browser.")
                await self._close_browser_locked()
                raise IntimCityError(
                    "Ошибка соединения с сайтом IntimCity. Попробуйте повторить запрос."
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
                    const targetFormIds = ['phone_form', 'telegram_userid_form', 'mamba_form'];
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

    async def check(self, check_type: CheckType, query_value: str) -> str:
        """Execute a single check through the authenticated IntimCity interface."""
        field = CONFIRMED_CHECK_SELECTORS[check_type]

        async with self._lock:
            for attempt in range(2):
                try:
                    return await self._run_check_once_locked(
                        field=field,
                        query_value=query_value,
                    )
                except IntimCityAuthError:
                    if attempt == 1:
                        raise
                    logger.info("Retrying check after re-authentication.")
                except PlaywrightTimeoutError as exc:
                    raise IntimCityTimeoutError(
                        "Сайт IntimCity не ответил в установленный таймаут."
                    ) from exc
                except PlaywrightError as exc:
                    await self._close_browser_locked()
                    if attempt == 1:
                        raise IntimCityError(
                            "Потеряно соединение с браузером или сайтом IntimCity."
                        ) from exc
                    logger.warning("Recovering Playwright browser after error.")

        raise IntimCityError("Не удалось завершить проверку на сайте IntimCity.")

    async def _run_check_once_locked(
        self,
        field: FieldSelectors,
        query_value: str,
    ) -> str:
        page = await self._ensure_browser_locked()
        await self._open_target_page_locked(page)

        if await self._has_manual_challenge(page):
            raise ManualVerificationRequiredError(
                "Сайт запросил CAPTCHA или дополнительное подтверждение. "
                "Требуется ручное прохождение."
            )

        if await self._is_login_required(page):
            await self._perform_login_locked(page)

        input_loc = page.locator(field.input_selector).first
        submit_loc = page.locator(field.submit_selector).first

        await input_loc.wait_for(state="visible")
        await input_loc.fill("")
        await input_loc.fill(query_value)

        dialog_messages: list[str] = []

        async def _on_dialog(dialog: Dialog) -> None:
            dialog_messages.append(dialog.message)
            try:
                await dialog.dismiss()
            except PlaywrightError:
                pass

        page.on("dialog", _on_dialog)
        result_page: Page | None = None
        try:
            # All 3 confirmed forms submit to /blacklist/searchn with target="_blank"
            popup_task = asyncio.create_task(
                page.wait_for_event("popup", timeout=self._settings.request_timeout_ms)
            )
            try:
                await submit_loc.click()
                # If client-side validation raised alert(), avoid waiting for a popup that will never open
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
                    "Сессия IntimCity истекла во время выполнения запроса."
                )

            # Wait for the result section after the search forms / banner to render
            await result_page.wait_for_function(
                """(stopMarkers) => {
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
                        const text = (el.innerText || '').trim();
                        if (!text) continue;
                        if (stopMarkers.some((m) => text.includes(m))) break;
                        return true;
                    }
                    return false;
                }""",
                arg=list(RESULT_STOP_MARKERS),
                timeout=self._settings.request_timeout_ms,
            )

            extracted = await result_page.evaluate(
                """(stopMarkers) => {
                    const kids = Array.from(document.body.children);
                    const anchorIdx = kids.findIndex(
                        (el) => (el.classList && el.classList.contains('probiv_everyday'))
                            || el.id === 'car_form'
                    );
                    const tail = anchorIdx >= 0 ? kids.slice(anchorIdx + 1) : kids;
                    const blocks = [];
                    for (const el of tail) {
                        const tag = el.tagName.toLowerCase();
                        if (tag === 'script' || tag === 'style' || tag === 'br' || tag === 'form') continue;
                        if (el.id === 'UnbindList' || el.id === 'flashcontent' || el.id === 'oPersistDiv') continue;
                        const style = window.getComputedStyle(el);
                        if (style && style.display === 'none') continue;
                        const text = (el.innerText || '').trim();
                        if (!text) continue;
                        if (stopMarkers.some((m) => text.includes(m))) break;
                        blocks.push(text);
                    }
                    return blocks.join('\\n\\n');
                }""",
                list(RESULT_STOP_MARKERS),
            )
            result_text = self._normalize_result_text(extracted or "")
            if not result_text:
                raise IntimCityError(
                    "Сайт завершил запрос, но не вернул текст результата проверки."
                )
            return result_text
        finally:
            try:
                await result_page.close()
            except Exception:
                pass

    @staticmethod
    def _normalize_result_text(text: str) -> str:
        lines = [line.strip() for line in text.splitlines()]
        cleaned: list[str] = []
        for line in lines:
            if line:
                cleaned.append(line)
            elif cleaned and cleaned[-1] != "":
                cleaned.append("")
        return "\n".join(cleaned).strip()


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
