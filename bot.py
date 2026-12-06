from __future__ import annotations

import asyncio
import aiohttp
import contextlib
import html
import inspect
import json
import logging
import re
import secrets
import socket
import time
from collections import OrderedDict
from pathlib import Path
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    CallbackQuery,
    FSInputFile,
    LinkPreviewOptions,
    Message,
    TelegramObject,
)

from config import Settings, load_settings
from keyboards import (
    NEW_GUEST_MENU_BUTTON,
    SUBSCRIPTION_MENU_BUTTON,
    SUPPORT_MENU_BUTTON,
    WAITING_MENU_PREFIX,
    authorize_keyboard,
    bottom_menu_keyboard,
    comment_prompt_keyboard,
    confirm_status_keyboard,
    contact_keyboard,
    intro_keyboard,
    TARIFF_QUOTAS,
    TARIFF_TITLES,
    admin_link_keyboard,
    main_menu_keyboard,
    premium_amount_keyboard,
    result_keyboard,
    role_keyboard,
    entry_post_keyboard,
    support_link_keyboard,
    tariff_keyboard,
    tariff_offer_text,
)
from services.access_repository import (
    AccessRepository,
    ActivationResult,
    UserAccess,
    WaitingItem,
)
from services.intimcity import (
    MAX_COMMENT_LENGTH,
    CheckType,
    IntimCityAuthError,
    IntimCityError,
    IntimCityService,
    IntimCityTimeoutError,
    ManualVerificationRequiredError,
    RecordNotInUnmarkedError,
    RecordStatus,
    sanitize_site_comment,
)
from services.custom_emoji import load_custom_emoji_ids
from services.gpt_analysis import GPTAnalyzer
from services.google_sheets import GoogleSheetsCRM
from services.parser import (
    CheckReport,
    CheckStats,
    DateCheckEntry,
    ModelReview,
    TELEGRAM_MAX_MESSAGE_LEN,
    format_check_report,
    split_telegram_messages,
)
from services.void_lookup import VoidLookup, close_http as close_void_http
from states import CheckStates, OnboardingStates

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
# Prevent third-party HTTP/aiogram logs from printing sensitive tokens or user data
logging.getLogger("aiogram.event").setLevel(logging.WARNING)
logger = logging.getLogger("intimcity_bot")
_WAITING_BLOCK_IDS: dict[int, int] = {}
_WAITING_PACK_IDS: dict[int, list[int]] = {}
NO_LINK_PREVIEW = LinkPreviewOptions(is_disabled=True)

WELCOME_TEXT = (
    "Здравствуйте! 👁️\n\n"
    "Добро пожаловать в PRESIDENT SCORE."
)

INTRO_TEXT = (
    "Добро пожаловать в <b>PRESIDENT SCORE</b>!\n\n"
    "Интеллектуальная система оценки рисков и анализа отзывов.\n\n"
    "<b>PRESIDENT FORUM</b> — закрытое тематическое комьюнити, "
    "обсуждения, обмен опытом и актуальная информация.\n\n"
    "<b>PRESIDENT SCHOOL</b> — образовательные материалы, практические "
    "рекомендации и основы личной безопасности.\n\n"
    "Чтобы начать пользоваться ботом, подпишитесь на PRESIDENT SCHOOL "
    "и нажмите «Проверить подписку»."
)

CONTACT_TEXT = (
    "Давайте познакомимся.\n\n"
    "Информация полностью конфиденциальна и используется только для "
    "авторизации и учёта подписки.\n\n"
    "Нажмите кнопку ниже, чтобы поделиться своим номером телефона."
)

MODEL_VIDEO_TEXT = (
    "Запишите короткий видеокружок, чтобы подтвердить, что заявка ваша. "
    "Покажите лицо целиком при хорошем освещении и отправьте кружок сюда."
)

MODEL_PAYMENT_TEXT = "Заявка с видеокружком отправлена на проверку."
ENTRY_POST_URL = "https://presidentmodel.io/nomer/"
ENTRY_POST_TEXT = (
    "Гость пишет в Telegram, а номера у вас ещё нет? "
    "Читай статью - как попросить его, чтобы проверить гостя в PRESIDENT SCORE.\n"
    f"{ENTRY_POST_URL}"
)

CONTACT_IMAGE_PATH = Path(__file__).resolve().parent / "assets" / "contact.jpg"
TARIFF_VIDEO_PATH = Path(__file__).resolve().parent / "assets" / "tariff.mp4"

MAX_ACTIVE_CONTEXTS = 50

# In-memory cache for Telegram welcome photo file_id keyed by (path, mtime_ns, size)
_WELCOME_PHOTO_CACHE: dict[tuple[str, int, int], str] = {}

router = Router()
_BACKGROUND_TASKS: set[asyncio.Task[Any]] = set()


def _spawn(coro: Awaitable[Any]) -> None:
    task = asyncio.create_task(coro)
    _BACKGROUND_TASKS.add(task)
    task.add_done_callback(_BACKGROUND_TASKS.discard)


@dataclass
class ActiveCheckContext:
    user_id: int
    chat_id: int
    result_message_id: int
    report: CheckReport
    before_ids: set[str] | None = None
    is_multipart: bool = False
    saved: bool = False
    saving: bool = False
    resolve_task: asyncio.Task[None] | None = None
    secondary_lookup_text: str | None = None
    analysis_text: str | None = None
    waiting_id: int | None = None
    displayed_text: str = ""
    displayed_parse_mode: str | None = None


class ActiveCheckStore:
    """Ephemeral in-memory store for active result buttons; never persisted to disk."""

    def __init__(self, max_size: int = MAX_ACTIVE_CONTEXTS) -> None:
        self._max_size = max_size
        self._items: OrderedDict[str, ActiveCheckContext] = OrderedDict()

    def put(self, ctx: ActiveCheckContext) -> str:
        token = secrets.token_hex(6)
        self._items[token] = ctx
        self._items.move_to_end(token)
        while len(self._items) > self._max_size:
            self._items.popitem(last=False)
        return token

    def get(self, token: str) -> ActiveCheckContext | None:
        return self._items.get(token)

    def keep(self, token: str, ctx: ActiveCheckContext) -> None:
        self._items[token] = ctx
        self._items.move_to_end(token)

    def remove(self, token: str) -> None:
        self._items.pop(token, None)


@dataclass
class PremiumAsk:
    user_id: int
    query: str
    username: str


class PremiumAskStore:
    """Holds the guest contact until the amount buttons are pressed."""

    def __init__(self) -> None:
        self._items: dict[str, PremiumAsk] = {}

    def put(self, token: str, ask: PremiumAsk) -> None:
        self._items[token] = ask

    def pop(self, token: str) -> PremiumAsk | None:
        return self._items.pop(token, None)


PREMIUM_AMOUNTS = {
    "a": "от 1 до 30 тыс.",
    "b": "от 30 до 70 тыс.",
    "c": "от 70 до 100 тыс.",
}

RECOVERY_MESSAGE = (
    "Доступны все источники для анализа ✅\n"
    "\n"
    "Возвращайся снова в работу 🫡"
)


class SourceRecoveryWatch:
    """One bot-wide probe after a check-site outage. One notice per chat."""

    def __init__(
        self,
        search_ready: Callable[[], Awaitable[bool]],
        secondary_ready: Callable[[], Awaitable[bool]],
        send: Callable[[int, str], Awaitable[None]],
        *,
        interval_sec: float = 120,
        sleep: Callable[[float], Awaitable[None]] | None = None,
    ) -> None:
        self._search_ready = search_ready
        self._secondary_ready = secondary_ready
        self._send = send
        self._interval = interval_sec
        self._sleep = sleep or asyncio.sleep
        self._pending: set[int] = set()
        self._task: asyncio.Task[None] | None = None
        self._lock = asyncio.Lock()

    def pending_chats(self) -> set[int]:
        return set(self._pending)

    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    async def note_outage(self, chat_id: int) -> None:
        async with self._lock:
            self._pending.add(chat_id)
            if self._task is None or self._task.done():
                self._task = asyncio.create_task(self._loop())

    def stop(self) -> None:
        task = self._task
        if task is not None and not task.done():
            task.cancel()

    async def note_restored(self) -> None:
        await self._finish()

    async def _loop(self) -> None:
        try:
            while True:
                await self._sleep(self._interval)
                async with self._lock:
                    if not self._pending:
                        return
                if await self._both_ready():
                    await self._finish()
                    return
        except asyncio.CancelledError:
            return

    async def _both_ready(self) -> bool:
        try:
            search_ok = await self._search_ready()
        except Exception:
            logger.warning("Search recovery probe failed.")
            return False
        if not search_ok:
            return False
        try:
            return bool(await self._secondary_ready())
        except Exception:
            logger.warning("Second source recovery probe failed.")
            return False

    async def _finish(self) -> None:
        async with self._lock:
            if not self._pending:
                return
            chats = list(self._pending)
            self._pending.clear()
            task = self._task
            self._task = None
        if task is not None and task is not asyncio.current_task() and not task.done():
            task.cancel()
        for chat_id in chats:
            try:
                await self._send(chat_id, RECOVERY_MESSAGE)
            except Exception:
                logger.warning("Recovery notice failed for chat %s.", chat_id)

WAITING_SAVED_ALERT = (
    "Контакт в листе ожидания. Отметьте статус в течение 3 часов, "
    "иначе новые проверки остановятся."
)
WAITING_BLOCK_TEXT = (
    "Мы не сможем продолжить, пока вы не поставите кнопку под ответом.\n\n"
    "Отметьте «Не были», «Проходящие» или «Геморы» по контактам выше. "
    "После этого можно снова проверять."
)


def dump_report(report: CheckReport) -> str:
    return json.dumps(
        {
            "check_type": report.check_type,
            "query": report.query,
            "stats": {
                "total": report.stats.total,
                "not_visited": report.stats.not_visited,
                "passed": report.stats.passed,
                "unmarked": report.stats.unmarked,
                "gemor": report.stats.gemor,
                "virt": report.stats.virt,
                "history": [
                    {
                        "date": item.date,
                        "not_visited": item.not_visited,
                        "passed": item.passed,
                        "unmarked": item.unmarked,
                        "gemor": item.gemor,
                        "virt": item.virt,
                    }
                    for item in report.stats.history
                ],
            },
            "reviews": [
                {"date": rev.date, "category": rev.category, "text": rev.text}
                for rev in report.reviews
            ],
            "record_id": report.record_id,
            "record_ambiguous": report.record_ambiguous,
            "searchn_url": report.searchn_url,
        },
        ensure_ascii=False,
    )


def load_report(payload: str) -> CheckReport:
    data = json.loads(payload)
    stats_raw = data.get("stats") if isinstance(data, dict) else {}
    stats_raw = stats_raw if isinstance(stats_raw, dict) else {}
    history = tuple(
        DateCheckEntry(
            date=str(item.get("date") or ""),
            not_visited=int(item.get("not_visited") or 0),
            passed=int(item.get("passed") or 0),
            unmarked=int(item.get("unmarked") or 0),
            gemor=int(item.get("gemor") or 0),
            virt=int(item.get("virt") or 0),
        )
        for item in stats_raw.get("history") or []
        if isinstance(item, dict)
    )
    reviews = [
        ModelReview(
            date=str(item.get("date") or ""),
            category=str(item.get("category") or ""),
            text=str(item.get("text") or ""),
        )
        for item in (data.get("reviews") if isinstance(data, dict) else []) or []
        if isinstance(item, dict)
    ]
    record_id = data.get("record_id") if isinstance(data, dict) else None
    searchn_url = data.get("searchn_url") if isinstance(data, dict) else None
    return CheckReport(
        check_type=str(data.get("check_type") or "phone") if isinstance(data, dict) else "phone",
        query=str(data.get("query") or "") if isinstance(data, dict) else "",
        stats=CheckStats(
            total=int(stats_raw.get("total") or 0),
            not_visited=int(stats_raw.get("not_visited") or 0),
            passed=int(stats_raw.get("passed") or 0),
            unmarked=int(stats_raw.get("unmarked") or 0),
            gemor=int(stats_raw.get("gemor") or 0),
            virt=int(stats_raw.get("virt") or 0),
            history=history,
        ),
        reviews=reviews,
        record_id=str(record_id) if record_id else None,
        record_ambiguous=bool(data.get("record_ambiguous")) if isinstance(data, dict) else False,
        searchn_url=str(searchn_url) if searchn_url else None,
    )


