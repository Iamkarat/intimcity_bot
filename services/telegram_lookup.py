from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable
from typing import Any

from aiogram import Bot
from aiogram.types import Message, TelegramObject

SOURCE_BOT = "@presidenthelpyou_bot"
logger = logging.getLogger(__name__)


PHONE_PATTERN = re.compile(r"(?<!\d)(?:\+7|7|8)(?:[ \-().]*\d){10}(?!\d)")


class TelegramLookup:
    def __init__(self, bot: Bot) -> None:
        self._bot = bot
        self._send_lock = asyncio.Lock()
        self._phones: dict[tuple[int, int], str] = {}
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
                    self._phones[key] = phone
                    logger.info("Telegram lookup request delivered (message %s).", request.message_id)
                return await response
        except TimeoutError:
            logger.info("Telegram lookup timed out (request %s).", key[1] if key else "not sent")
            return "Второй источник не прислал ответ, который удалось сопоставить с номером."
        except Exception as exc:
            logger.warning("Telegram lookup failed (%s).", type(exc).__name__)
            return "Второй источник сейчас недоступен."
        finally:
            if key is not None:
                self._pending.pop(key, None)
                self._phones.pop(key, None)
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
        ):
            text = (event.text or event.caption or "").strip()
            async with self._send_lock:
                key = None
                if reply is not None:
                    key = (event.chat.id, reply.message_id)
                elif text:
                    numbers = {"+7" + re.sub(r"\D", "", n)[-10:] for n in PHONE_PATTERN.findall(text)}
                    if len(numbers) == 1:
                        matches = [k for k, phone in self._phones.items()
                                   if k[0] == event.chat.id and phone in numbers]
                        if len(matches) == 1:
                            key = matches[0]
                response = self._pending.get(key) if key else None
                logger.info("Telegram lookup incoming: type=%s reply=%s matched=%s.",
                            event.content_type, reply is not None, response is not None)
                if text and response is not None and not response.done():
                    response.set_result(text)
        return None
