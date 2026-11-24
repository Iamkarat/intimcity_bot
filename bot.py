from __future__ import annotations

import asyncio
import html
import json
import logging
import os
import re
import secrets
import socket
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable

from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import CallbackQuery, FSInputFile, Message, TelegramObject

from config import Settings, load_settings
from keyboards import (
    comment_prompt_keyboard,
    confirm_status_keyboard,
    intro_keyboard,
    main_menu_keyboard,
    result_keyboard,
)
from services.intimcity import (
    MAX_COMMENT_LENGTH,
    CheckType,
    IntimCityAuthError,
    IntimCityError,
    IntimCityService,
    IntimCityTimeoutError,
    ManualVerificationRequiredError,
    RecordStatus,
    sanitize_site_comment,
)
from services.custom_emoji import load_custom_emoji_ids
from services.gpt_analysis import GPTAnalyzer
from services.parser import (
    CheckReport,
    TELEGRAM_MAX_MESSAGE_LEN,
    format_check_report,
    split_telegram_messages,
)
from services.void_lookup import VoidLookup
from states import CheckStates

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
# Prevent third-party HTTP/aiogram logs from printing sensitive tokens or user data
logging.getLogger("aiogram.event").setLevel(logging.WARNING)
logger = logging.getLogger("intimcity_bot")

WELCOME_TEXT = (
    "Здравствуйте! 👁️\n\n"
    "Добро пожаловать в PRESIDENT CHECK.\n\n"
    "Выберите тип проверки:"
)

RIDDLE_TEXT = (
    "🔒 Для доступа к боту отгадайте загадку:\n\n"
    "Жёлтый и сладкий внутри, в твёрдой чешуе снаружи, "
    "с зелёным хохолком на макушке. Что это?\n\n"
    "Напишите ответ одним словом:"
)

INTRO_TEXT = (
    "Добро пожаловать в <b>PRESIDENT SCORE</b>!\n\n"
    "Интеллектуальная система оценки рисков и анализа отзывов.\n\n"
    "<b>PRESIDENT FORUM</b> — закрытое тематическое комьюнити, "
    "обсуждения, обмен опытом и актуальная информация.\n\n"
    "<b>PRESIDENT SCHOOL</b> — образовательные материалы, практические "
    "рекомендации и основы личной безопасности.\n\n"
    "Для продолжения авторизуйтесь в боте."
)

MAX_ACTIVE_CONTEXTS = 50

# In-memory cache for Telegram welcome photo file_id keyed by (path, mtime_ns, size)
_WELCOME_PHOTO_CACHE: dict[tuple[str, int, int], str] = {}

router = Router()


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

    def remove(self, token: str) -> None:
        self._items.pop(token, None)


