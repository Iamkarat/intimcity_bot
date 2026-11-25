from __future__ import annotations

import asyncio
import base64
import json
import logging
from typing import Any

from services.access_repository import AccessRepository, UserAccess

logger = logging.getLogger(__name__)

PREMIUM_SHEET = "Премиум гости"
PREMIUM_HEADERS = [
    "Дата",
    "Telegram ID",
    "Username",
    "Контакт гостя",
    "Сумма",
]

HEADERS = [
    "Первое взаимодействие",
    "Telegram ID",
    "Username",
    "Телефон",
    "Роль",
    "Комментарий",
    "Сайт",
    "Статус подписки",
    "Доступ до",
    "Использовано запросов",
    "Осталось запросов",
    "Общая выручка, USD",
]


class GoogleSheetsCRM:
    def __init__(
        self,
        spreadsheet_id: str,
        service_account_json_b64: str,
    ) -> None:
        self._spreadsheet_id = spreadsheet_id.strip()
        self._credentials_b64 = service_account_json_b64.strip()
        self._worksheets: dict[str, Any] | None = None

    @property
    def enabled(self) -> bool:
        return bool(self._spreadsheet_id and self._credentials_b64)

    def _connect(self) -> dict[str, Any]:
        if self._worksheets is not None:
            return self._worksheets
        import gspread

        credentials = json.loads(
            base64.b64decode(self._credentials_b64).decode("utf-8")
        )
        client = gspread.service_account_from_dict(credentials)
        spreadsheet = client.open_by_key(self._spreadsheet_id)
        worksheets: dict[str, Any] = {}
        for title in ("Модели", "Агентства"):
            try:
                worksheet = spreadsheet.worksheet(title)
            except gspread.WorksheetNotFound:
                worksheet = spreadsheet.add_worksheet(title=title, rows=1000, cols=20)
            if not worksheet.row_values(1):
                worksheet.update([HEADERS], "A1:L1")
            worksheets[title] = worksheet
        self._worksheets = worksheets
        return worksheets

    @staticmethod
    def _row(user: UserAccess) -> list[Any]:
        remaining = (
            "Без лимита"
            if user.quota_remaining is None
            else user.quota_remaining
        )
        if user.role == "agency":
            role = "Агентство"
        elif user.role == "model":
            role = "Модель"
        else:
            role = "Заявка"
        return [
            user.first_seen,
            str(user.telegram_id),
            f"@{user.username}" if user.username else "",
            user.phone,
            role,
            user.comment,
            user.website,
            user.status,
            user.access_until or "",
            user.quota_used,
            remaining,
            user.revenue,
        ]

    def _delete_telegram_row(self, worksheet: Any, telegram_id: str) -> None:
        try:
            cell = worksheet.find(telegram_id, in_column=2)
        except Exception as exc:
            if type(exc).__name__ != "CellNotFound":
                raise
            return
        if cell:
            worksheet.delete_rows(cell.row)

    def _upsert_sync(self, user: UserAccess) -> None:
        worksheets = self._connect()
        title = "Агентства" if user.role == "agency" else "Модели"
        if user.role == "agency":
            self._delete_telegram_row(worksheets["Модели"], str(user.telegram_id))
        worksheet = worksheets[title]
        try:
            cell = worksheet.find(str(user.telegram_id), in_column=2)
        except Exception as exc:
            if type(exc).__name__ != "CellNotFound":
                raise
            cell = None
        row = self._row(user)
        if cell:
            worksheet.update([row], f"A{cell.row}:L{cell.row}")
        else:
            worksheet.append_row(row, value_input_option="USER_ENTERED")

    async def sync_pending(self, repository: AccessRepository) -> int:
        if not self.enabled:
            return 0
        synced = 0
        for user in repository.pending_sync_users():
            if user is None or not user.phone:
                continue
            try:
                await asyncio.to_thread(self._upsert_sync, user)
            except Exception as exc:
                repository.mark_sync_failed(user.telegram_id)
                logger.warning(
                    "Google Sheets sync failed for user %s (%s).",
                    user.telegram_id,
                    type(exc).__name__,
                )
                continue
            repository.mark_synced(user.telegram_id)
            synced += 1
        return synced

    def _premium_worksheet(self) -> Any:
        cached = getattr(self, "_premium_sheet", None)
        if cached is not None:
            return cached
        import gspread

        credentials = json.loads(
            base64.b64decode(self._credentials_b64).decode("utf-8")
        )
        client = gspread.service_account_from_dict(credentials)
        spreadsheet = client.open_by_key(self._spreadsheet_id)
        try:
            worksheet = spreadsheet.worksheet(PREMIUM_SHEET)
        except gspread.WorksheetNotFound:
            worksheet = spreadsheet.add_worksheet(title=PREMIUM_SHEET, rows=1000, cols=10)
        if not worksheet.row_values(1):
            worksheet.update([PREMIUM_HEADERS], "A1:E1")
        self._premium_sheet = worksheet
        return worksheet

    def _append_premium_sync(self, row: list[Any]) -> None:
        self._premium_worksheet().append_row(row, value_input_option="USER_ENTERED")

    async def append_premium_guest(
        self,
        telegram_id: int,
        username: str,
        contact: str,
        amount: str,
    ) -> None:
        if not self.enabled:
            raise RuntimeError("Google Sheets is not configured")
        from datetime import datetime, timedelta, timezone

        stamp = datetime.now(timezone(timedelta(hours=3))).strftime("%d.%m.%Y %H:%M")
        row = [
            stamp,
            str(telegram_id),
            f"@{username}" if username else "",
            contact,
            amount,
        ]
        await asyncio.to_thread(self._append_premium_sync, row)
