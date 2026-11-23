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
MAX_REPORT_LENGTH = 3500
MAX_LIST_ITEMS = 8
logger = logging.getLogger(__name__)

Response = tuple[int, Any]
Requester = Callable[[str, str], Awaitable[Response]]

FIELD_LABELS = {
    "phone": "📞 Телефон",
    "phones": "📞 Телефоны",
    "name": "👤 Имя",
    "full_name": "👤 ФИО",
    "fullname": "👤 ФИО",
    "first_name": "Имя",
    "firstname": "Имя",
    "last_name": "Фамилия",
    "lastname": "Фамилия",
    "middle_name": "Отчество",
    "middlename": "Отчество",
    "birth_date": "🎂 Дата рождения",
    "birthdate": "🎂 Дата рождения",
    "birthday": "🎂 Дата рождения",
    "dob": "🎂 Дата рождения",
    "age": "Возраст",
    "email": "✉️ Email",
    "emails": "✉️ Email",
    "address": "📍 Адрес",
    "addresses": "📍 Адреса",
    "city": "Город",
    "region": "Регион",
    "country": "Страна",
    "operator": "Оператор",
    "carrier": "Оператор",
    "telegram": "Telegram",
    "username": "Username",
    "usernames": "Usernames",
    "vk": "VK",
    "whatsapp": "WhatsApp",
    "inn": "ИНН",
    "snils": "СНИЛС",
    "passport": "Паспорт",
    "source": "Источник",
    "sources": "Источники",
}

SKIPPED_FIELDS = {
    "id",
    "_id",
    "ok",
    "status",
    "code",
    "elapsed",
    "elapsed_ms",
    "duration",
    "duration_ms",
    "price",
    "cost",
    "charged",
    "balance",
    "request_id",
    "query",
}


async def _request_phone(token: str, phone: str) -> Response:
    timeout = aiohttp.ClientTimeout(total=65)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.post(API_URL, json={"token": token, "phone": phone}) as response:
            try:
                payload = await response.json(content_type=None)
            except (aiohttp.ContentTypeError, json.JSONDecodeError):
                payload = {"error": "Сервис вернул некорректный ответ."}
            return response.status, payload


def _label(key: Any) -> str:
    text = str(key).strip()
    normalized = text.casefold().replace("-", "_").replace(" ", "_")
    return FIELD_LABELS.get(normalized, text.replace("_", " ").strip().capitalize())


def _scalar(value: Any) -> str:
    if isinstance(value, bool):
        return "да" if value else "нет"
    return str(value).strip()


def _append_value(lines: list[str], key: Any, value: Any, indent: str = "") -> None:
    normalized = str(key).casefold().replace("-", "_").replace(" ", "_")
    if normalized in SKIPPED_FIELDS or value in (None, "", [], {}):
        return

    label = _label(key)
    if isinstance(value, dict):
        lines.append(f"{indent}{label}:")
        for nested_key, nested_value in value.items():
            _append_value(lines, nested_key, nested_value, indent + "  ")
        return

    if isinstance(value, list):
        visible = value[:MAX_LIST_ITEMS]
        if all(not isinstance(item, (dict, list)) for item in visible):
            text = ", ".join(_scalar(item) for item in visible if item not in (None, ""))
            if text:
                suffix = f" (+{len(value) - len(visible)})" if len(value) > len(visible) else ""
                lines.append(f"{indent}{label}: {text}{suffix}")
            return
        lines.append(f"{indent}{label}:")
        for index, item in enumerate(visible, start=1):
            if isinstance(item, dict):
                lines.append(f"{indent}  {index}.")
                for nested_key, nested_value in item.items():
                    _append_value(lines, nested_key, nested_value, indent + "     ")
            else:
                lines.append(f"{indent}  {index}. {_scalar(item)}")
        if len(value) > len(visible):
            lines.append(f"{indent}  …ещё {len(value) - len(visible)}")
        return

    text = _scalar(value)
    if text:
        lines.append(f"{indent}{label}: {text[:500]}")


def _format_data(data: Any) -> str:
    if isinstance(data, str):
        return data.strip() or "Ничего не найдено."
    if data in (None, {}, []):
        return "Ничего не найдено."

    if isinstance(data, dict):
        for key in ("text", "message", "result"):
            value = data.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()[:MAX_REPORT_LENGTH]
        lines: list[str] = ["🔎 Результат поиска"]
        for key, value in data.items():
            _append_value(lines, key, value)
    elif isinstance(data, list):
        lines = ["🔎 Результат поиска"]
        _append_value(lines, "Найденные записи", data)
    else:
        return _scalar(data)[:MAX_REPORT_LENGTH]

    report = "\n".join(lines)
    if len(report) > MAX_REPORT_LENGTH:
        report = report[: MAX_REPORT_LENGTH - 25].rstrip() + "\n…часть данных скрыта"
    return report if len(lines) > 1 else "Ничего не найдено."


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
