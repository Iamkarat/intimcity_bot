from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Awaitable, Callable
from typing import Any

import aiohttp

SOURCE_NAME = "VOID API"
API_URL = "https://api.void.ltd/v2/search/phone"
logger = logging.getLogger(__name__)

Response = tuple[int, Any]
Requester = Callable[[str, str], Awaitable[Response]]


async def _request_phone(token: str, phone: str) -> Response:
    timeout = aiohttp.ClientTimeout(total=65)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.post(API_URL, json={"token": token, "phone": phone}) as response:
            try:
                payload = await response.json(content_type=None)
            except (aiohttp.ContentTypeError, json.JSONDecodeError):
                payload = {"error": "Сервис вернул некорректный ответ."}
            return response.status, payload


def _format_data(data: Any) -> str:
    if isinstance(data, str):
        return data.strip() or "Ничего не найдено."
    if isinstance(data, dict):
        for key in ("text", "result", "message"):
            value = data.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    if data in (None, {}, []):
        return "Ничего не найдено."
    return json.dumps(data, ensure_ascii=False, indent=2, default=str)


class VoidLookup:
    def __init__(self, token: str, requester: Requester | None = None) -> None:
        self._token = token.strip()
        self._requester = requester or _request_phone

    async def check(self, phone: str) -> str:
        if not self._token:
            return "API второго источника не настроен."
        api_phone = re.sub(r"\D", "", phone)
        try:
            status, payload = await self._requester(self._token, api_phone)
        except asyncio.TimeoutError:
            logger.warning("VOID API phone lookup timed out.")
            return "Второй источник не завершил поиск вовремя."
        except aiohttp.ClientError as exc:
            logger.warning("VOID API phone lookup failed (%s).", type(exc).__name__)
            return "Второй источник сейчас недоступен."

        if not isinstance(payload, dict):
            logger.warning("VOID API returned a non-object response (status=%s).", status)
            return "Второй источник вернул некорректный ответ."

        if status == 401:
            return "Ключ API второго источника недействителен."
        if status == 403:
            if payload.get("code") == "ip_not_allowed":
                return "IP-адрес Amvera не разрешён в настройках второго источника."
            return "Доступ ко второму источнику запрещён."
        if status == 429:
            return "Превышен лимит запросов второго источника."
        if status >= 400 or payload.get("ok") is False:
            error = payload.get("error")
            return str(error).strip() if error else "Второй источник вернул ошибку."

        logger.info("VOID API phone lookup completed (status=%s).", status)
        return _format_data(payload.get("data"))
