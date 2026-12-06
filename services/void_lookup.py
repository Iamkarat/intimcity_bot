from __future__ import annotations

import asyncio
import html
import json
import logging
import re
from collections.abc import Awaitable, Callable
from datetime import date, datetime
from typing import Any

import aiohttp

SOURCE_NAME = "VOID API"
API_URL = "https://api.void.ltd/v2/search/phone"
BALANCE_URL = "https://api.void.ltd/v2/balance"
TELEGRAM_URL = "https://api.void.ltd/v2/social/telegram"
logger = logging.getLogger(__name__)

Response = tuple[int, Any]
Requester = Callable[[str, str], Awaitable[Response]]

FIELD_LABELS = {
    "type": "Тип результата",
    "names": "Имена",
    "full_name": "ФИО",
    "possible_names": "Возможные имена",
    "birth_dates": "Даты рождения",
    "birth_date": "Дата рождения",
    "age": "Возраст",
    "phones": "Телефоны",
    "phone": "Телефон",
    "mobile_phone": "Мобильный телефон",
    "carrier": "Оператор",
    "region": "Регион",
    "country": "Страна",
    "passport": "Паспорт",
    "passports": "Паспорта",
    "telegram_id": "Telegram ID",
    "login": "Логин",
    "link": "Ссылка",
    "max_id": "MAX ID",
    "address": "Адрес",
    "email": "Email",
    "emails": "Email",
    "source": "Источник",
}
SECRET_FIELDS = {"token", "api_key", "apikey", "access_token"}


_HTTP: aiohttp.ClientSession | None = None


async def _http_session() -> aiohttp.ClientSession:
    global _HTTP
    if _HTTP is None or _HTTP.closed:
        _HTTP = aiohttp.ClientSession()
    return _HTTP


async def close_http() -> None:
    global _HTTP
    if _HTTP is not None and not _HTTP.closed:
        await _HTTP.close()
    _HTTP = None


async def _request_phone(token: str, phone: str) -> Response:
    session = await _http_session()
    async with session.post(
        API_URL,
        json={"token": token, "phone": phone},
        timeout=aiohttp.ClientTimeout(total=65),
    ) as response:
        try:
            payload = await response.json(content_type=None)
        except (aiohttp.ContentTypeError, json.JSONDecodeError):
            payload = {"error": "Сервис вернул некорректный ответ."}
        return response.status, payload


async def _request_telegram(token: str, username: str) -> Response:
    session = await _http_session()
    async with session.post(
        TELEGRAM_URL,
        json={"token": token, "username": username},
        timeout=aiohttp.ClientTimeout(total=30),
    ) as response:
        try:
            payload = await response.json(content_type=None)
        except (aiohttp.ContentTypeError, json.JSONDecodeError):
            payload = {}
        return response.status, payload


def _telegram_phone(payload: Any, username: str) -> str | None:
    """Own phone of the Telegram account; contacts.contacts are other people."""
    if not isinstance(payload, dict) or payload.get("ok") is not True:
        return None
    data = payload.get("data")
    if not isinstance(data, dict):
        return None
    accounts = [item for item in data.get("accounts") or [] if isinstance(item, dict)]
    wanted = username.casefold()
    accounts.sort(key=lambda item: str(item.get("username") or "").casefold() != wanted)
    for account in accounts:
        contacts = account.get("contacts")
        if not isinstance(contacts, dict):
            continue
        for value in _iter_strings(contacts.get("phones")):
            digits = re.sub(r"\D", "", value)
            if 10 <= len(digits) <= 15:
                return digits
    return None


def _iter_strings(value: Any) -> list[str]:
    if value in (None, "", [], {}):
        return []
    if isinstance(value, str):
        return [value.strip()] if value.strip() else []
    if isinstance(value, (int, float)):
        return [str(value)]
    if isinstance(value, list):
        result: list[str] = []
        for item in value:
            result.extend(_iter_strings(item))
        return result
    if isinstance(value, dict):
        for key in ("value", "name", "full_name", "number", "phone", "login", "link"):
            if key in value:
                return _iter_strings(value[key])
    return []