class AccessStore:
    """Stores numeric Telegram IDs that passed the access riddle."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._verified_ids: set[int] = self._load()

    def _load(self) -> set[int]:
        if not self._path.exists():
            return set()
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
            if isinstance(data, list):
                return {int(x) for x in data if isinstance(x, int)}
        except (OSError, ValueError, TypeError):
            pass
        return set()

    def is_verified(self, user_id: int) -> bool:
        return user_id in self._verified_ids

    def grant(self, user_id: int) -> None:
        self._verified_ids.add(user_id)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._path.write_text(
            json.dumps(sorted(self._verified_ids)),
            encoding="utf-8",
        )
        try:
            os.chmod(self._path, 0o600)
        except OSError:
            pass


class AllowedUsersMiddleware(BaseMiddleware):
    """Grants access to ALLOWED_USER_IDS immediately and to others after solving the riddle."""

    def __init__(
        self,
        allowed_user_ids: frozenset[int],
        access_store: AccessStore,
        access_answer: str,
        settings: Settings,
    ) -> None:
        self._allowed_user_ids = allowed_user_ids
        self._access_store = access_store
        self._access_answer = access_answer.strip().lower()
        self._settings = settings

    def _has_access(self, user_id: int) -> bool:
        return user_id in self._allowed_user_ids or self._access_store.is_verified(user_id)

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        user = data.get("event_from_user")
        if user is None:
            return None

        if self._has_access(user.id):
            return await handler(event, data)

        if isinstance(event, CallbackQuery):
            if event.data == "access:authorize":
                await event.answer()
                if event.message:
                    await event.message.answer(RIDDLE_TEXT)
                return None
            await event.answer("Сначала отгадайте загадку для доступа.", show_alert=True)
            if event.message:
                await event.message.answer(RIDDLE_TEXT)
            return None

        if isinstance(event, Message):
            answer = (event.text or "").strip().lower()
            if answer == self._access_answer:
                self._access_store.grant(user.id)
                await event.answer("✅ Верно! Доступ к боту открыт.")
                await _send_welcome(event, self._settings)
                return None

            if answer == "/start" or not answer:
                await event.answer(
                    INTRO_TEXT,
                    reply_markup=intro_keyboard(),
                    parse_mode="HTML",
                )
            else:
                await event.answer(f"❌ Неверно. Попробуйте ещё раз.\n\n{RIDDLE_TEXT}")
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


def validate_telegram_id(raw: str) -> str | None:
    text = raw.strip()
    if re.fullmatch(r"\d{5,15}", text) and int(text) > 0:
        return text
    return None


def format_error_response(error_text: str) -> str:
    return f"⚠️ Ошибка проверки\n\n{error_text}"


def format_combined_report(
    intimcity_text: str,
    analysis_text: str | None = None,
) -> str:
    sections = [html.escape(intimcity_text)]
    if analysis_text:
        sections.append(analysis_text)
    return "\n\n".join(sections)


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
        "Сохранить изменения в IntimCity?"
    )


async def _send_welcome(target: Message, settings: Settings) -> None:
    image_path = settings.welcome_image_path
    if image_path.is_file():
        stat = image_path.stat()
        if stat.st_size > 0:
            cache_key = (str(image_path), stat.st_mtime_ns, stat.st_size)
            cached_file_id = _WELCOME_PHOTO_CACHE.get(cache_key)
            if cached_file_id:
                try:
                    await target.answer_photo(
                        photo=cached_file_id,
                        caption=WELCOME_TEXT,
                        reply_markup=main_menu_keyboard(),
                    )
                    return
                except TelegramBadRequest:
                    _WELCOME_PHOTO_CACHE.pop(cache_key, None)

            try:
                sent = await target.answer_photo(
                    photo=FSInputFile(image_path),
                    caption=WELCOME_TEXT,
                    reply_markup=main_menu_keyboard(),
                )
                if sent and getattr(sent, "photo", None):
                    _WELCOME_PHOTO_CACHE[cache_key] = sent.photo[-1].file_id
                return
            except (OSError, TelegramBadRequest):
                logger.warning("Welcome image could not be sent; falling back to text.")
    await target.answer(WELCOME_TEXT, reply_markup=main_menu_keyboard())


async def _resolve_record_background(
    intimcity: IntimCityService,
    ctx: ActiveCheckContext,
    check_type: CheckType,
    query: str,
    before_ids: set[str],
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
) -> None:
    await state.clear()
    status_msg = await message.answer("⏳ Выполняю проверку, подождите...")

    lookup_text = None
    try:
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
                raise city_result
            report, before_ids = city_result
        formatted = format_check_report(report)
    except (
        ManualVerificationRequiredError,
        IntimCityTimeoutError,
        IntimCityAuthError,
        IntimCityError,
    ) as exc:
        formatted = format_error_response(str(exc))
        report = None
    except Exception:
        logger.exception("Unexpected error during check execution.")
        formatted = format_error_response(
            "Произошла внутренняя ошибка при обращении к сервису. Попробуйте позже."
        )
        report = None

    analysis_text = None
    if lookup_text is not None and report is not None and gpt_analyzer is not None:
        analysis_text = await gpt_analyzer.analyze(
            report,
            format_check_report(report),
            lookup_text,
        )
    if lookup_text is not None:
        formatted = format_combined_report(formatted, analysis_text)
    parse_mode = "HTML" if lookup_text is not None else None
    if report is None and lookup_text is None:
        await status_msg.edit_text(
            formatted, reply_markup=result_keyboard(check_type.value, can_mark=False)
        )
        return

    chunks = split_telegram_messages(formatted, max_len=TELEGRAM_MAX_MESSAGE_LEN)
    ctx = None
    markup = result_keyboard(check_type.value, can_mark=False)
    if report is not None:
        ctx = ActiveCheckContext(
            user_id=message.from_user.id if message.from_user else 0,
            chat_id=status_msg.chat.id,
            result_message_id=status_msg.message_id,
            report=report,
            before_ids=before_ids,
            is_multipart=len(chunks) > 1,
            secondary_lookup_text=lookup_text,
            analysis_text=analysis_text,
        )
        token = active_checks.put(ctx)
        markup = result_keyboard(check_type.value, token=token, can_mark=True)

    if len(chunks) == 1:
        await status_msg.edit_text(chunks[0], reply_markup=markup, parse_mode=parse_mode)
    else:
        await status_msg.edit_text(chunks[0], parse_mode=parse_mode)
        last_msg = status_msg
        for idx, chunk in enumerate(chunks[1:], start=1):
            is_last = idx == len(chunks) - 1
            last_msg = await message.answer(
                chunk,
                reply_markup=markup if is_last else None,
                parse_mode=parse_mode,
            )
        if ctx is not None:
            ctx.result_message_id = last_msg.message_id

    # Resolve record_id in background after user already received the result
    if ctx is not None:
        ctx.resolve_task = asyncio.create_task(
            _resolve_record_background(intimcity, ctx, check_type, query, before_ids)
        )


@router.message(CommandStart())
async def cmd_start(
    message: Message,
    state: FSMContext,
    settings: Settings,
) -> None:
    await state.clear()
    await _send_welcome(message, settings)


@router.callback_query(F.data == "action:main_menu")
async def cb_main_menu(
    callback: CallbackQuery,
    state: FSMContext,
    settings: Settings,
) -> None:
    await state.clear()
    await callback.answer()
    if callback.message:
        await _send_welcome(callback.message, settings)


@router.callback_query(F.data == "check:phone")
async def cb_check_phone(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await state.set_state(CheckStates.waiting_phone)
    await callback.answer()
    if callback.message:
        await callback.message.answer("Введите номер телефона для проверки:")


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
    secondary_lookup: VoidLookup | None = None,
    gpt_analyzer: GPTAnalyzer | None = None,
) -> None:
    phone = validate_phone(message.text or "")
    if phone is None:
        await message.answer(
            "Некорректный формат номера телефона.\n"
            "Введите номер в формате +79991234567:"
        )
        return
    await _execute_check(
        message,
        state,
        intimcity,
        active_checks,
        CheckType.PHONE,
        phone,
        secondary_lookup,
        gpt_analyzer,
    )


@router.message(CheckStates.waiting_telegram_id)
async def handle_telegram_id_input(
    message: Message,
    state: FSMContext,
    intimcity: IntimCityService,
    active_checks: ActiveCheckStore,
) -> None:
    telegram_id = validate_telegram_id(message.text or "")
    if telegram_id is None:
        await message.answer(
            "Некорректный Telegram ID.\n"
            "Введите числовой Telegram ID (только цифры):\n\n"
            "Узнать Telegram ID можно через @username_to_id_bot"
        )
        return
    await _execute_check(
        message, state, intimcity, active_checks, CheckType.TELEGRAM, telegram_id
    )


@router.callback_query(F.data.startswith("st:"))
async def cb_select_status(
    callback: CallbackQuery,
    state: FSMContext,
    intimcity: IntimCityService,
    active_checks: ActiveCheckStore,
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

    if ctx.resolve_task is not None and not ctx.resolve_task.done():
        await ctx.resolve_task

    # If background resolution missed the row due to a page reload race, retry once with a fresh reload
    if not ctx.report.record_id and ctx.before_ids is not None:
        record_id, record_ambiguous, searchn_url = await intimcity.resolve_record_id(
            check_type=CheckType(ctx.report.check_type),
            query_value=ctx.report.query,
            before_ids=ctx.before_ids,
            force_reload=True,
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

    if not ctx.report.record_id:
        await callback.answer(
            "Целевую запись невозможно однозначно определить на сайте IntimCity. "
            "Операция остановлена.",
            show_alert=True,
        )
        return

    await state.set_state(CheckStates.waiting_status_comment)
    await state.update_data(
        pending_token=token,
        pending_status=status.value,
        pending_comment="",
    )
    await callback.answer()

    if callback.message:
        if status == RecordStatus.GEMOR:
            await callback.message.answer(
                f"Выбран статус: {status.label}\n\n"
                "Для статуса «Геморы» сайт IntimCity требует указать комментарий "
                "с описанием инцидента.\nВведите комментарий:",
                reply_markup=comment_prompt_keyboard(allow_skip=False),
            )
        else:
            await callback.message.answer(
                f"Выбран статус: {status.label}\n\n"
                "Введите комментарий (пометку) или нажмите «Пропустить»:",
                reply_markup=comment_prompt_keyboard(allow_skip=True),
            )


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
            "Комментарий содержит только символы, которые не поддерживаются сайтом IntimCity.\n"
            "Введите текст буквами или цифрами:",
            reply_markup=comment_prompt_keyboard(allow_skip=status != RecordStatus.GEMOR),
        )
        return

    await state.set_state(CheckStates.confirming_status)
    await state.update_data(pending_comment=clean_comment)
    await message.answer(
        format_status_preview(status, clean_comment),
        reply_markup=confirm_status_keyboard(),
    )


@router.callback_query(F.data == "st_act:skip", CheckStates.waiting_status_comment)
async def cb_skip_comment(
    callback: CallbackQuery,
    state: FSMContext,
    active_checks: ActiveCheckStore,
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
    await callback.answer()

    preview = format_status_preview(status, "")
    if callback.message:
        await callback.message.edit_text(preview, reply_markup=confirm_status_keyboard())


@router.callback_query(F.data == "st_act:cancel")
async def cb_cancel_status(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await callback.answer("Отменено")
    if callback.message:
        try:
            await callback.message.edit_text("❌ Изменение статуса отменено.")
        except TelegramBadRequest:
            pass


@router.callback_query(F.data == "st_act:save", CheckStates.confirming_status)
async def cb_confirm_save_status(
    callback: CallbackQuery,
    state: FSMContext,
    bot: Bot,
    intimcity: IntimCityService,
    active_checks: ActiveCheckStore,
    gpt_analyzer: GPTAnalyzer | None = None,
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

    if callback.message:
        try:
            await callback.message.edit_text(
                "⏳ Сохраняю статус и проверяю на сайте IntimCity..."
            )
        except TelegramBadRequest:
            pass

    try:
        updated_report, status_note = await intimcity.apply_status_and_comment(
            check_type=check_type,
            query_value=ctx.report.query,
            record_id=ctx.report.record_id,
            status=status,
            comment=comment,
            searchn_url=ctx.report.searchn_url,
        )
    except (
        ManualVerificationRequiredError,
        IntimCityTimeoutError,
        IntimCityAuthError,
        IntimCityError,
    ) as exc:
        ctx.saving = False
        await state.clear()
        if callback.message:
            await callback.message.edit_text(
                f"⚠️ Не удалось сохранить статус:\n\n{exc}"
            )
        return
    except Exception:
        ctx.saving = False
        await state.clear()
        logger.exception("Unexpected error while saving status to IntimCity.")
        if callback.message:
            await callback.message.edit_text(
                "⚠️ Произошла внутренняя ошибка при сохранении статуса в IntimCity."
            )
        return

    # Success: mark saved, drop ephemeral context, clear FSM state (no history stored)
    ctx.saved = True
    ctx.saving = False
    active_checks.remove(token)
    await state.clear()

    final_report = updated_report or ctx.report
    updated_text = format_check_report(final_report, applied_status_note=status_note)
    if ctx.secondary_lookup_text is not None:
        analysis_text = ctx.analysis_text
        if gpt_analyzer is not None:
            refreshed = await gpt_analyzer.analyze(
                final_report,
                format_check_report(final_report),
                ctx.secondary_lookup_text,
            )
            if refreshed is not None:
                analysis_text = refreshed
        updated_text = format_combined_report(
            updated_text,
            analysis_text,
        )
    parse_mode = "HTML" if ctx.secondary_lookup_text is not None else None
    updated_chunks = split_telegram_messages(updated_text, max_len=TELEGRAM_MAX_MESSAGE_LEN)
    final_markup = result_keyboard(check_type.value, can_mark=False)

    # Update the original result message in Telegram
    if not ctx.is_multipart and len(updated_chunks) == 1:
        try:
            await bot.edit_message_text(
                chat_id=ctx.chat_id,
                message_id=ctx.result_message_id,
                text=updated_chunks[0],
                reply_markup=final_markup,
                parse_mode=parse_mode,
            )
        except TelegramBadRequest:
            logger.warning("Could not edit original result message text; sending fresh update.")
            await bot.send_message(
                chat_id=ctx.chat_id,
                text=updated_chunks[0],
                reply_markup=final_markup,
                parse_mode=parse_mode,
            )
    else:
        # Remove status buttons from the previous multipart result tail and send updated summary
        try:
            await bot.edit_message_reply_markup(
                chat_id=ctx.chat_id,
                message_id=ctx.result_message_id,
                reply_markup=final_markup,
            )
        except TelegramBadRequest:
            pass
        for idx, chunk in enumerate(updated_chunks):
            is_last = idx == len(updated_chunks) - 1
            await bot.send_message(
                chat_id=ctx.chat_id,
                text=chunk,
                reply_markup=final_markup if is_last else None,
                parse_mode=parse_mode,
            )

    if callback.message:
        try:
            await callback.message.edit_text(
                f"✅ Изменения сохранены и подтверждены на сайте IntimCity.\n\n{status_note}"
            )
        except TelegramBadRequest:
            pass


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

    access_store = AccessStore(settings.verified_users_path)
    middleware = AllowedUsersMiddleware(
        allowed_user_ids=settings.allowed_user_ids,
        access_store=access_store,
        access_answer=settings.access_answer,
        settings=settings,
    )
    secondary_lookup = VoidLookup(settings.void_api_token)
    gpt_analyzer = GPTAnalyzer(settings.openai_api_key, settings.openai_model)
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

    warmup_task: asyncio.Task[None] | None = None

    async def _warmup_intimcity() -> None:
        try:
            await intimcity.ensure_authenticated()
            logger.info("IntimCity browser session warmed up and ready.")
        except Exception:
            logger.warning("Background IntimCity warmup did not complete; will connect on first check.")

    async def on_startup() -> None:
        nonlocal warmup_task
        gpt_analyzer.set_custom_emoji_ids(await load_custom_emoji_ids(bot))
        warmup_task = asyncio.create_task(_warmup_intimcity())

    async def on_shutdown() -> None:
        if warmup_task is not None and not warmup_task.done():
            warmup_task.cancel()
        await intimcity.close()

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