def _archive_waiting(
    access_repository: AccessRepository,
    ctx: ActiveCheckContext,
) -> int:
    item_id = access_repository.add_waiting_item(
        telegram_id=ctx.user_id,
        chat_id=ctx.chat_id,
        message_text=ctx.displayed_text,
        report_json=dump_report(ctx.report),
        parse_mode=ctx.displayed_parse_mode or "",
    )
    ctx.waiting_id = item_id
    return item_id


def _message_blob(message: Message) -> str:
    parts: list[str] = []
    for value in (
        getattr(message, "html_text", None),
        getattr(message, "text", None),
        getattr(message, "caption", None),
    ):
        if isinstance(value, str) and value.strip():
            parts.append(value.strip())
    return "\n".join(parts)


def _waiting_item_for_message(
    items: list[WaitingItem],
    message: Message | None,
) -> WaitingItem | None:
    if not items:
        return None
    blob = _message_blob(message) if message is not None else ""
    blob_digits = re.sub(r"\D", "", blob)
    scored: list[tuple[int, WaitingItem]] = []
    for item in items:
        score = 0
        stored = (item.message_text or "").strip()
        if stored and blob:
            if stored == blob or stored in blob or blob in stored:
                score += 100
        try:
            query_digits = re.sub(r"\D", "", load_report(item.report_json).query)
        except (ValueError, TypeError):
            query_digits = ""
        if query_digits and query_digits in blob_digits:
            score += 20
        if score:
            scored.append((score, item))
    if not scored:
        return None
    best = max(score for score, _ in scored)
    winners = [item for score, item in scored if score == best]
    if len(winners) == 1:
        return winners[0]
    return max(winners, key=lambda item: item.id)


def _revive_waiting_context(
    callback: CallbackQuery,
    access_repository: AccessRepository,
    active_checks: ActiveCheckStore,
    token: str,
) -> ActiveCheckContext | None:
    """Bind an old result button back to the waiting row after a restart."""
    items = access_repository.open_waiting_items(callback.from_user.id)
    item = _waiting_item_for_message(items, callback.message)
    if item is None:
        return None
    try:
        report = load_report(item.report_json)
    except (ValueError, TypeError):
        return None
    message_id = callback.message.message_id if callback.message else 0
    ctx = ActiveCheckContext(
        user_id=item.telegram_id,
        chat_id=item.chat_id,
        result_message_id=message_id if isinstance(message_id, int) else 0,
        report=report,
        waiting_id=item.id,
        displayed_text=item.message_text,
        displayed_parse_mode=item.parse_mode or None,
    )
    active_checks.keep(token, ctx)
    return ctx


def _open_waiting_count(access_repository: AccessRepository, user_id: int) -> int:
    if not user_id:
        return 0
    return len(access_repository.open_waiting_items(user_id))


def format_money(amount: float) -> str:
    negative = amount < 0
    rounded = round(abs(amount) + 1e-9, 2)
    if abs(rounded - round(rounded)) < 0.001:
        body = f"{int(round(rounded)):,}".replace(",", " ")
    else:
        whole, frac = f"{rounded:.2f}".split(".")
        body = f"{int(whole):,}".replace(",", " ") + "," + frac
    return f"-{body} $" if negative else f"{body} $"


def format_tariff_block(
    access: UserAccess | None,
    *,
    unlimited: bool = False,
    remaining: int | None = None,
) -> str:
    """Tariff and remaining requests. Old access keeps its own quota."""
    if access is None or (unlimited and not access.plan):
        if unlimited:
            return "Тариф: без лимита\nОсталось запросов: без лимита"
        return "Тариф: нет\nОсталось запросов: 0"
    if access.plan in TARIFF_TITLES:
        title = TARIFF_TITLES[access.plan]
        left = access.quota_remaining if remaining is None else remaining
        return f"Тариф: {title}\nОсталось запросов: {left} из {access.quota_total}"
    if access.quota_remaining is None:
        return "Тариф: без лимита\nОсталось запросов: без лимита"
    left = access.quota_remaining if remaining is None else remaining
    return (
        "Тариф: действующий доступ\n"
        f"Осталось запросов: {left} из {access.quota_total}"
    )


def format_subscription_status(
    access: UserAccess | None,
    *,
    unlimited: bool = False,
) -> str:
    balance = 0.0 if access is None else access.revenue
    return (
        "💳 Статус подписки\n"
        "\n"
        f"{format_tariff_block(access, unlimited=unlimited)}\n"
        f"Баланс: {format_money(balance)}"
    )


def _activation_notice(result: ActivationResult) -> str:
    title = TARIFF_TITLES.get(result.plan)
    if title and result.shared:
        return f"Ключ активирован: {title}. Общий лимит {result.quota} запросов."
    if title:
        return f"Ключ активирован: {title}, {result.quota} запросов."
    return f"Ключ активирован: 30 дней, {result.quota} запросов."


def _menu_access(
    access_repository: AccessRepository,
    user_id: int,
) -> UserAccess | None:
    shown = access_repository.billing_account(user_id)
    if shown is None:
        return None
    if shown.plan or shown.status in {"paid", "legacy"} or shown.billing_owner_id:
        return shown
    return None


async def _answer_tariff_required(
    message: Message,
    access_repository: AccessRepository,
    settings: Settings,
    user_id: int,
) -> None:
    access = access_repository.get_user(user_id)
    role = "agency" if access is not None and access.role == "agency" else "model"
    await message.answer(
        "Доступ закончился или исчерпан лимит запросов. Выберите тариф.",
        reply_markup=tariff_keyboard(role, user_id, settings.admin_contact_url),
    )


_SERVICE_IDS: dict[int, list[int]] = {}
_MENU_CARRIER: dict[int, int] = {}


def _remember_service(chat_id: int, message_id: Any) -> None:
    if not isinstance(message_id, int):
        return
    bucket = _SERVICE_IDS.setdefault(chat_id, [])
    if message_id not in bucket:
        bucket.append(message_id)


_MENU_REPOSITORY: list[AccessRepository] = []


async def _restore_menu(bot: Bot, chat_id: int) -> None:
    """Telegram hides the bottom menu when the message that carried it is deleted."""
    count = (
        _open_waiting_count(_MENU_REPOSITORY[0], chat_id) if _MENU_REPOSITORY else 0
    )
    previous = _MENU_CARRIER.get(chat_id)
    for carrier in ("\u2060", "·"):
        try:
            sent = await bot.send_message(
                chat_id, carrier, reply_markup=bottom_menu_keyboard(count)
            )
        except TelegramBadRequest:
            continue
        except Exception:
            return
        new_id = getattr(sent, "message_id", None)
        if isinstance(new_id, int):
            _MENU_CARRIER[chat_id] = new_id
            if previous is not None and previous != new_id:
                await _delete_chat_message(bot, chat_id, previous)
        return


async def _clear_service_messages(bot: Bot, chat_id: int) -> None:
    """Drop menu replies and other dialog lines. Report cards are not in this list."""
    message_ids = _SERVICE_IDS.pop(chat_id, [])
    for message_id in message_ids:
        await _delete_chat_message(bot, chat_id, message_id)
    if message_ids:
        await _restore_menu(bot, chat_id)


async def _drop_later(bot: Bot, chat_id: int, message_id: int, delay: float = 6) -> None:
    await asyncio.sleep(delay)
    await _delete_chat_message(bot, chat_id, message_id)
    await _restore_menu(bot, chat_id)


async def _publish_bottom_menu(target: Message, waiting_count: int) -> None:
    """Refresh the bottom menu and remove the previous invisible carrier."""
    menu = bottom_menu_keyboard(waiting_count)
    chat_id = getattr(getattr(target, "chat", None), "id", None)
    bot = getattr(target, "bot", None)
    previous = _MENU_CARRIER.get(chat_id) if isinstance(chat_id, int) else None
    for carrier in ("\u2060", "·"):
        try:
            sent = await target.answer(carrier, reply_markup=menu)
        except TelegramBadRequest:
            continue
        new_id = getattr(sent, "message_id", None)
        if isinstance(chat_id, int) and isinstance(new_id, int):
            _MENU_CARRIER[chat_id] = new_id
            if previous is not None and previous != new_id and bot is not None:
                await _delete_chat_message(bot, chat_id, previous)
        return


async def _await_if_needed(outcome: Any) -> None:
    if inspect.isawaitable(outcome):
        await outcome


async def _delete_chat_message(bot: Bot, chat_id: int, message_id: int) -> None:
    try:
        await _await_if_needed(bot.delete_message(chat_id, message_id))
    except TelegramBadRequest:
        return


async def _delete_message(message: Message | None) -> None:
    if message is None:
        return
    try:
        await _await_if_needed(message.delete())
    except TelegramBadRequest:
        return


def _remember_pack_message(chat_id: int, message_id: Any) -> None:
    if not isinstance(message_id, int):
        return
    bucket = _WAITING_PACK_IDS.setdefault(chat_id, [])
    if message_id not in bucket:
        bucket.append(message_id)


async def _delete_waiting_block(bot: Bot, chat_id: int) -> None:
    message_ids = list(_WAITING_PACK_IDS.pop(chat_id, []))
    block_id = _WAITING_BLOCK_IDS.pop(chat_id, None)
    if block_id is not None and block_id not in message_ids:
        message_ids.append(block_id)
    for message_id in message_ids:
        await _delete_chat_message(bot, chat_id, message_id)
    if block_id is not None:
        await _restore_menu(bot, chat_id)


async def _sync_bottom_menu(
    target: Message,
    access_repository: AccessRepository,
    user_id: int,
) -> None:
    """Refresh the waiting-list counter without leaving an extra chat bubble."""
    await _publish_bottom_menu(
        target,
        _open_waiting_count(access_repository, user_id),
    )


async def _send_waiting_pack(
    bot: Bot,
    items: list[WaitingItem],
    active_checks: ActiveCheckStore,
    *,
    include_block: bool = True,
) -> None:
    if not items:
        return
    chat_id = items[0].chat_id
    for item in items:
        report = load_report(item.report_json)
        ctx = ActiveCheckContext(
            user_id=item.telegram_id,
            chat_id=item.chat_id,
            result_message_id=0,
            report=report,
            waiting_id=item.id,
            displayed_text=item.message_text,
            displayed_parse_mode=item.parse_mode or None,
        )
        token = active_checks.put(ctx)
        markup = result_keyboard(report.check_type, token=token, can_mark=True)
        chunks = split_telegram_messages(item.message_text, max_len=TELEGRAM_MAX_MESSAGE_LEN)
        last = None
        for index, chunk in enumerate(chunks):
            last = await bot.send_message(
                chat_id,
                chunk,
                reply_markup=markup if index == len(chunks) - 1 else None,
                parse_mode=item.parse_mode or None,
                link_preview_options=NO_LINK_PREVIEW,
            )
            if last is not None:
                _remember_pack_message(chat_id, getattr(last, "message_id", None))
        if last is not None and isinstance(getattr(last, "message_id", None), int):
            ctx.result_message_id = last.message_id
    if include_block:
        sent = await bot.send_message(
            chat_id,
            WAITING_BLOCK_TEXT,
            reply_markup=bottom_menu_keyboard(len(items)),
        )
        if sent is not None and isinstance(getattr(sent, "message_id", None), int):
            _WAITING_BLOCK_IDS[chat_id] = sent.message_id


async def _stop_for_waiting_list(
    bot: Bot,
    user_id: int,
    access_repository: AccessRepository,
    active_checks: ActiveCheckStore,
) -> bool:
    items = access_repository.waiting_blocks(user_id)
    if not items:
        return False
    await _send_waiting_pack(bot, items, active_checks)
    return True