def _unique(values: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for value in values:
        cleaned = re.sub(r"\s+", " ", value).strip(" ,;")
        key = cleaned.casefold()
        if cleaned and key not in seen:
            seen.add(key)
            result.append(cleaned)
    return result


def _collect(objects: list[dict[str, Any]], *keys: str) -> list[str]:
    values: list[str] = []
    for obj in objects:
        for key in keys:
            values.extend(_iter_strings(obj.get(key)))
    return _unique(values)


def _parse_birth_date(value: str) -> date | None:
    cleaned = value.strip()
    for pattern in ("%d.%m.%Y", "%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y"):
        try:
            parsed = datetime.strptime(cleaned, pattern).date()
            if date(1900, 1, 1) <= parsed <= date.today():
                return parsed
        except ValueError:
            continue
    return None


def _age(birth_date: date) -> int:
    today = date.today()
    return today.year - birth_date.year - (
        (today.month, today.day) < (birth_date.month, birth_date.day)
    )


def _best_name(values: list[str]) -> str | None:
    plausible = [
        value for value in _unique(values)
        if 2 <= len(value.split()) <= 5 and not re.fullmatch(r"[\d+(). -]+", value)
    ]
    if not plausible:
        return None
    best = max(plausible, key=lambda value: (len(value.split()), len(value)))
    best_parts = {part.casefold() for part in best.split()}
    if any(
        not {part.casefold() for part in value.split()}.issubset(best_parts)
        for value in plausible
    ):
        return None
    return best


def _one_or_conflict(values: list[str]) -> str | None:
    unique = _unique(values)
    if not unique:
        return None
    if len(unique) == 1:
        return unique[0]
    return "Есть противоречия"


def _confirmed_contact(
    groups: list[dict[str, Any]],
    service: str,
    fields: tuple[str, ...],
) -> str | None:
    values: list[str] = []
    for group in groups:
        source = str(group.get("source") or "").casefold()
        if service not in source:
            continue
        records = group.get("records")
        if not isinstance(records, list):
            continue
        for record in records:
            if not isinstance(record, dict):
                continue
            for field in fields:
                values.extend(_iter_strings(record.get(field)))
    unique = _unique(values)
    return ", ".join(unique) if unique else None


def _field_label(key: str) -> str:
    return FIELD_LABELS.get(key, key.replace("_", " ").strip().capitalize())


def _format_full_value(value: Any) -> str:
    if value is None:
        return "Нет данных"
    if isinstance(value, bool):
        return "Да" if value else "Нет"
    if isinstance(value, (str, int, float)):
        text = str(value).strip()
        return html.escape(text, quote=False) if text else "Нет данных"
    if isinstance(value, list):
        if not value:
            return "Нет данных"
        if all(not isinstance(item, (dict, list)) for item in value):
            return ", ".join(_format_full_value(item) for item in value)
        return "\n".join(
            f"  {index}. {_format_full_value(item)}"
            for index, item in enumerate(value, start=1)
        )
    if isinstance(value, dict):
        if not value:
            return "Нет данных"
        return "\n".join(
            f"  <b>{html.escape(_field_label(str(key)), quote=False)}:</b> "
            f"{_format_full_value(item)}"
            for key, item in value.items()
            if str(key).casefold() not in SECRET_FIELDS
        )
    return html.escape(str(value), quote=False)


def _format_object_fields(obj: dict[str, Any], prefix: str = "• ") -> list[str]:
    lines: list[str] = []
    for key, value in obj.items():
        if str(key).casefold() in SECRET_FIELDS:
            continue
        label = html.escape(_field_label(str(key)), quote=False)
        lines.append(f"{prefix}<b>{label}:</b> {_format_full_value(value)}")
    return lines



_CHECK_COUNT_KEYS = {
    "requests",
    "request",
    "request_count",
    "requestcount",
    "total_requests",
    "searches",
    "search",
    "search_count",
    "searchcount",
    "queries",
    "query",
    "query_count",
    "querycount",
    "checks",
    "check",
    "check_count",
    "checkcount",
    "total_checks",
    "lookups",
    "lookup",
    "lookup_count",
    "lookupcount",
    "views",
    "view_count",
    "interested",
    "interest",
    "interested_count",
    "times_checked",
    "checked_count",
    "интересовались",
    "запросов",
    "запросы",
    "запрос",
    "проверок",
    "проверки",
    "количество_запросов",
    "количество_проверок",
    "кол_во_запросов",
    "кол_во_проверок",
}
_DOSSIER_STRUCTURE_KEYS = {"summary", "groups", "found", "sources", "type", "records"}
_CHECK_PHRASES = (
    re.compile(r"интересова\w*\s*[:\-]?\s*(\d+)", re.IGNORECASE),
    re.compile(r"количеств[оа]\s+запрос\w*\s*[:\-]?\s*(\d+)", re.IGNORECASE),
    re.compile(r"количеств[оа]\s+проверок\s*[:\-]?\s*(\d+)", re.IGNORECASE),
    re.compile(r"запрос(?:ов|ы|а)?\s*[:\-]\s*(\d+)", re.IGNORECASE),
    re.compile(r"(\d+)\s+запрос", re.IGNORECASE),
    re.compile(r"проверял\w*\s+(\d+)\s+раз", re.IGNORECASE),
    re.compile(r"(\d+)\s+раз\w*\s+проверял", re.IGNORECASE),
)


def _norm_key(key: str) -> str:
    return re.sub(r"[\s\-]+", "_", str(key).strip().casefold())


def _is_check_key(key: str) -> bool:
    normalized = _norm_key(key)
    if normalized in _CHECK_COUNT_KEYS:
        return True
    if any(
        part in normalized
        for part in ("phone", "age", "year", "date", "found", "source", "record", "passport")
    ):
        return False
    return any(
        part in normalized
        for part in ("request", "search", "quer", "lookup", "interest", "запрос", "интерес", "искал")
    )


def _phrase_count(text: str) -> int | None:
    for pattern in _CHECK_PHRASES:
        match = pattern.search(text)
        if match:
            return int(match.group(1))
    return None


def _collapse_counts(values: list[int]) -> int | None:
    """One repeated total stays as-is. Different per-source totals are added."""
    if not values:
        return None
    if len(set(values)) == 1:
        return values[0]
    return sum(values)


def _as_count(value: Any, depth: int = 0) -> int | None:
    if depth > 4 or isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float) and value >= 0 and value.is_integer():
        return int(value)
    if isinstance(value, str):
        text = value.strip()
        if re.fullmatch(r"\d+", text):
            return int(text)
        return _phrase_count(text)
    if isinstance(value, dict):
        for key in ("total", "count", "value", "all", "sum"):
            if key in value:
                parsed = _as_count(value[key], depth + 1)
                if parsed is not None:
                    return parsed
        return _count_in_mapping(value, depth + 1)
    if isinstance(value, list):
        numbers = [_as_count(item, depth + 1) for item in value]
        parsed = [item for item in numbers if item is not None]
        if parsed and len(parsed) == len(value):
            return sum(parsed)
    return None


