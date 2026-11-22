from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from aiogram import Bot
from aiogram.types import Message, TelegramObject

SOURCE_BOT = "@presidenthelpyou_bot"
logger = logging.getLogger(__name__)


class TelegramLookup:
    def __init__(self, bot: Bot) -> None:
        self._bot = bot
        self._send_lock = asyncio.Lock()
        self._pending: dict[tuple[int, int], asyncio.Future[str]] = {}

    async def check(self, phone: str) -> str:
        key = None
        response = asyncio.get_running_loop().create_future()
        try:
            async with asyncio.timeout(25):
                async with self._send_lock:
                    request = await self._bot.send_message(chat_id=SOURCE_BOT, text=phone)
                    key = (request.chat.id, request.message_id)
                    self._pending[key] = response
                return await response
        except TimeoutError:
            return "Второй источник не прислал привязанный к запросу ответ вовремя."
        except Exception as exc:
            logger.warning("Telegram lookup failed (%s).", type(exc).__name__)
            return "Второй источник сейчас недоступен."
        finally:
            if key is not None:
                self._pending.pop(key, None)
            if not response.done():
                response.cancel()

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        if not isinstance(event, Message) or not event.from_user or not event.from_user.is_bot:
            return await handler(event, data)

        sender = event.from_user
        reply = event.reply_to_message
        if (
            event.chat.type == "private"
            and event.chat.id == sender.id
            and (sender.username or "").casefold() == SOURCE_BOT[1:]
            and reply is not None
            and reply.from_user is not None
            and reply.from_user.id == self._bot.id
        ):
            text = (event.text or event.caption or "").strip()
            if text:
                async with self._send_lock:
                    response = self._pending.get((event.chat.id, reply.message_id))
                    if response is not None and not response.done():
                        response.set_result(text)
        return None