async def dispatch_waiting_reminders(
    bot: Bot,
    access_repository: AccessRepository,
    active_checks: ActiveCheckStore,
) -> int:
    due_ids_by_user: dict[int, list[int]] = {}
    for item in access_repository.due_unreminded_waiting_items():
        due_ids_by_user.setdefault(item.telegram_id, []).append(item.id)
    sent = 0
    for user_id, due_ids in due_ids_by_user.items():
        pack = access_repository.open_waiting_items(user_id)
        if not pack:
            continue
        try:
            await _send_waiting_pack(bot, pack, active_checks)
        except Exception:
            logger.warning("Waiting-list reminder failed for user %s.", user_id)
            continue
        access_repository.mark_waiting_reminded(due_ids)
        sent += 1
    return sent


class AllowedUsersMiddleware(BaseMiddleware):
    """Allows admins, active subscribers and the onboarding flow."""

    def __init__(
        self,
        allowed_user_ids: frozenset[int],
        access_repository: AccessRepository,
        settings: Settings,
    ) -> None:
        self._allowed_user_ids = allowed_user_ids
        self._access_repository = access_repository
        self._settings = settings
        self._membership_cache: dict[int, tuple[float, bool]] = {}

    async def _is_channel_member(self, bot: Bot, user_id: int) -> bool:
        loop = asyncio.get_running_loop()
        now = loop.time()
        cached = self._membership_cache.get(user_id)
        if cached and now - cached[0] < 300:
            return cached[1]
        try:
            member = await bot.get_chat_member(
                chat_id=self._settings.required_channel_id,
                user_id=user_id,
            )
            status = str(member.status)
            allowed = status in {"member", "administrator", "creator"}
        except Exception as exc:
            logger.warning("Channel membership check failed (%s).", type(exc).__name__)
            allowed = False
        self._membership_cache[user_id] = (now, allowed)
        return allowed

    def invalidate_membership(self, user_id: int) -> None:
        self._membership_cache.pop(user_id, None)

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        user = data.get("event_from_user")
        if user is None:
            return None
        self._access_repository.touch_user(user.id, user.username)

        if user.id in self._allowed_user_ids:
            return await handler(event, data)

        access = self._access_repository.get_user(user.id)
        if access and access.is_active:
            if access.status == "legacy":
                return await handler(event, data)
            bot = data.get("bot")
            if isinstance(bot, Bot) and await self._is_channel_member(bot, user.id):
                if not access.role:
                    if isinstance(event, CallbackQuery) and (
                        event.data or ""
                    ).startswith("access:"):
                        return await handler(event, data)
                    if isinstance(event, Message):
                        state = data.get("state")
                        current_state = (
                            await state.get_state() if state is not None else None
                        )
                        if (event.text or "").strip() == "/start" or (
                            current_state
                            and current_state.startswith("OnboardingStates:")
                        ):
                            return await handler(event, data)
                        await event.answer(
                            "Сначала выберите, кто вы:",
                            reply_markup=role_keyboard(),
                        )
                        return None
                    if isinstance(event, CallbackQuery):
                        await event.answer(
                            "Сначала выберите тип аккаунта.",
                            show_alert=True,
                        )
                        if event.message:
                            await event.message.answer(
                                "Выберите, кто вы:",
                                reply_markup=role_keyboard(),
                            )
                        return None
                return await handler(event, data)
            if isinstance(event, CallbackQuery):
                await event.answer("Сначала подпишитесь на канал.", show_alert=True)
                if event.message:
                    await _send_intro(event.message, self._settings)
            elif isinstance(event, Message):
                await _send_intro(event, self._settings)
            return None

        if isinstance(event, CallbackQuery):
            if (event.data or "").startswith("access:"):
                return await handler(event, data)
            await event.answer("Сначала завершите авторизацию.", show_alert=True)
            if event.message:
                await _send_intro(event.message, self._settings)
            return None

        if isinstance(event, Message):
            state = data.get("state")
            current_state = await state.get_state() if state is not None else None
            if (event.text or "").strip() == "/start" or (
                current_state and current_state.startswith("OnboardingStates:")
            ):
                return await handler(event, data)
            await _send_intro(event, self._settings)
            return None

        return None


def validate_phone(raw: str) -> str | None:
    text = raw.strip()
    if not text:
        return None
    if not re.fullmatch(r"[\d\s+\-().]+", text):
        return None
    has_plus = text.startswith("+")
    digits = re.sub(r"\D", "", text)
    if not (10 <= len(digits) <= 15):
        return None
    if len(digits) == 11 and digits.startswith("8"):
        return f"+7{digits[1:]}"
    if len(digits) == 11 and digits.startswith("7"):
        return f"+{digits}"
    if len(digits) == 10 and not has_plus:
        return f"+7{digits}"
    return f"+{digits}" if has_plus else digits


_USERNAME_RE = re.compile(
    r"(?:@|(?:https?://)?(?:www\.)?t(?:elegram)?\.me/)?([A-Za-z][A-Za-z0-9_]{3,31})/?",
    re.IGNORECASE,
)


def validate_username(raw: str) -> str | None:
    match = _USERNAME_RE.fullmatch(raw.strip())
    return match.group(1) if match else None


def validate_telegram_id(raw: str) -> str | None:
    text = raw.strip()
    if re.fullmatch(r"\d{5,15}", text) and int(text) > 0:
        return text
    return None


_SOURCE_NAME_RE = re.compile(r"intim\s*city", re.IGNORECASE)


def hide_source_name(text: str) -> str:
    """Drop the external check-site brand from any text shown to a user."""
    cleaned = _SOURCE_NAME_RE.sub("", text)
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    cleaned = re.sub(r" +([.,:;!?])", r"\1", cleaned)
    return cleaned


def format_error_response(error_text: str) -> str:
    return f"⚠️ Ошибка проверки\n\n{hide_source_name(error_text)}"


def _check_dedupe_key(message: Message) -> str | None:
    message_id = getattr(message, "message_id", None)
    chat_id = getattr(getattr(message, "chat", None), "id", None)
    if isinstance(message_id, int) and isinstance(chat_id, int):
        return f"{chat_id}:{message_id}"
    return None


def format_combined_report(
    intimcity_text: str,
    analysis_text: str | None = None,
) -> str:
    history = html.escape(hide_source_name(intimcity_text))
    if not analysis_text:
        return history
    return "\n\n".join((history, hide_source_name(analysis_text)))


_ASSEMBLY_FRAMES = (
    "⏳ Собираю ваш отчёт",
    "⏳ Собираю ваш отчёт.",
    "⏳ Собираю ваш отчёт..",
    "⏳ Собираю ваш отчёт...",
)


def _assembling_report(history: str, frame: str) -> str:
    return f"{html.escape(hide_source_name(history))}\n\n{frame}"


async def _pulse_assembly(status_msg: Message, history: str, stop: asyncio.Event) -> None:
    """Keep one waiting line above the ready part of the report until analysis arrives."""
    step = 0
    while not stop.is_set():
        text = _assembling_report(history, _ASSEMBLY_FRAMES[step % len(_ASSEMBLY_FRAMES)])
        if len(text) > 4000:
            return
        try:
            await status_msg.edit_text(
                text,
                parse_mode="HTML",
                link_preview_options=NO_LINK_PREVIEW,
            )
        except TelegramBadRequest:
            return
        step += 1
        try:
            await asyncio.wait_for(stop.wait(), timeout=1.2)
        except (TimeoutError, asyncio.TimeoutError):
            continue


def format_status_preview(status: RecordStatus, comment: str) -> str:
    status_line = (
        f"{status.label} (Лёгкий гемор — Другое)"
        if status == RecordStatus.GEMOR
        else status.label
    )
    comment_line = comment if comment else "без комментария"
    return (
        "📝 Предварительный просмотр\n\n"
        f"Статус: {status_line}\n"
        f"Комментарий: {comment_line}\n\n"
        "Сохранить изменения?"
    )


async def _send_branded_message(
    target: Message,
    settings: Settings,
    caption: str,
    reply_markup: Any,
    parse_mode: str | None = None,
    image_path: Path | None = None,
) -> None:
    image_path = settings.welcome_image_path if image_path is None else image_path
    if image_path.is_file():
        stat = image_path.stat()
        if stat.st_size > 0:
            cache_key = (str(image_path), stat.st_mtime_ns, stat.st_size)
            cached_file_id = _WELCOME_PHOTO_CACHE.get(cache_key)
            if cached_file_id:
                try:
                    await target.answer_photo(
                        photo=cached_file_id,
                        caption=caption,
                        reply_markup=reply_markup,
                        parse_mode=parse_mode,
                    )
                    return
                except TelegramBadRequest:
                    _WELCOME_PHOTO_CACHE.pop(cache_key, None)

            try:
                sent = await target.answer_photo(
                    photo=FSInputFile(image_path),
                    caption=caption,
                    reply_markup=reply_markup,
                    parse_mode=parse_mode,
                )
                if sent and getattr(sent, "photo", None):
                    _WELCOME_PHOTO_CACHE[cache_key] = sent.photo[-1].file_id
                return
            except (OSError, TelegramBadRequest):
                logger.warning("Welcome image could not be sent; falling back to text.")
    await target.answer(
        caption,
        reply_markup=reply_markup,
        parse_mode=parse_mode,
    )


async def _send_welcome(
    target: Message,
    settings: Settings,
    *,
    waiting_count: int = 0,
    access: UserAccess | None = None,
) -> None:
    caption = WELCOME_TEXT
    if access is not None:
        caption = f"{WELCOME_TEXT}\n\n{format_tariff_block(access)}"
    await _send_branded_message(
        target,
        settings,
        caption,
        None,
    )
    await _publish_bottom_menu(target, waiting_count)


async def _send_intro(target: Message, settings: Settings) -> None:
    await _send_branded_message(
        target,
        settings,
        INTRO_TEXT,
        intro_keyboard(settings.required_channel_url),
        parse_mode="HTML",
    )


_TARIFF_KEY_LABELS = {
    "PROMO": "Промо",
    "LITE": "Лайт",
    "PRO": "Про",
    "BUSINESS": "Бизнес",
}


def _plans_for_role(role: str) -> tuple[str, ...]:
    if role == "agency":
        return ("PROMO", "LITE", "PRO", "BUSINESS")
    return ("PROMO", "LITE", "PRO")


def _application_text(
    username: str,
    telegram_id: int,
    phone: str,
    keys: dict[str, str] | None = None,
) -> str:
    lines = [
        "💳 <b>Новая заявка PRESIDENT SCORE</b>",
        "",
        f"Telegram: @{html.escape(username or 'нет')}",
        f"Telegram ID: <code>{telegram_id}</code>",
        f"Телефон: <code>{html.escape(phone)}</code>",
        "",
    ]
    if not keys:
        lines.append("Пользователь выберет тариф и напишет вам.")
        return "\n".join(lines)
    lines.append("Ключи:")
    for plan in _TARIFF_KEY_LABELS:
        raw_key = keys.get(plan)
        if not raw_key:
            continue
        lines.append(
            f"{_TARIFF_KEY_LABELS[plan]}: <code>{html.escape(raw_key)}</code>"
        )
    return "\n".join(lines)


def _issue_tariff_keys(
    access_repository: AccessRepository,
    *,
    telegram_id: int,
    created_by: int,
    plans: tuple[str, ...],
) -> dict[str, str]:
    """One fresh key per tariff. Unused leftovers are replaced together."""
    access_repository.remove_unused_keys_for_user(telegram_id)
    issued: dict[str, str] = {}
    for plan in plans:
        for _ in range(5):
            candidate = f"PSC-{secrets.token_urlsafe(24)}"
            if access_repository.add_key(
                candidate,
                created_by=created_by,
                assigned_to=telegram_id,
                amount=0,
                duration_days=0,
                quota=TARIFF_QUOTAS[plan],
                plan=plan,
            ):
                issued[plan] = candidate
                break
    return issued