def _count_in_mapping(obj: dict[str, Any], depth: int = 0) -> int | None:
    if depth > 4:
        return None
    for key, value in obj.items():
        if not _is_check_key(str(key)):
            continue
        parsed = _as_count(value, depth + 1)
        if parsed is not None:
            return parsed
    for key, value in obj.items():
        if _is_check_key(str(key)) or _norm_key(key) in _DOSSIER_STRUCTURE_KEYS:
            continue
        if isinstance(value, str):
            parsed = _phrase_count(value)
            if parsed is not None:
                return parsed
        elif isinstance(value, dict):
            parsed = _count_in_mapping(value, depth + 1)
            if parsed is not None:
                return parsed
    return None


def _group_checked_times(group: dict[str, Any]) -> int | None:
    meta = {key: value for key, value in group.items() if key != "records"}
    group_count = _count_in_mapping(meta)
    if group_count is not None:
        return group_count
    records = group.get("records")
    if not isinstance(records, list):
        return None
    record_counts: list[int] = []
    for record in records:
        if not isinstance(record, dict):
            continue
        parsed = _count_in_mapping(record)
        if parsed is not None:
            record_counts.append(parsed)
    return _collapse_counts(record_counts)


def _checked_times(
    data: dict[str, Any],
    summary: dict[str, Any],
    groups: list[dict[str, Any]],
) -> int | None:
    """How many times this phone was checked in the second source."""
    dossier = {
        key: value
        for key, value in data.items()
        if key not in _DOSSIER_STRUCTURE_KEYS
    }
    top = _count_in_mapping(dossier)
    if top is not None:
        return top
    summary_count = _count_in_mapping(summary)
    if summary_count is not None:
        return summary_count
    per_group = [
        count
        for group in groups
        if (count := _group_checked_times(group)) is not None
    ]
    return _collapse_counts(per_group)


