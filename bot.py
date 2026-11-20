from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import socket
from pathlib import Path
from typing import Any, Awaitable, Callable

from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.filters import CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import CallbackQuery, Message, TelegramObject

from config import Settings, load_settings
from keyboards import main_menu_keyboard, result_keyboard
from services.intimcity import (
    CheckType,
    IntimCityAuthError,
    IntimCityError,
    IntimCityService,
    IntimCityTimeoutError,
    ManualVerificationRequiredError,
)
from states import CheckStates

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
# Prevent third-party HTTP/aiogram logs from printing sensitive tokens or user data
logging.getLogger("aiogram.event").setLevel(logging.WARNING)
logger = logging.getLogger("intimcity_bot")

WELCOME_TEXT = (
    "Здравствуйте! 👋\n\n"
    "Добро пожаловать в систему проверки.\n\n"
    "Выберите тип проверки:"
)

RIDDLE_TEXT = (
    "🔒 Для доступа к боту отгадайте загадку:\n\n"
    "Жёлтый и сладкий внутри, в твёрдой чешуе снаружи, "
    "с зелёным хохолком на макушке. Что это?\n\n"
    "Напишите ответ одним словом:"
)

MAX_RESULT_CHARS = 3500

router = Router()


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
    def __init__(
        self,
        allowed_user_ids: frozenset[int],
        access_store: AccessStore,
        access_answer: str,
    ) -> None:
        self._allowed_user_ids = allowed_user_ids
        self._access_store = access_store
        self._access_answer = access_answer.strip().lower()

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
            await event.answer("Сначала отгадайте загадку для доступа.", show_alert=True)
            if event.message:
                await event.message.answer(RIDDLE_TEXT)
            return None

        if isinstance(event, Message):
            answer = (event.text or "").strip().lower()
            if answer == self._access_answer:
                self._access_store.grant(user.id)
                await event.answer("✅ Верно! Доступ к боту открыт.")
                await event.answer(WELCOME_TEXT, reply_markup=main_menu_keyboard())
                return None

            if answer == "/start" or not answer:
                await event.answer(RIDDLE_TEXT)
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


def validate_mamba_id(raw: str) -> str | None:
    text = raw.strip()
    if re.fullmatch(r"\d{1,10}", text) and int(text) > 0:
        return text
    return None


def format_success_response(check_type: CheckType, query: str, answer: str) -> str:
    clean_answer = answer.strip()
    if len(clean_answer) > MAX_RESULT_CHARS:
        clean_answer = clean_answer[:MAX_RESULT_CHARS].rstrip() + "\n… [ответ сокращён]"
    return (
        "🔎 Результат проверки\n\n"
        f"Тип: {check_type.label}\n\n"
        f"Запрос: {query}\n\n"
        "Статус: Проверка завершена\n\n"
        "Ответ системы:\n"
        f"{clean_answer}"
    )


def format_error_response(check_type: CheckType, query: str, error_text: str) -> str:
    return (
        "🔎 Результат проверки\n\n"
        f"Тип: {check_type.label}\n\n"
        f"Запрос: {query}\n\n"
        "Статус: Ошибка проверки\n\n"
        "Ответ системы:\n"
        f"{error_text}"
    )


async def _execute_check(
    message: Message,
    state: FSMContext,
    intimcity: IntimCityService,
    check_type: CheckType,
    query: str,
) -> None:
    await state.clear()
    status_msg = await message.answer("⏳ Выполняю проверку, подождите...")

    try:
        system_answer = await intimcity.check(check_type, query)
        reply_text = format_success_response(check_type, query, system_answer)
    except ManualVerificationRequiredError as exc:
        reply_text = format_error_response(check_type, query, str(exc))
    except IntimCityTimeoutError as exc:
        reply_text = format_error_response(check_type, query, str(exc))
    except IntimCityAuthError as exc:
        reply_text = format_error_response(check_type, query, str(exc))
    except IntimCityError as exc:
        reply_text = format_error_response(check_type, query, str(exc))
    except Exception:
        logger.exception("Unexpected error during check execution.")
        reply_text = format_error_response(
            check_type,
            query,
            "Произошла внутренняя ошибка при обращении к сервису. Попробуйте позже.",
        )

    await status_msg.edit_text(
        reply_text,
        reply_markup=result_keyboard(check_type.value),
    )


@router.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer(WELCOME_TEXT, reply_markup=main_menu_keyboard())


@router.callback_query(F.data == "action:main_menu")
async def cb_main_menu(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await callback.answer()
    if callback.message:
        await callback.message.answer(WELCOME_TEXT, reply_markup=main_menu_keyboard())


@router.callback_query(F.data == "check:phone")
async def cb_check_phone(callback: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(CheckStates.waiting_phone)
    await callback.answer()
    if callback.message:
        await callback.message.answer("Введите номер телефона для проверки:")


@router.callback_query(F.data == "check:telegram")
async def cb_check_telegram(callback: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(CheckStates.waiting_telegram_id)
    await callback.answer()
    if callback.message:
        await callback.message.answer("Введите числовой Telegram ID:")


@router.callback_query(F.data == "check:mamba")
async def cb_check_mamba(callback: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(CheckStates.waiting_mamba_id)
    await callback.answer()
    if callback.message:
        await callback.message.answer("Введите Мамба ID:")


@router.message(CheckStates.waiting_phone)
async def handle_phone_input(
    message: Message,
    state: FSMContext,
    intimcity: IntimCityService,
) -> None:
    phone = validate_phone(message.text or "")
    if phone is None:
        await message.answer(
            "Некорректный формат номера телефона.\n"
            "Введите номер в формате +79991234567:"
        )
        return
    await _execute_check(message, state, intimcity, CheckType.PHONE, phone)


@router.message(CheckStates.waiting_telegram_id)
async def handle_telegram_id_input(
    message: Message,
    state: FSMContext,
    intimcity: IntimCityService,
) -> None:
    telegram_id = validate_telegram_id(message.text or "")
    if telegram_id is None:
        await message.answer(
            "Некорректный Telegram ID.\n"
            "Введите числовой Telegram ID (только цифры):"
        )
        return
    await _execute_check(message, state, intimcity, CheckType.TELEGRAM, telegram_id)


@router.message(CheckStates.waiting_mamba_id)
async def handle_mamba_id_input(
    message: Message,
    state: FSMContext,
    intimcity: IntimCityService,
) -> None:
    mamba_id = validate_mamba_id(message.text or "")
    if mamba_id is None:
        await message.answer(
            "Некорректный Мамба ID.\n"
            "Введите числовой Мамба ID (только цифры, до 10 знаков):"
        )
        return
    await _execute_check(message, state, intimcity, CheckType.MAMBA, mamba_id)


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
    )
    dp.message.middleware(middleware)
    dp.callback_query.middleware(middleware)
    dp.include_router(router)

    intimcity = IntimCityService(settings)
    dp["intimcity"] = intimcity

    async def on_shutdown() -> None:
        await intimcity.close()

    dp.shutdown.register(on_shutdown)

    logger.info("Starting Telegram bot (allowed users: %d).", len(settings.allowed_user_ids))
    try:
        await dp.start_polling(bot)
    finally:
        await intimcity.close()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(run_bot(load_settings()))