async def _publish_tariff_keys(
    bot: Bot,
    settings: Settings,
    access_repository: AccessRepository,
    telegram_id: int,
    plans: tuple[str, ...],
) -> None:
    user = access_repository.get_user(telegram_id)
    if user is None:
        return
    keys = _issue_tariff_keys(
        access_repository,
        telegram_id=telegram_id,
        created_by=telegram_id,
        plans=plans,
    )
    if len(keys) != len(plans):
        logger.warning("Could not issue every tariff key for %s.", telegram_id)
        return
    text = _application_text(user.username, telegram_id, user.phone, keys)
    anchors = access_repository.application_anchors_for(telegram_id)
    if not anchors:
        chats = (
            [settings.admin_notifications_chat_id]
            if settings.admin_notifications_chat_id
            else list(settings.allowed_user_ids)
        )
        anchors = [(chat_id, 0) for chat_id in chats]
    for chat_id, message_id in anchors:
        if message_id:
            try:
                await bot.edit_message_text(
                    text,
                    chat_id=chat_id,
                    message_id=message_id,
                    parse_mode="HTML",
                )
                continue
            except Exception:
                logger.warning("Could not write tariff keys into %s.", chat_id)
        try:
            await bot.send_message(
                chat_id,
                text,
                reply_to_message_id=message_id or None,
                parse_mode="HTML",
            )
        except Exception:
            logger.warning("Could not send tariff keys to %s.", chat_id)


def _issue_individual_key(
    access_repository: AccessRepository,
    *,
    telegram_id: int,
    created_by: int,
    amount: float = 50,
    days: int = 30,
    quota: int = 300,
    plan: str = "",
    pool_owner: int | None = None,
) -> str:
    access_repository.remove_unused_keys_for_user(telegram_id)
    for _ in range(5):
        candidate = f"PSC-{secrets.token_urlsafe(24)}"
        if access_repository.add_key(
            candidate,
            created_by=created_by,
            assigned_to=telegram_id,
            amount=amount,
            duration_days=days,
            quota=quota,
            plan=plan,
            pool_owner=pool_owner,
        ):
            return candidate
    return ""


async def _resolve_record_background(
    intimcity: IntimCityService,
    ctx: ActiveCheckContext,
    check_type: CheckType,
    query: str,
    before_ids: set[str],
    access_repository: AccessRepository | None = None,
) -> None:
    try:
        record_id, record_ambiguous, searchn_url = await intimcity.resolve_record_id(
            check_type=check_type,
            query_value=query,
            before_ids=before_ids,
        )
        ctx.report = CheckReport(
            check_type=ctx.report.check_type,
            query=ctx.report.query,
            stats=ctx.report.stats,
            reviews=ctx.report.reviews,
            record_id=record_id,
            record_ambiguous=record_ambiguous,
            searchn_url=searchn_url,
        )
        if ctx.waiting_id is not None and access_repository is not None:
            access_repository.update_waiting_report(ctx.waiting_id, dump_report(ctx.report))
    except Exception:
        logger.warning("Background record_id resolution failed.")


async def _execute_check(
    message: Message,
    state: FSMContext,
    intimcity: IntimCityService,
    active_checks: ActiveCheckStore,
    check_type: CheckType,
    query: str,
    secondary_lookup: VoidLookup | None = None,
    gpt_analyzer: GPTAnalyzer | None = None,
    access_repository: AccessRepository | None = None,
    recovery: SourceRecoveryWatch | None = None,
    charge: bool = False,
) -> None:
    started = time.perf_counter()
    sources_ms = 0
    gpt_ms = 0
    dedupe_key = _check_dedupe_key(message)
    user_id = message.from_user.id if message.from_user else 0
    if dedupe_key and access_repository is not None and user_id:
        if not access_repository.claim_check(user_id, dedupe_key):
            logger.info("check skipped: update already finished")
            return
    await state.clear()
    status_msg = await message.answer("⏳ Выполняю проверку, подождите...")
    if message.bot is not None and isinstance(getattr(message.chat, "id", None), int):
        await _clear_service_messages(message.bot, message.chat.id)

    lookup_text = None
    report: CheckReport | None = None
    before_ids: set[str] = set()
    city_error: str | None = None
    try:
        sources_started = time.perf_counter()
        if secondary_lookup is None:
            report, before_ids = await intimcity.check_fast(check_type, query)
        else:
            city_result, lookup_text = await asyncio.gather(
                intimcity.check_fast(check_type, query),
                secondary_lookup.check(query),
                return_exceptions=True,
            )
            if isinstance(lookup_text, asyncio.CancelledError):
                raise lookup_text
            if isinstance(lookup_text, Exception):
                lookup_text = "Второй источник сейчас недоступен."
            if isinstance(city_result, BaseException):
                if isinstance(city_result, asyncio.CancelledError):
                    raise city_result
                logger.warning(
                    "IntimCity unavailable for check: %s", type(city_result).__name__
                )
                city_error = str(city_result)
                report = None
                before_ids = set()
            else:
                report, before_ids = city_result
        sources_ms = int((time.perf_counter() - sources_started) * 1000)
    except (
        ManualVerificationRequiredError,
        IntimCityTimeoutError,
        IntimCityAuthError,
        IntimCityError,
    ) as exc:
        sources_ms = int((time.perf_counter() - sources_started) * 1000)
        logger.warning("IntimCity unavailable for check: %s", type(exc).__name__)
        city_error = str(exc)
        report = None
        before_ids = set()
    except Exception:
        sources_ms = int((time.perf_counter() - sources_started) * 1000)
        logger.exception("Unexpected error during check execution.")
        city_error = (
            "Произошла внутренняя ошибка при обращении к сервису. Попробуйте позже."
        )
        report = None
        before_ids = set()

    def _close_check() -> None:
        if dedupe_key and access_repository is not None and user_id:
            access_repository.finish_check(user_id, dedupe_key)
        logger.info(
            "check stages ms total=%d sources=%d gpt=%d",
            int((time.perf_counter() - started) * 1000),
            sources_ms,
            gpt_ms,
        )

    usable_void = bool(
        lookup_text
        and lookup_text
        not in {
            "Второй источник сейчас недоступен.",
            "API второго источника не настроен.",
        }
    )

    lite_plan = False
    if access_repository is not None and message.from_user:
        billing = access_repository.billing_account(message.from_user.id)
        lite_plan = billing is not None and billing.plan == "LITE"

    city_failed = report is None and city_error is not None
    if city_failed and recovery is not None:
        await recovery.note_outage(message.chat.id)

    if report is None and city_failed:
        report = CheckReport(
            check_type=check_type.value,
            query=query,
            stats=CheckStats(total=0, not_visited=0, passed=0, unmarked=0),
            reviews=[],
            history_available=False,
        )
        before_ids = set()
        formatted = format_check_report(report, mask_gemor_comments=lite_plan)
        if not usable_void:
            await status_msg.edit_text(
                formatted,
                reply_markup=result_keyboard(check_type.value, can_mark=False),
            )
            _close_check()
            return
    elif report is None:
        formatted = format_error_response(
            city_error
            or "Произошла внутренняя ошибка при обращении к сервису. Попробуйте позже."
        )
    else:
        formatted = format_check_report(report, mask_gemor_comments=lite_plan)

    analysis_text = None
    show_verdict = not lite_plan
    if lookup_text is not None and report is not None and gpt_analyzer is not None:
        assembly_stop = asyncio.Event()
        assembly_task = asyncio.create_task(
            _pulse_assembly(status_msg, formatted, assembly_stop)
        )
        gpt_started = time.perf_counter()
        try:
            analysis_text = await gpt_analyzer.analyze(
                report,
                format_check_report(report, for_display=False),
                lookup_text,
                show_verdict=show_verdict,
            )
        finally:
            assembly_stop.set()
            await assembly_task
        gpt_ms = int((time.perf_counter() - gpt_started) * 1000)
    if lookup_text is not None and report is not None:
        second_source = analysis_text
        if city_failed and not second_source and usable_void:
            second_source = lookup_text
        formatted = format_combined_report(formatted, second_source)
        parse_mode = "HTML"
    elif report is not None and city_error is None:
        parse_mode = None
        formatted = format_check_report(report, mask_gemor_comments=lite_plan)
    else:
        parse_mode = "HTML" if lookup_text is not None and analysis_text else None

    if (
        recovery is not None
        and report is not None
        and report.history_available
        and city_error is None
        and usable_void
    ):
        await recovery.note_restored()

    if report is None and lookup_text is None:
        await status_msg.edit_text(
            formatted, reply_markup=result_keyboard(check_type.value, can_mark=False)
        )
        _close_check()
        return

    if report is None:
        await status_msg.edit_text(
            formatted, reply_markup=result_keyboard(check_type.value, can_mark=False)
        )
        _close_check()
        return

    if access_repository is not None and message.from_user:
        payer = access_repository.billing_account(message.from_user.id)
        if payer is not None:
            left = payer.quota_remaining
            if charge and left is not None:
                left = max(0, left - 1)
            formatted = (
                f"{formatted}\n\n"
                f"{format_tariff_block(payer, remaining=left)}"
            )

    chunks = split_telegram_messages(formatted, max_len=TELEGRAM_MAX_MESSAGE_LEN)
    ctx = ActiveCheckContext(
        user_id=message.from_user.id if message.from_user else 0,
        chat_id=status_msg.chat.id,
        result_message_id=status_msg.message_id,
        report=report,
        before_ids=before_ids,
        is_multipart=len(chunks) > 1,
        secondary_lookup_text=lookup_text,
        analysis_text=analysis_text,
        displayed_text=formatted,
        displayed_parse_mode=parse_mode,
    )
    token = active_checks.put(ctx)
    if access_repository is not None and ctx.user_id:
        _archive_waiting(access_repository, ctx)
    markup = result_keyboard(check_type.value, token=token, can_mark=True)

    if len(chunks) == 1:
        try:
            await status_msg.edit_text(
                chunks[0],
                reply_markup=markup,
                parse_mode=parse_mode,
                link_preview_options=NO_LINK_PREVIEW,
            )
        except TelegramBadRequest as exc:
            if "not found" not in str(exc).lower():
                raise
            sent = await message.answer(
                chunks[0],
                reply_markup=markup,
                parse_mode=parse_mode,
                link_preview_options=NO_LINK_PREVIEW,
            )
            ctx.result_message_id = sent.message_id
    else:
        await status_msg.edit_text(
            chunks[0],
            parse_mode=parse_mode,
            link_preview_options=NO_LINK_PREVIEW,
        )
        last_msg = status_msg
        for idx_chunk, chunk in enumerate(chunks[1:], start=1):
            is_last = idx_chunk == len(chunks) - 1
            last_msg = await message.answer(
                chunk,
                reply_markup=markup if is_last else None,
                parse_mode=parse_mode,
                link_preview_options=NO_LINK_PREVIEW,
            )
        ctx.result_message_id = last_msg.message_id

    if charge and access_repository is not None and ctx.user_id:
        access_repository.consume_request(ctx.user_id)

    # Resolve record_id in background after user already received the result
    ctx.resolve_task = asyncio.create_task(
        _resolve_record_background(
            intimcity, ctx, check_type, query, before_ids, access_repository
        )
    )
    _close_check()


@router.message(CommandStart())
async def cmd_start(
    message: Message,
    state: FSMContext,
    settings: Settings,
    access_repository: AccessRepository,
) -> None:
    await state.clear()
    user_id = message.from_user.id if message.from_user else 0
    access = access_repository.get_user(user_id)
    if user_id in settings.allowed_user_ids or (
        access
        and access.role
        and (access.is_active or access.status == "paid" or bool(access.plan))
    ):
        await _send_welcome(
            message,
            settings,
            waiting_count=_open_waiting_count(access_repository, user_id),
            access=_menu_access(access_repository, user_id),
        )
    elif access and access.is_active:
        await message.answer(
            "Доступ активирован. Выберите, кто вы:",
            reply_markup=role_keyboard(),
        )
    else:
        await _send_intro(message, settings)