def _format_data(
    data: Any,
    requested_phone: str,
    payload: dict[str, Any] | None = None,
) -> str:
    if not isinstance(data, dict) or data.get("type") != "dossier":
        return "🔎 Ничего не найдено"

    summary = data.get("summary")
    summary = summary if isinstance(summary, dict) else {}
    groups_raw = data.get("groups")
    groups = [group for group in groups_raw or [] if isinstance(group, dict)]
    records: list[dict[str, Any]] = []
    for group in groups:
        group_records = group.get("records")
        if isinstance(group_records, list):
            records.extend(record for record in group_records if isinstance(record, dict))
    objects = [summary, *records]

    phone_values = _collect(objects, "phones", "phone", "mobile_phone")
    phone = phone_values[0] if phone_values else requested_phone
    phone_digits = re.sub(r"\D", "", phone)
    if len(phone_digits) == 11 and phone_digits.startswith("7"):
        phone = f"+{phone_digits}"

    full_names = _collect(objects, "full_name")
    official_name = _best_name(full_names) or _best_name(_collect([summary], "names"))
    possible_names = _collect(objects, "names", "possible_names")
    phonebook_names = [
        name for name in possible_names
        if not official_name or name.casefold() != official_name.casefold()
    ]

    parsed_dates = {
        parsed for value in _collect(objects, "birth_dates", "birth_date")
        if (parsed := _parse_birth_date(value)) is not None
    }
    birth_date = next(iter(parsed_dates)) if len(parsed_dates) == 1 else None
    age = _age(birth_date) if birth_date else _one_or_conflict(_collect(objects, "age"))

    carrier = _one_or_conflict(_collect(objects, "carrier"))
    region = _one_or_conflict(_collect(objects, "region"))
    country = _one_or_conflict(_collect(objects, "country"))

    telegram = _confirmed_contact(
        groups, "telegram", ("login", "link", "telegram_id")
    )
    max_contact = _confirmed_contact(groups, "max", ("max_id", "login", "link"))
    whatsapp = _confirmed_contact(groups, "whatsapp", ("login", "link", "full_name"))

    passports = _collect(objects, "passport", "passports")
    passport = ", ".join(passports) if passports else None

    found = data.get("found")
    sources = data.get("sources")
    found_text = str(found) if isinstance(found, int) else str(len(records))
    sources_text = str(sources) if isinstance(sources, int) else str(len(groups))
    checked_times = _checked_times(data, summary, groups)
    if checked_times is None and isinstance(payload, dict):
        wrapper = {
            key: value
            for key, value in payload.items()
            if str(key) not in {"data", "ok", "token", "error", "code"}
        }
        checked_times = _count_in_mapping(wrapper)

    esc = lambda value: html.escape(str(value), quote=False)
    lines = [
        f"📱 <b>Телефон:</b> {esc(phone)}",
        "",
        f"▸ <b>Оператор:</b> {esc(carrier or 'Нет данных')}",
        f"▸ <b>Регион:</b> {esc(region or 'Нет данных')}",
        f"▸ <b>Страна:</b> {esc(country or 'Нет данных')}",
        "",
        f"👤 <b>ФИО:</b> {esc(official_name or 'Нет данных')}",
        f"📅 <b>Дата рождения:</b> {birth_date.strftime('%d.%m.%Y') if birth_date else 'Нет данных'}",
        f"🔹 <b>Возраст:</b> {esc(age if age is not None else 'Нет данных')}",
    ]
    if phonebook_names:
        lines.extend([
            "",
            "🔎 <b>Телефонные книги:</b>",
            esc(", ".join(phonebook_names)),
        ])
    if max_contact:
        lines.extend(["", f"🟣 <b>MAX:</b> {esc(max_contact)}"])
    if telegram:
        lines.append(f"✈️ <b>Telegram:</b> {esc(telegram)}")
    if whatsapp:
        lines.append(f"🟢 <b>WhatsApp:</b> {esc(whatsapp)}")
    if passport:
        lines.extend(["", f"🛂 <b>Паспорт:</b> {esc(passport)}"])
    lines.extend([
        "",
        f"📊 <b>Найдено:</b> {esc(found_text)} записей из {esc(sources_text)} источников",
    ])
    if checked_times is not None:
        lines.append(f"▸ <b>Интересовались:</b> {checked_times}")
    lines.extend(["", "📋 <b>Полные данные</b>"])
    if summary:
        lines.extend(["", "<b>Сводка</b>"])
        lines.extend(_format_object_fields(summary))
    for group_index, group in enumerate(groups, start=1):
        source = group.get("source") or f"Источник {group_index}"
        lines.extend([
            "",
            f"🗂 <b>Источник {group_index}: {esc(source)}</b>",
        ])
        group_meta = {
            key: value
            for key, value in group.items()
            if key not in {"source", "records"}
        }
        lines.extend(_format_object_fields(group_meta))
        group_records = group.get("records")
        if not isinstance(group_records, list) or not group_records:
            lines.append("• Нет записей")
            continue
        for record_index, record in enumerate(group_records, start=1):
            lines.append(f"<b>Запись {record_index}</b>")
            if isinstance(record, dict):
                lines.extend(_format_object_fields(record))
            else:
                lines.append(_format_full_value(record))

    return "\n".join(lines)


