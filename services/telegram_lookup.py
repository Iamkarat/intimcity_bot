from __future__ import annotations

import asyncio
import logging
import os
import re
from collections.abc import Awaitable, Callable
from typing import Any

from aiogram import Bot
from aiogram.types import Message, TelegramObject

SOURCE_BOT = "@presidenthelpyou_bot"
logger = logging.getLogger(__name__)
PHONE = re.compile(r"(?<!\d)(?:\+7|7|8)(?:[ ().-]*\d){10}(?!\d)")
PROMPT = re.compile(r"(введ|пришл|отправ|укаж|встав).{0,80}(номер|телефон)", re.I | re.S)


def label(text: str) -> str:
    return re.sub(r"^[^а-яёa-z]+", "", text.casefold()).strip()


class TelegramLookup:
    def __init__(self, bot: Bot) -> None:
        self._bot = bot
        self._dialog = asyncio.Lock()
        self._inbox: asyncio.Queue[Message] | None = None
        self._session = os.getenv("LOOKUP_TG_SESSION", "").strip()

    async def check(self, phone: str) -> str:
        if not re.fullmatch(r"\+7\d{10}", phone):
            return "Ожидается номер в формате +79991234567."
        try:
            async with asyncio.timeout(120):
                async with self._dialog:
                    if self._session:
                        return await self._account_search(phone)
                    self._inbox = asyncio.Queue()
                    try:
                        return await self._direct_search(phone)
                    finally:
                        self._inbox = None
        except TimeoutError:
            return "Второй источник не завершил поиск вовремя."
        except Exception as exc:
            logger.warning("Telegram lookup failed (%s).", type(exc).__name__)
            return "Второй источник сейчас недоступен."

    async def _direct_search(self, phone: str) -> str:
        assert self._inbox is not None

        async def next_message(sent: Message, accepts: Callable[[Message], bool]) -> Message:
            async with asyncio.timeout(25):
                while True:
                    msg = await self._inbox.get()
                    reply = msg.reply_to_message
                    if msg.chat.id != sent.chat.id or msg.message_id <= sent.message_id:
                        continue
                    if reply and reply.message_id != sent.message_id:
                        continue
                    if accepts(msg):
                        return msg

        sent = await self._bot.send_message(SOURCE_BOT, "/start")
        welcome = await next_message(sent, lambda m: bool(m.text or m.reply_markup))
        buttons = [b for row in getattr(welcome.reply_markup, "inline_keyboard", []) for b in row]
        if any(label(b.text) in {"поиск", "старт"} for b in buttons):
            return "Для кнопки второго источника требуется подключить отдельный Telegram-аккаунт."

        # A plain keyboard button sends its exact label as chat text.
        sent = await self._bot.send_message(SOURCE_BOT, "🧩 Поиск")
        await next_message(sent, lambda m: bool(PROMPT.search(m.text or "")))
        sent = await self._bot.send_message(SOURCE_BOT, phone)

        def is_result(msg: Message) -> bool:
            text = msg.text or msg.caption or ""
            numbers = {"+7" + re.sub(r"\D", "", n)[-10:] for n in PHONE.findall(text)}
            return bool(text and (msg.reply_to_message or numbers == {phone}))

        result = await next_message(sent, is_result)
        return result.text or result.caption or ""

    async def _account_search(self, phone: str) -> str:
        from telethon import TelegramClient
        from telethon.sessions import StringSession

        client = TelegramClient(StringSession(self._session), int(os.environ["LOOKUP_TG_API_ID"]),
                                os.environ["LOOKUP_TG_API_HASH"], flood_sleep_threshold=0)
        try:
            await client.connect()
            if not await client.is_user_authorized():
                return "Нужна авторизация отдельного Telegram-аккаунта."
            peer = await client.get_entity(SOURCE_BOT)
            if not peer.bot:
                return "Источник недоступен."
            async with client.conversation(peer, timeout=25) as dialog:
                start = await dialog.send_message("/start")
                menu = await dialog.get_response(start)

                def find_button(message, name):
                    return next((b for row in message.buttons or [] for b in row
                                 if label(b.text) == name), None)

                async def after_click(message, name, ready):
                    button = find_button(message, name)
                    if button is None:
                        raise ValueError("Expected menu button missing")
                    await button.click()
                    async with asyncio.timeout(25):
                        while True:
                            recent = await client.get_messages(peer, limit=12)
                            for item in reversed(recent):
                                if not item.out and item.id >= message.id and ready(item):
                                    return item
                            await asyncio.sleep(1)

                if find_button(menu, "поиск") is None and find_button(menu, "старт"):
                    menu = await after_click(menu, "старт", lambda m: find_button(m, "поиск"))
                await after_click(menu, "поиск", lambda m: PROMPT.search(m.raw_text or ""))
                sent = await dialog.send_message(phone)
                async with asyncio.timeout(35):
                    while True:
                        result = await dialog.get_response(sent)
                        text = (result.raw_text or "").strip()
                        if result.reply_to_msg_id not in (None, sent.id) or not text:
                            continue
                        if re.fullmatch(r"(ищу|подождите|поиск|обрабатываю)[\s.…!]*", text, re.I):
                            continue
                        return text
        finally:
            await client.disconnect()

    async def __call__(self, handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
                       event: TelegramObject, data: dict[str, Any]) -> Any:
        if not isinstance(event, Message) or not event.from_user or not event.from_user.is_bot:
            return await handler(event, data)
        sender = event.from_user
        if (self._inbox is not None and event.chat.type == "private" and event.chat.id == sender.id
                and (sender.username or "").casefold() == SOURCE_BOT[1:]):
            self._inbox.put_nowait(event)
        return None