@router.callback_query(F.data == "access:check_subscription")
async def cb_check_subscription(
    callback: CallbackQuery,
    bot: Bot,
    settings: Settings,
    access_repository: AccessRepository,
) -> None:
    try:
        member = await bot.get_chat_member(
            chat_id=settings.required_channel_id,
            user_id=callback.from_user.id,
        )
        subscribed = str(member.status) in {"member", "administrator", "creator"}
    except Exception:
        logger.warning("Could not verify required channel membership.")
        subscribed = False
    if not subscribed:
        await callback.answer(
            "Подписка не найдена. Подпишитесь и попробуйте снова.",
            show_alert=True,
        )
        return
    access_repository.set_membership_verified(callback.from_user.id)
    await callback.answer("Подписка подтверждена.")
    if callback.message:
        await callback.message.answer(
            "Подписка подтверждена. Можно продолжить авторизацию.",
            reply_markup=authorize_keyboard(),
        )


@router.callback_query(F.data == "access:authorize")
async def cb_authorize(
    callback: CallbackQuery,
    state: FSMContext,
    settings: Settings,
    access_repository: AccessRepository,
) -> None:
    access = access_repository.get_user(callback.from_user.id)
    if not access or not access.membership_verified:
        await callback.answer("Сначала проверьте подписку.", show_alert=True)
        return
    await state.set_state(OnboardingStates.waiting_contact)
    await callback.answer()
    if callback.message:
        await _send_branded_message(
            callback.message,
            settings,
            CONTACT_TEXT,
            contact_keyboard(),
            image_path=CONTACT_IMAGE_PATH,
        )


@router.message(OnboardingStates.waiting_contact)
async def handle_onboarding_contact(
    message: Message,
    state: FSMContext,
    settings: Settings,
    access_repository: AccessRepository,
    crm: GoogleSheetsCRM | None = None,
) -> None:
    contact = message.contact
    if (
        contact is None
        or not message.from_user
        or contact.user_id != message.from_user.id
    ):
        await message.answer(
            "Нужно отправить именно свой контакт кнопкой ниже.",
            reply_markup=contact_keyboard(),
        )
        return
    phone = validate_phone(contact.phone_number)
    if not phone:
        await message.answer("Telegram передал некорректный номер. Попробуйте ещё раз.")
        return
    if not access_repository.set_contact(message.from_user.id, phone):
        await message.answer(
            "Этот номер уже привязан к другому аккаунту. "
            "Напишите администратору для проверки.",
            reply_markup=admin_link_keyboard(settings.admin_contact_url),
        )
        await state.clear()
        return
    notification_chats = (
        [settings.admin_notifications_chat_id]
        if settings.admin_notifications_chat_id
        else list(settings.allowed_user_ids)
    )
    anchors: list[tuple[int, int]] = []
    for chat_id in notification_chats:
        try:
            sent = await message.bot.send_message(
                chat_id,
                _application_text(
                    message.from_user.username or "",
                    message.from_user.id,
                    phone,
                ),
                parse_mode="HTML",
            )
        except Exception:
            logger.warning("Could not send payment application to %s.", chat_id)
            continue
        message_id = getattr(sent, "message_id", None)
        if isinstance(message_id, int):
            anchors.append((chat_id, message_id))
    access_repository.set_application_anchors(message.from_user.id, anchors)
    await state.clear()
    await message.answer(
        "Номер сохранён. Выберите, кто вы:",
        reply_markup=role_keyboard(),
    )
    if crm is not None:
        _spawn(crm.sync_pending(access_repository))


@router.callback_query(F.data == "access:enter_key")
async def cb_enter_key(callback: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(OnboardingStates.waiting_key)
    await callback.answer()
    if callback.message:
        await callback.message.answer(
            "Введите одноразовый ключ, полученный у администратора:"
        )


@router.message(OnboardingStates.waiting_key)
async def handle_access_key(
    message: Message,
    state: FSMContext,
    access_repository: AccessRepository,
    settings: Settings | None = None,
    crm: GoogleSheetsCRM | None = None,
) -> None:
    if not message.from_user:
        return
    result = access_repository.activate_key(
        message.from_user.id,
        message.text or "",
    )
    if not result.ok:
        await message.answer(f"{result.message}\nПроверьте ключ и отправьте снова.")
        return
    access = access_repository.get_user(message.from_user.id)
    role = access.role if access is not None else ""
    if role == "agency" and settings is not None:
        await message.answer(_activation_notice(result))
        await _finish_onboarding(
            message,
            state,
            settings,
            access_repository,
            crm,
            role="agency",
            website=access.website if access is not None else "",
            comment=access.comment if access is not None else "",
        )
        return
    if role == "model" and settings is not None:
        await _finish_onboarding(
            message,
            state,
            settings,
            access_repository,
            crm,
            role="model",
        )
        return
    await state.clear()
    await message.answer(
        f"{_activation_notice(result)}\n\n"
        "Теперь выберите, кто вы:",
        reply_markup=role_keyboard(),
    )


@router.callback_query(F.data == "access:role:model")
async def cb_role_model(
    callback: CallbackQuery,
    state: FSMContext,
    access_repository: AccessRepository,
) -> None:
    access_repository.set_role(callback.from_user.id, "model")
    await state.set_state(OnboardingStates.waiting_model_video)
    await callback.answer()
    if callback.message:
        await callback.message.answer(MODEL_VIDEO_TEXT)


@router.callback_query(F.data == "access:role:agency")
async def cb_role_agency(
    callback: CallbackQuery,
    state: FSMContext,
    settings: Settings,
    access_repository: AccessRepository,
) -> None:
    access_repository.set_role(callback.from_user.id, "agency")
    await state.set_state(OnboardingStates.waiting_agency_website)
    await callback.answer()
    if callback.message:
        await callback.message.answer(AGENCY_WEBSITE_PROMPT)


async def _send_agency_tariffs(
    message: Message,
    settings: Settings,
    access_repository: AccessRepository,
    telegram_id: int,
) -> None:
    await _publish_tariff_keys(
        message.bot,
        settings,
        access_repository,
        telegram_id,
        _plans_for_role("agency"),
    )
    await message.answer_video(
        FSInputFile(TARIFF_VIDEO_PATH),
        caption=tariff_offer_text("agency", telegram_id),
        reply_markup=tariff_keyboard(
            "agency",
            telegram_id,
            settings.admin_contact_url,
        ),
        parse_mode="HTML",
        supports_streaming=True,
        width=720,
        height=1280,
        duration=230,
    )


@router.message(OnboardingStates.waiting_model_video)
async def handle_model_video_note(
    message: Message,
    state: FSMContext,
    settings: Settings,
    access_repository: AccessRepository,
) -> None:
    if not message.from_user:
        return
    note = message.video_note
    if note is None or not note.file_id:
        await message.answer(MODEL_VIDEO_TEXT)
        return
    access_repository.set_video_note(message.from_user.id, note.file_id)
    anchors = access_repository.application_anchors_for(message.from_user.id)
    if not anchors:
        chats = (
            [settings.admin_notifications_chat_id]
            if settings.admin_notifications_chat_id
            else list(settings.allowed_user_ids)
        )
        anchors = [(chat_id, 0) for chat_id in chats]
    delivered = False
    for chat_id, message_id in anchors:
        try:
            await message.bot.send_video_note(
                chat_id,
                note.file_id,
                reply_to_message_id=message_id or None,
            )
        except Exception:
            logger.warning("Could not attach the video note to %s.", chat_id)
            continue
        delivered = True
    if not delivered:
        await message.answer(
            "Не удалось отправить кружок на проверку. Отправьте его ещё раз."
        )
        return
    await _publish_tariff_keys(
        message.bot,
        settings,
        access_repository,
        message.from_user.id,
        _plans_for_role("model"),
    )
    await state.clear()
    await message.answer(MODEL_PAYMENT_TEXT)
    await message.answer_video(
        FSInputFile(TARIFF_VIDEO_PATH),
        caption=tariff_offer_text("model", message.from_user.id),
        reply_markup=tariff_keyboard(
            "model",
            message.from_user.id,
            settings.admin_contact_url,
        ),
        parse_mode="HTML",
        supports_streaming=True,
        width=720,
        height=1280,
        duration=230,
    )


async def _finish_onboarding(
    message: Message,
    state: FSMContext,
    settings: Settings,
    access_repository: AccessRepository,
    crm: GoogleSheetsCRM | None,
    *,
    role: str,
    comment: str = "",
    website: str = "",
) -> None:
    if not message.from_user:
        return
    access_repository.set_profile(
        message.from_user.id,
        role,
        comment=comment,
        website=website,
    )
    await state.clear()
    access = access_repository.get_user(message.from_user.id)
    notification_chats = (
        [settings.admin_notifications_chat_id]
        if settings.admin_notifications_chat_id
        else list(settings.allowed_user_ids)
    )
    for chat_id in notification_chats:
        try:
            await message.bot.send_message(
                chat_id,
                "Новая авторизация PRESIDENT SCORE\n"
                f"Telegram: @{message.from_user.username or 'нет'} "
                f"({message.from_user.id})\n"
                f"Телефон: {access.phone if access else 'нет'}\n"
                f"Тип: {'Модель' if role == 'model' else 'Агентство'}\n"
                f"Сайт: {website or 'нет'}\n"
                f"Комментарий: {comment or 'нет'}",
            )
        except Exception:
            logger.warning("Could not send authorization notification to %s.", chat_id)
    if crm is not None:
        _spawn(crm.sync_pending(access_repository))
    await message.answer("Авторизация завершена. Доступ к боту открыт.")
    await _send_welcome(
        message,
        settings,
        waiting_count=_open_waiting_count(
            access_repository,
            message.from_user.id,
        ),
        access=_menu_access(access_repository, message.from_user.id),
    )
    await message.answer(
        ENTRY_POST_TEXT,
        reply_markup=entry_post_keyboard(ENTRY_POST_URL),
        link_preview_options=LinkPreviewOptions(
            is_disabled=False,
            url=ENTRY_POST_URL,
            prefer_large_media=True,
        ),
    )


@router.message(OnboardingStates.waiting_model_comment)
async def handle_model_comment(
    message: Message,
    state: FSMContext,
    settings: Settings,
    access_repository: AccessRepository,
    crm: GoogleSheetsCRM,
) -> None:
    comment = (message.text or "").strip()
    if comment == "-":
        comment = ""
    await _finish_onboarding(
        message,
        state,
        settings,
        access_repository,
        crm,
        role="model",
        comment=comment[:500],
    )


AGENCY_WEBSITE_PROMPT = "Отправьте ссылку на сайт агентства, где размещены ваши контакты:"
_WEBSITE_RE = re.compile(r"https?://[\w.-]+\.[a-zа-яё]{2,}(?::\d+)?(?:[/?#]\S*)?", re.IGNORECASE)
# Protected sites answer bots with these codes, but they do exist.
_WEBSITE_PROTECTED_STATUSES = {401, 403, 405, 429}


def normalize_website(raw: str) -> str | None:
    website = raw.strip()
    if website and not re.match(r"https?://", website, re.IGNORECASE):
        website = f"https://{website}"
    if not _WEBSITE_RE.fullmatch(website):
        return None
    return website[:500]


async def website_is_live(url: str) -> bool:
    """True when the address resolves and answers like a real page."""
    headers = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) Chrome/131.0"}
    try:
        async with aiohttp.ClientSession(headers=headers) as session:
            # Only reachability matters; agency sites often have broken certificates.
            async with session.get(
                url,
                allow_redirects=True,
                timeout=aiohttp.ClientTimeout(total=10),
                ssl=False,
            ) as response:
                return response.status < 400 or response.status in _WEBSITE_PROTECTED_STATUSES
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
        return False


@router.message(OnboardingStates.waiting_agency_website)
async def handle_agency_website(
    message: Message,
    state: FSMContext,
    access_repository: AccessRepository,
) -> None:
    if not message.from_user:
        return
    website = normalize_website(message.text or "")
    if website is None:
        await message.answer(
            "Это не похоже на адрес сайта. Отправьте ссылку вида https://agency.ru"
        )
        return
    if not await website_is_live(website):
        await message.answer(
            "Сайт по этой ссылке не открывается. Проверьте адрес и отправьте рабочую ссылку."
        )
        return
    access_repository.set_profile(message.from_user.id, "agency", website=website)
    await state.set_state(OnboardingStates.waiting_agency_comment)
    await message.answer(
        "Добавьте комментарий об агентстве или отправьте «-», чтобы пропустить:"
    )