class VoidLookup:
    def __init__(
        self,
        token: str,
        requester: Requester | None = None,
        telegram_requester: Requester | None = None,
    ) -> None:
        self._token = token.strip()
        self._requester = requester or _request_phone
        self._telegram_requester = telegram_requester or _request_telegram

    async def phone_by_username(self, username: str) -> str | None:
        """Digits of the phone linked to a Telegram username, or None."""
        if not self._token:
            return None
        try:
            status, payload = await self._telegram_requester(self._token, username)
        except (asyncio.TimeoutError, aiohttp.ClientError) as exc:
            logger.warning("VOID API telegram lookup failed (%s).", type(exc).__name__)
            return None
        phone = _telegram_phone(payload, username) if status == 200 else None
        logger.info(
            "VOID API telegram lookup completed (status=%s, phone=%s).",
            status,
            "yes" if phone else "no",
        )
        return phone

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
            if str(error).strip().casefold() == "ничего не найдено":
                return "🔎 Ничего не найдено"
            return (
                html.escape(str(error).strip(), quote=False)
                if error
                else "Второй источник вернул ошибку."
            )

        logger.info("VOID API phone lookup completed (status=%s).", status)
        return _format_data(
            payload.get("data"),
            requested_phone=api_phone,
            payload=payload,
        )

    async def available(self) -> bool:
        """True when the second source answers, without running a phone search."""
        if not self._token:
            return False
        try:
            session = await _http_session()
            async with session.post(
                BALANCE_URL,
                json={"token": self._token},
                timeout=aiohttp.ClientTimeout(total=15),
            ) as response:
                return response.status == 200
        except (asyncio.TimeoutError, aiohttp.ClientError):
            return False