@router.message(OnboardingStates.waiting_agency_comment)
async def handle_agency_comment(
    message: Message,
    state: FSMContext,
    settings: Settings,
    access_repository: AccessRepository,
) -> None:
    if not message.from_user:
        return
    comment = (message.text or "").strip()
    if comment == "-":
        comment = ""
    access = access_repository.get_user(message.from_user.id)
    access_repository.set_profile(
        message.from_user.id,
        "agency",
        comment=comment[:500],
        website=access.website if access is not None else "",
    )
    await state.clear()
    await _send_agency_tariffs(message, settings, access_repository, message.from_user.id)


@router.message(Command("genkey"))
async def cmd_generate_key(
    message: Message,
    settings: Settings,
    access_repository: AccessRepository,
) -> None:
    if not message.from_user or message.from_user.id not in settings.allowed_user_ids:
        return
    parts = (message.text or "").split()
    if len(parts) < 2 or not parts[1].isdigit():
        await message.answer(
            "Формат: /genkey TELEGRAM_ID PROMO|LITE|PRO|BUSINESS\n"
            "Дополнительный аккаунт: /genkey TELEGRAM_ID BUSINESS OWNER_ID"
        )
        return
    target_id = int(parts[1])
    target = access_repository.get_user(target_id)
    if target is None or not target.phone:
        await message.answer(
            "Заявка не найдена. Пользователь должен сначала подписаться "
            "и отправить свой контакт боту."
        )
        return
    if len(parts) < 3:
        await message.answer("Укажите тариф: PROMO, LITE, PRO или BUSINESS.")
        return
    token = parts[2].upper()
    if token in TARIFF_QUOTAS:
        pool_owner = None
        if token == "BUSINESS" and target.role != "agency":
            await message.answer("Тариф BUSINESS доступен только агентствам.")
            return
        if token == "PROMO" and not access_repository.promo_allowed(target_id):
            await message.answer(
                "PROMO можно активировать один раз и только новому пользователю."
            )
            return
        if len(parts) > 3:
            if token != "BUSINESS" or not parts[3].isdigit():
                await message.answer(
                    "Дополнительный аккаунт: /genkey TELEGRAM_ID BUSINESS OWNER_ID"
                )
                return
            pool_owner = int(parts[3])
            owner = access_repository.get_user(pool_owner)
            if (
                owner is None
                or owner.plan != "BUSINESS"
                or owner.status != "paid"
                or owner.billing_owner_id
            ):
                await message.answer("Основной аккаунт BUSINESS не найден.")
                return
        quota = 0 if pool_owner else TARIFF_QUOTAS[token]
        raw_key = _issue_individual_key(
            access_repository,
            telegram_id=target_id,
            created_by=message.from_user.id,
            amount=0,
            days=0,
            quota=quota,
            plan=token,
            pool_owner=pool_owner,
        )
        if not raw_key:
            await message.answer("Не удалось создать ключ. Попробуйте ещё раз.")
            return
        if pool_owner:
            details = f"Общий лимит аккаунта <code>{pool_owner}</code>."
        else:
            details = f"Запросов: {quota}. Срок 30 дней не переносится."
        await message.answer(
            "Индивидуальный одноразовый ключ создан.\n\n"
            f"Пользователь: <code>{target_id}</code>\n"
            f"Ключ: <code>{html.escape(raw_key)}</code>\n"
            f"Тариф: {TARIFF_TITLES[token]}\n"
            f"{details}\n\n"
            "Ключ сработает только для этого Telegram ID "
            "и не пополняет лимит повторно.",
            parse_mode="HTML",
        )
        return
    try:
        amount = float(parts[2])
        days = int(parts[3]) if len(parts) > 3 else 30
        quota = int(parts[4]) if len(parts) > 4 else 300
    except ValueError:
        await message.answer(
            "Тариф: PROMO, LITE, PRO или BUSINESS. "
            "Для прежнего доступа укажите сумму, дни и лимит."
        )
        return
    raw_key = _issue_individual_key(
        access_repository,
        telegram_id=target_id,
        created_by=message.from_user.id,
        amount=amount,
        days=days,
        quota=quota,
    )
    if not raw_key:
        await message.answer("Не удалось создать ключ. Попробуйте ещё раз.")
        return
    await message.answer(
        "Индивидуальный одноразовый ключ создан.\n\n"
        f"Пользователь: <code>{target_id}</code>\n"
        f"Ключ: <code>{html.escape(raw_key)}</code>\n"
        f"Условия: ${amount:g}, {days} дней, {quota} запросов.\n\n"
        "Ключ сработает только для этого Telegram ID.",
        parse_mode="HTML",
    )


@router.message(Command("chatid"))
async def cmd_chat_id(
    message: Message,
    settings: Settings,
) -> None:
    if not message.from_user or message.from_user.id not in settings.allowed_user_ids:
        return
    await message.answer(
        f"ID этого чата: <code>{message.chat.id}</code>",
        parse_mode="HTML",
    )


@router.message(Command("addkey"))
async def cmd_add_key(
    message: Message,
    settings: Settings,
) -> None:
    if not message.from_user or message.from_user.id not in settings.allowed_user_ids:
        return
    await message.answer(
        "Ручные ключи отключены.\n"
        "Создайте защищённый индивидуальный ключ командой:\n"
        "/genkey TELEGRAM_ID"
    )


@router.message(Command("access"))
async def cmd_access_status(
    message: Message,
    settings: Settings,
    access_repository: AccessRepository,
) -> None:
    if not message.from_user or message.from_user.id not in settings.allowed_user_ids:
        return
    parts = (message.text or "").split()
    if len(parts) != 2 or not parts[1].isdigit():
        await message.answer("Формат: /access TELEGRAM_ID")
        return
    access = access_repository.get_user(int(parts[1]))
    if access is None:
        await message.answer("Пользователь не найден.")
        return
    remaining = (
        "без лимита"
        if access.quota_remaining is None
        else str(access.quota_remaining)
    )
    await message.answer(
        f"Статус: {access.status}\n"
        f"Доступ до: {access.access_until or 'бессрочно/не активен'}\n"
        f"Осталось запросов: {remaining}\n"
        f"Выручка: ${access.revenue:.2f}"
    )


@router.message(Command("revoke"))
async def cmd_revoke_access(
    message: Message,
    settings: Settings,
    access_repository: AccessRepository,
) -> None:
    if not message.from_user or message.from_user.id not in settings.allowed_user_ids:
        return
    parts = (message.text or "").split()
    if len(parts) != 2 or not parts[1].isdigit():
        await message.answer("Формат: /revoke TELEGRAM_ID")
        return
    revoked = access_repository.revoke(int(parts[1]))
    await message.answer("Доступ отозван." if revoked else "Пользователь не найден.")


@router.callback_query(F.data == "action:main_menu")
async def cb_main_menu(
    callback: CallbackQuery,
    state: FSMContext,
    settings: Settings,
    access_repository: AccessRepository,
) -> None:
    await state.clear()
    await callback.answer()
    if callback.message:
        await _send_welcome(
            callback.message,
            settings,
            waiting_count=_open_waiting_count(
                access_repository,
                callback.from_user.id,
            ),
            access=_menu_access(access_repository, callback.from_user.id),
        )


def _is_bottom_menu(message: Message) -> bool:
    text = (message.text or "").strip()
    return (
        text == NEW_GUEST_MENU_BUTTON
        or text.startswith(WAITING_MENU_PREFIX)
        or text == SUPPORT_MENU_BUTTON
        or text == SUBSCRIPTION_MENU_BUTTON
    )


@router.message(_is_bottom_menu)
async def handle_bottom_menu(
    message: Message,
    access_repository: AccessRepository,
    active_checks: ActiveCheckStore,
    settings: Settings,
    state: FSMContext | None = None,
) -> None:
    """Bottom-menu buttons answer in place and leave the current input state."""
    text = (message.text or "").strip()
    user_id = message.from_user.id if message.from_user else 0
    chat_id = getattr(getattr(message, "chat", None), "id", None)
    if message.bot is not None and isinstance(chat_id, int):
        await _clear_service_messages(message.bot, chat_id)
    await _delete_message(message)
    menu = bottom_menu_keyboard(_open_waiting_count(access_repository, user_id))
    if text == NEW_GUEST_MENU_BUTTON:
        if message.bot is not None and await _stop_for_waiting_list(
            message.bot,
            user_id,
            access_repository,
            active_checks,
        ):
            return
        if state is not None:
            await state.clear()
            await state.set_state(CheckStates.waiting_phone)
        sent = await message.answer(
            "Введите номер телефона или юзернейм гостя.",
            reply_markup=menu,
        )
        if isinstance(chat_id, int):
            _remember_service(chat_id, getattr(sent, "message_id", None))
        return
    if text.startswith(WAITING_MENU_PREFIX):
        items = access_repository.open_waiting_items(user_id) if user_id else []
        if not items:
            sent = await message.answer(
                "В листе ожидания пока нет контактов",
                reply_markup=menu,
            )
            if isinstance(chat_id, int):
                _remember_service(chat_id, getattr(sent, "message_id", None))
            return
        await _send_waiting_pack(
            message.bot,
            items,
            active_checks,
            include_block=False,
        )
        await _sync_bottom_menu(message, access_repository, user_id)
        return
    if text == SUPPORT_MENU_BUTTON:
        sent = await message.answer(
            "Техподдержка",
            reply_markup=support_link_keyboard(),
        )
        if isinstance(chat_id, int):
            _remember_service(chat_id, getattr(sent, "message_id", None))
        return
    access = _menu_access(access_repository, user_id) if user_id else None
    sent = await message.answer(
        format_subscription_status(
            access,
            unlimited=access is None and user_id in settings.allowed_user_ids,
        ),
        reply_markup=menu,
    )
    if isinstance(chat_id, int):
        _remember_service(chat_id, getattr(sent, "message_id", None))


@router.callback_query(F.data == "check:phone")
async def cb_check_phone(
    callback: CallbackQuery,
    state: FSMContext,
    bot: Bot,
    access_repository: AccessRepository,
    active_checks: ActiveCheckStore,
) -> None:
    if await _stop_for_waiting_list(
        bot, callback.from_user.id, access_repository, active_checks
    ):
        await callback.answer()
        return
    await state.clear()
    await state.set_state(CheckStates.waiting_phone)
    await callback.answer()
    if callback.message:
        await callback.message.answer(
            "Введите номер телефона для проверки:",
            reply_markup=bottom_menu_keyboard(
                _open_waiting_count(access_repository, callback.from_user.id)
            ),
        )


@router.callback_query(F.data == "check:telegram")
async def cb_check_telegram(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await state.set_state(CheckStates.waiting_telegram_id)
    await callback.answer()
    if callback.message:
        await callback.message.answer(
            "Введите числовой Telegram ID:\n\n"
            "Узнать Telegram ID можно через @username_to_id_bot"
        )


@router.message(CheckStates.waiting_phone)
async def handle_phone_input(
    message: Message,
    state: FSMContext,
    intimcity: IntimCityService,
    active_checks: ActiveCheckStore,
    settings: Settings,
    access_repository: AccessRepository,
    crm: GoogleSheetsCRM,
    bot: Bot,
    secondary_lookup: VoidLookup | None = None,
    gpt_analyzer: GPTAnalyzer | None = None,
    recovery: SourceRecoveryWatch | None = None,
) -> None:
    phone = validate_phone(message.text or "")
    username = None if phone else validate_username(message.text or "")
    if phone is None and username is None:
        await message.answer(
            "Некорректный формат номера телефона.\n"
            "Введите номер в формате +79991234567 или юзернейм гостя @username:"
        )
        return
    if message.from_user and await _stop_for_waiting_list(
        bot, message.from_user.id, access_repository, active_checks
    ):
        return
    charge = bool(
        message.from_user
        and message.from_user.id not in settings.allowed_user_ids
    )
    if charge and not access_repository.has_request(message.from_user.id):
        await state.clear()
        await _answer_tariff_required(
            message,
            access_repository,
            settings,
            message.from_user.id,
        )
        return
    if username is not None:
        with contextlib.suppress(Exception):
            await bot.send_chat_action(message.chat.id, "typing")
        found = (
            await secondary_lookup.phone_by_username(username)
            if secondary_lookup is not None
            else None
        )
        if found and not (len(found) == 10 or (len(found) == 11 and found[0] in "78")):
            found = f"+{found}"
        phone = validate_phone(found) if found else None
        if phone is None:
            await message.answer(
                "Номер по этому юзернейму не найден.\n"
                "Введите номер телефона или другой юзернейм гостя:"
            )
            return
    _spawn(crm.sync_pending(access_repository))
    await _execute_check(
        message,
        state,
        intimcity,
        active_checks,
        CheckType.PHONE,
        phone,
        secondary_lookup,
        gpt_analyzer,
        access_repository,
        recovery,
        charge=charge,
    )


@router.message(CheckStates.waiting_telegram_id)
async def handle_telegram_id_input(
    message: Message,
    state: FSMContext,
    intimcity: IntimCityService,
    active_checks: ActiveCheckStore,
    settings: Settings,
    access_repository: AccessRepository,
    crm: GoogleSheetsCRM,
    bot: Bot,
    recovery: SourceRecoveryWatch | None = None,
) -> None:
    telegram_id = validate_telegram_id(message.text or "")
    if telegram_id is None:
        await message.answer(
            "Некорректный Telegram ID.\n"
            "Введите числовой Telegram ID (только цифры):\n\n"
            "Узнать Telegram ID можно через @username_to_id_bot"
        )
        return
    if message.from_user and await _stop_for_waiting_list(
        bot, message.from_user.id, access_repository, active_checks
    ):
        return
    charge = bool(
        message.from_user
        and message.from_user.id not in settings.allowed_user_ids
    )
    if charge and not access_repository.has_request(message.from_user.id):
        await state.clear()
        await _answer_tariff_required(
            message,
            access_repository,
            settings,
            message.from_user.id,
        )
        return
    _spawn(crm.sync_pending(access_repository))
    await _execute_check(
        message,
        state,
        intimcity,
        active_checks,
        CheckType.TELEGRAM,
        telegram_id,
        access_repository=access_repository,
        recovery=recovery,
        charge=charge,
    )


@router.callback_query(F.data.startswith("wait:"))
async def cb_waiting_list(
    callback: CallbackQuery,
    active_checks: ActiveCheckStore,
    access_repository: AccessRepository,
) -> None:
    token = (callback.data or "").split(":", 1)[1] if callback.data else ""
    ctx = active_checks.get(token)
    if ctx is None or ctx.user_id != callback.from_user.id:
        await callback.answer(
            "Данные этой проверки устарели. Выполните новую проверку.",
            show_alert=True,
        )
        return
    if ctx.saved:
        await callback.answer(
            "Статус для этой записи уже был сохранён.",
            show_alert=True,
        )
        return
    if ctx.waiting_id is None and ctx.displayed_text:
        _archive_waiting(access_repository, ctx)
    await callback.answer()
    if callback.message:
        await callback.message.answer(
            "✅ Контакт добавлен в лист ожидания.\n\n"
            "Отметьте статус в течение 3 часов, иначе новые проверки остановятся.",
        )
        await _sync_bottom_menu(
            callback.message,
            access_repository,
            callback.from_user.id,
        )


@router.callback_query(F.data.startswith("st:"))
async def cb_select_status(
    callback: CallbackQuery,
    state: FSMContext,
    intimcity: IntimCityService,
    active_checks: ActiveCheckStore,
    access_repository: AccessRepository | None = None,
) -> None:
    parts = (callback.data or "").split(":", 2)
    if len(parts) != 3:
        await callback.answer("Некорректное действие.", show_alert=True)
        return

    _, raw_status, token = parts
    try:
        status = RecordStatus(raw_status)
    except ValueError:
        await callback.answer("Неизвестный статус.", show_alert=True)
        return

    ctx = active_checks.get(token)
    if (ctx is None or ctx.user_id != callback.from_user.id) and access_repository is not None:
        ctx = _revive_waiting_context(callback, access_repository, active_checks, token)
    if ctx is None or ctx.user_id != callback.from_user.id:
        await callback.answer(
            "Данные этой проверки устарели. Выполните новую проверку.",
            show_alert=True,
        )
        return

    if ctx.saved:
        await callback.answer(
            "Статус для этой записи уже был сохранён.",
            show_alert=True,
        )
        return

    if ctx.saving:
        await callback.answer(
            "Сохранение уже выполняется, подождите...",
            show_alert=True,
        )
        return

    # Acknowledge the tap before any site request. Otherwise Telegram
    # shows the button as dead for the whole check timeout.
    needs_lookup = (
        ctx.resolve_task is not None and not ctx.resolve_task.done()
    ) or not ctx.report.record_id
    if needs_lookup:
        await callback.answer("Ищу карточку...")
    else:
        await callback.answer()

    if ctx.resolve_task is not None and not ctx.resolve_task.done():
        await ctx.resolve_task

    # The resent waiting card has no saved row. Try once, then release it.
    if not ctx.report.record_id:
        try:
            record_id, record_ambiguous, searchn_url = await intimcity.resolve_record_id(
                check_type=CheckType(ctx.report.check_type),
                query_value=ctx.report.query,
                before_ids=ctx.before_ids or set(),
                force_reload=True,
            )
        except Exception:
            logger.warning("Could not resolve the status row.")
            if callback.message:
                await callback.message.answer("Сайт не ответил. Нажмите кнопку ещё раз.")
            return
        if record_id:
            ctx.report = CheckReport(
                check_type=ctx.report.check_type,
                query=ctx.report.query,
                stats=ctx.report.stats,
                reviews=ctx.report.reviews,
                record_id=record_id,
                record_ambiguous=record_ambiguous,
                searchn_url=searchn_url,
            )
            if ctx.waiting_id is not None and access_repository is not None:
                access_repository.update_waiting_report(
                    ctx.waiting_id,
                    dump_report(ctx.report),
                )

    if not ctx.report.record_id:
        if ctx.waiting_id is not None and access_repository is not None:
            access_repository.resolve_waiting_item(ctx.waiting_id)
        remaining = (
            access_repository.open_waiting_items(callback.from_user.id)
            if access_repository is not None
            else []
        )
        ctx.saved = True
        active_checks.remove(token)
        if callback.message:
            if remaining:
                notice = (
                    "Эту карточку уже нельзя отметить. Она снята с листа.\n\n"
                    "Отметьте оставшиеся карточки выше."
                )
            else:
                notice = (
                    "Эту карточку уже нельзя отметить. Она снята с листа.\n\n"
                    "Лист ожидания пуст. Можно снова проверять гостей."
                )
            await callback.message.answer(
                notice,
                reply_markup=bottom_menu_keyboard(len(remaining)),
            )
        return

    await state.set_state(CheckStates.waiting_status_comment)
    await state.update_data(
        pending_token=token,
        pending_status=status.value,
        pending_comment="",
    )

    if callback.message:
        if status == RecordStatus.GEMOR:
            sent = await callback.message.answer(
                f"Выбран статус: {status.label}\n\n"
                "Для статуса «Геморы» нужно указать комментарий "
                "с описанием инцидента.\nВведите комментарий:",
                reply_markup=comment_prompt_keyboard(allow_skip=False),
            )
        else:
            sent = await callback.message.answer(
                f"Выбран статус: {status.label}\n\n"
                "Введите комментарий (пометку) или нажмите «Пропустить»:",
                reply_markup=comment_prompt_keyboard(allow_skip=True),
            )
        prompt_id = getattr(sent, "message_id", None)
        if isinstance(prompt_id, int):
            await state.update_data(status_prompt_id=prompt_id)


@router.message(CheckStates.waiting_status_comment)
async def handle_status_comment_input(
    message: Message,
    state: FSMContext,
    active_checks: ActiveCheckStore,
) -> None:
    data = await state.get_data()
    token = data.get("pending_token", "")
    raw_status = data.get("pending_status", "")

    ctx = active_checks.get(token)
    if ctx is None or not message.from_user or ctx.user_id != message.from_user.id:
        await state.clear()
        await message.answer(
            "Сессия изменения статуса устарела. Выполните новую проверку.",
            reply_markup=main_menu_keyboard(),
        )
        return

    status = RecordStatus(raw_status)
    raw_text = (message.text or "").strip()
    if not raw_text:
        await message.answer(
            "Пожалуйста, отправьте текстовый комментарий или выберите действие кнопкой ниже.",
            reply_markup=comment_prompt_keyboard(allow_skip=status != RecordStatus.GEMOR),
        )
        return

    if len(raw_text) > MAX_COMMENT_LENGTH:
        await message.answer(
            f"Комментарий слишком длинный (максимум {MAX_COMMENT_LENGTH} символов). "
            "Сократите текст и отправьте снова:",
            reply_markup=comment_prompt_keyboard(allow_skip=status != RecordStatus.GEMOR),
        )
        return

    clean_comment = sanitize_site_comment(raw_text)
    if not clean_comment:
        await message.answer(
            "Комментарий содержит только неподдерживаемые символы.\n"
            "Введите текст буквами или цифрами:",
            reply_markup=comment_prompt_keyboard(allow_skip=status != RecordStatus.GEMOR),
        )
        return

    await state.set_state(CheckStates.confirming_status)
    comment_id = getattr(message, "message_id", None)
    await state.update_data(
        pending_comment=clean_comment,
        **(
            {"status_comment_id": comment_id}
            if isinstance(comment_id, int)
            else {}
        ),
    )
    sent = await message.answer(
        format_status_preview(status, clean_comment),
        reply_markup=confirm_status_keyboard(),
    )
    preview_id = getattr(sent, "message_id", None)
    if isinstance(preview_id, int):
        await state.update_data(status_preview_id=preview_id)


@router.callback_query(F.data == "st_act:skip", CheckStates.waiting_status_comment)
async def cb_skip_comment(
    callback: CallbackQuery,
    state: FSMContext,
    active_checks: ActiveCheckStore,
    bot: Bot | None = None,
    intimcity: IntimCityService | None = None,
    gpt_analyzer: GPTAnalyzer | None = None,
    access_repository: AccessRepository | None = None,
    premium_asks: PremiumAskStore | None = None,
) -> None:
    data = await state.get_data()
    token = data.get("pending_token", "")
    raw_status = data.get("pending_status", "")

    ctx = active_checks.get(token)
    if ctx is None or ctx.user_id != callback.from_user.id:
        await state.clear()
        await callback.answer("Сессия устарела.", show_alert=True)
        return

    status = RecordStatus(raw_status)
    if status == RecordStatus.GEMOR:
        await callback.answer(
            "Для статуса «Геморы» комментарий обязателен.",
            show_alert=True,
        )
        return

    await state.set_state(CheckStates.confirming_status)
    await state.update_data(pending_comment="")
    if bot is None or intimcity is None:
        await callback.answer()
        preview = format_status_preview(status, "")
        if callback.message:
            await callback.message.edit_text(preview, reply_markup=confirm_status_keyboard())
        return
    await cb_confirm_save_status(
        callback,
        state,
        bot,
        intimcity,
        active_checks,
        gpt_analyzer=gpt_analyzer,
        access_repository=access_repository,
        premium_asks=premium_asks,
    )


@router.callback_query(F.data == "st_act:cancel")
async def cb_cancel_status(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await callback.answer("Отменено")
    await _delete_message(callback.message)


async def _clear_status_state(state: FSMContext) -> None:
    if await state.get_state() == CheckStates.confirming_status.state:
        await state.clear()


@router.callback_query(F.data == "st_act:save", CheckStates.confirming_status)
async def cb_confirm_save_status(
    callback: CallbackQuery,
    state: FSMContext,
    bot: Bot,
    intimcity: IntimCityService,
    active_checks: ActiveCheckStore,
    gpt_analyzer: GPTAnalyzer | None = None,
    access_repository: AccessRepository | None = None,
    premium_asks: PremiumAskStore | None = None,
) -> None:
    data = await state.get_data()
    token = data.get("pending_token", "")
    raw_status = data.get("pending_status", "")
    comment = data.get("pending_comment", "")

    ctx = active_checks.get(token)
    if ctx is None or ctx.user_id != callback.from_user.id:
        await state.clear()
        await callback.answer("Сессия сохранения устарела.", show_alert=True)
        return

    if ctx.saved:
        await state.clear()
        await callback.answer("Статус уже был сохранён ранее.", show_alert=True)
        return

    if ctx.saving:
        await callback.answer("Сохранение уже выполняется...", show_alert=True)
        return

    status = RecordStatus(raw_status)
    check_type = CheckType(ctx.report.check_type)
    ctx.saving = True
    await callback.answer()

    if (
        status == RecordStatus.PROHOD
        and callback.message is not None
        and premium_asks is not None
    ):
        premium_asks.put(
            token,
            PremiumAsk(
                user_id=callback.from_user.id,
                query=ctx.report.query,
                username=callback.from_user.username or "",
            ),
        )
        await callback.message.answer(
            "Сколько гость оставил?",
            reply_markup=premium_amount_keyboard(token),
        )

    # The site write takes several page loads, so the user is released at once
    # and _save_status_on_site reports back only if the site refuses.
    status_note = f"✅ Статус сохранён: {status.label}"
    if comment:
        status_note += f"\n💬 Комментарий: {comment}"
    flow = await state.get_data()
    ctx.saved = True
    if ctx.waiting_id is not None and access_repository is not None:
        access_repository.resolve_waiting_item(ctx.waiting_id)
    active_checks.remove(token)
    await _clear_status_state(state)
    remaining = (
        access_repository.open_waiting_items(callback.from_user.id)
        if access_repository is not None
        else []
    )
    try:
        await _await_if_needed(
            bot.edit_message_reply_markup(
                chat_id=ctx.chat_id,
                message_id=ctx.result_message_id,
                reply_markup=result_keyboard(check_type.value, can_mark=False),
            )
        )
    except TelegramBadRequest:
        pass
    seen: set[int] = set()
    current_id = getattr(callback.message, "message_id", None) if callback.message else None
    if isinstance(current_id, int):
        seen.add(current_id)
    await _delete_message(callback.message)
    for raw_id in (flow.get("status_prompt_id"), flow.get("status_preview_id")):
        if isinstance(raw_id, int) and raw_id not in seen:
            seen.add(raw_id)
            await _delete_chat_message(bot, ctx.chat_id, raw_id)
    if not remaining:
        _WAITING_PACK_IDS.pop(ctx.chat_id, None)
        block_id = _WAITING_BLOCK_IDS.pop(ctx.chat_id, None)
        if block_id is not None:
            await _delete_chat_message(bot, ctx.chat_id, block_id)
    await _clear_service_messages(bot, ctx.chat_id)
    for raw_id in (flow.get("status_comment_id"),):
        if isinstance(raw_id, int) and raw_id not in seen:
            await _delete_chat_message(bot, ctx.chat_id, raw_id)
    notice = f"✅ Изменения сохранены.\n\n{hide_source_name(status_note)}"
    menu = (
        bottom_menu_keyboard(len(remaining))
        if access_repository is not None
        else None
    )
    if callback.message is not None:
        sent = await callback.message.answer(notice, reply_markup=menu)
    else:
        sent = await bot.send_message(ctx.chat_id, notice, reply_markup=menu)
    notice_id = getattr(sent, "message_id", None)
    if isinstance(notice_id, int):
        _spawn(_drop_later(bot, ctx.chat_id, notice_id))
    _spawn(
        _save_status_on_site(
            bot,
            intimcity,
            active_checks,
            access_repository,
            ctx,
            status,
            comment,
        )
    )


async def _save_status_on_site(
    bot: Bot,
    intimcity: IntimCityService,
    active_checks: ActiveCheckStore,
    access_repository: AccessRepository | None,
    ctx: ActiveCheckContext,
    status: RecordStatus,
    comment: str,
) -> None:
    check_type = CheckType(ctx.report.check_type)
    try:
        _updated_report, status_note = await intimcity.apply_status_and_comment(
            check_type=check_type,
            query_value=ctx.report.query,
            record_id=ctx.report.record_id,
            status=status,
            comment=comment,
            searchn_url=ctx.report.searchn_url,
        )
    except RecordNotInUnmarkedError:
        ctx.saving = False
        logger.info("Status not saved: the check is no longer unmarked.")
        with contextlib.suppress(Exception):
            await bot.send_message(
                ctx.chat_id,
                f"Проверка {ctx.report.query} уже не числится среди неотвеченных, "
                "поэтому статус на сайте не сохранён.",
            )
        return
    except (
        ManualVerificationRequiredError,
        IntimCityTimeoutError,
        IntimCityAuthError,
        IntimCityError,
    ) as exc:
        reason = hide_source_name(str(exc))
        logger.warning("Status save failed: %s", type(exc).__name__)
    except Exception:
        reason = "Произошла внутренняя ошибка при сохранении статуса."
        logger.exception("Unexpected error while saving status.")
    else:
        ctx.saving = False
        logger.info("Status saved: %s", hide_source_name(status_note))
        return

    ctx.saved = False
    ctx.saving = False
    token = active_checks.put(ctx)
    remaining = 0
    if ctx.waiting_id is not None and access_repository is not None:
        access_repository.reopen_waiting_item(ctx.waiting_id)
        remaining = len(access_repository.open_waiting_items(ctx.user_id))
    with contextlib.suppress(Exception):
        await _await_if_needed(
            bot.edit_message_reply_markup(
                chat_id=ctx.chat_id,
                message_id=ctx.result_message_id,
                reply_markup=result_keyboard(check_type.value, token=token, can_mark=True),
            )
        )
    with contextlib.suppress(Exception):
        await bot.send_message(
            ctx.chat_id,
            f"⚠️ Статус для {ctx.report.query} не сохранился:\n\n{reason}\n\n"
            "Отметьте гостя ещё раз кнопками под отчётом.",
            reply_markup=(
                bottom_menu_keyboard(remaining) if access_repository is not None else None
            ),
        )


@router.callback_query(F.data.startswith("prem:"))
async def cb_premium_amount(
    callback: CallbackQuery,
    state: FSMContext,
    premium_asks: PremiumAskStore,
    crm: GoogleSheetsCRM,
) -> None:
    parts = (callback.data or "").split(":", 2)
    if len(parts) != 3:
        await callback.answer("Некорректное действие.", show_alert=True)
        return
    _, band, token = parts
    if band != "skip" and band not in PREMIUM_AMOUNTS:
        await callback.answer("Неизвестная сумма.", show_alert=True)
        return
    ask = premium_asks.pop(token)
    if ask is None or ask.user_id != callback.from_user.id:
        await callback.answer("Этот выбор уже закрыт.", show_alert=True)
        return
    await callback.answer()
    if band == "skip":
        await state.set_state(CheckStates.waiting_phone)
        if callback.message:
            await callback.message.edit_text("Введите номер телефона для проверки:")
        return
    label = PREMIUM_AMOUNTS[band]
    try:
        await crm.append_premium_guest(
            telegram_id=ask.user_id,
            username=ask.username,
            contact=ask.query,
            amount=label,
        )
    except Exception:
        premium_asks.put(token, ask)
        logger.exception("Premium guest sheet write failed.")
        if callback.message:
            await callback.message.answer(
                "Сумму не удалось записать в таблицу. Нажмите кнопку ещё раз."
            )
        return
    await state.set_state(CheckStates.waiting_phone)
    if callback.message:
        await callback.message.edit_text(
            f"Сумма записана: {label}.\n\nВведите номер телефона для проверки:"
        )


@router.callback_query(F.data.startswith("st_act:"))
async def cb_stale_status_action(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await callback.answer("Действие уже неактуально.", show_alert=True)


@router.message()
async def handle_unexpected_message(message: Message) -> None:
    await message.answer(
        "Выберите тип проверки в меню ниже:",
        reply_markup=main_menu_keyboard(),
    )


async def run_bot(settings: Settings) -> None:
    settings.validate_bot()

    session = AiohttpSession()
    session._connector_init["family"] = socket.AF_INET
    bot = Bot(token=settings.bot_token, session=session)
    dp = Dispatcher(storage=MemoryStorage())

    access_repository = AccessRepository(settings.access_db_path)
    _MENU_REPOSITORY[:] = [access_repository]
    access_repository.queue_sheet_refresh()
    imported = access_repository.import_legacy(settings.verified_users_path)
    if imported:
        logger.info("Imported %d legacy users into access database.", imported)
    middleware = AllowedUsersMiddleware(
        allowed_user_ids=settings.allowed_user_ids,
        access_repository=access_repository,
        settings=settings,
    )
    crm = GoogleSheetsCRM(
        settings.google_spreadsheet_id,
        settings.google_service_account_json_b64,
    )
    secondary_lookup = VoidLookup(settings.void_api_token)
    gpt_analyzer = GPTAnalyzer(
        settings.openai_api_key,
        settings.openai_model,
        reasoning_effort=settings.openai_reasoning_effort,
    )
    dp.message.middleware(middleware)
    dp.callback_query.middleware(middleware)
    dp.include_router(router)

    intimcity = IntimCityService(settings)
    active_checks = ActiveCheckStore()
    dp["intimcity"] = intimcity
    dp["active_checks"] = active_checks
    dp["settings"] = settings
    dp["secondary_lookup"] = secondary_lookup
    dp["gpt_analyzer"] = gpt_analyzer
    dp["access_repository"] = access_repository
    dp["crm"] = crm
    dp["premium_asks"] = PremiumAskStore()

    async def _send_recovery(chat_id: int, text: str) -> None:
        await bot.send_message(chat_id, text)

    recovery = SourceRecoveryWatch(
        intimcity.probe_search,
        secondary_lookup.available,
        _send_recovery,
    )
    dp["recovery"] = recovery

    warmup_task: asyncio.Task[None] | None = None
    crm_sync_task: asyncio.Task[None] | None = None
    waiting_task: asyncio.Task[None] | None = None
    keep_warm_task: asyncio.Task[None] | None = None

    async def _warmup_intimcity() -> None:
        try:
            await intimcity.ensure_authenticated()
            logger.info("Browser session warmed up and ready.")
        except Exception:
            logger.warning("Background warmup did not complete; will connect on first check.")

    async def _keep_warm_loop() -> None:
        while True:
            await asyncio.sleep(240)
            try:
                await intimcity.keep_warm()
            except Exception:
                logger.warning("Background keep-warm loop failed.")

    async def _crm_sync_loop() -> None:
        while True:
            try:
                await crm.sync_pending(access_repository)
            except Exception:
                logger.warning("Background CRM sync failed.")
            await asyncio.sleep(60)

    async def _waiting_loop() -> None:
        while True:
            try:
                await dispatch_waiting_reminders(bot, access_repository, active_checks)
            except Exception:
                logger.warning("Waiting-list reminder loop failed.")
            await asyncio.sleep(60)

    async def on_startup() -> None:
        nonlocal warmup_task, crm_sync_task, waiting_task, keep_warm_task
        gpt_analyzer.set_custom_emoji_ids(await load_custom_emoji_ids(bot))
        warmup_task = asyncio.create_task(_warmup_intimcity())
        keep_warm_task = asyncio.create_task(_keep_warm_loop())
        crm_sync_task = asyncio.create_task(_crm_sync_loop())
        waiting_task = asyncio.create_task(_waiting_loop())

    async def on_shutdown() -> None:
        if warmup_task is not None and not warmup_task.done():
            warmup_task.cancel()
        if crm_sync_task is not None and not crm_sync_task.done():
            crm_sync_task.cancel()
        if waiting_task is not None and not waiting_task.done():
            waiting_task.cancel()
        if keep_warm_task is not None and not keep_warm_task.done():
            keep_warm_task.cancel()
        recovery.stop()
        await intimcity.close()
        await close_void_http()
        await gpt_analyzer.close()
        access_repository.close()

    dp.startup.register(on_startup)
    dp.shutdown.register(on_shutdown)

    logger.info("Starting Telegram bot (allowed users: %d).", len(settings.allowed_user_ids))
    try:
        await dp.start_polling(bot)
    finally:
        await intimcity.close()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(run_bot(load_settings()))
