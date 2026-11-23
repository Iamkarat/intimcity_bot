from __future__ import annotations

import unittest
from unittest.mock import AsyncMock

from services.void_lookup import MAX_REPORT_LENGTH, VoidLookup


class TestVoidLookup(unittest.IsolatedAsyncioTestCase):
    async def test_successful_phone_lookup(self) -> None:
        requester = AsyncMock(
            return_value=(200, {"ok": True, "data": {"result": "Найдена запись"}})
        )
        lookup = VoidLookup("secret-token", requester=requester)

        result = await lookup.check("+79991234567")

        self.assertEqual(result, "Найдена запись")
        requester.assert_awaited_once_with("secret-token", "79991234567")

    async def test_missing_token_does_not_call_api(self) -> None:
        requester = AsyncMock()
        lookup = VoidLookup("", requester=requester)

        result = await lookup.check("+79991234567")

        self.assertEqual(result, "API второго источника не настроен.")
        requester.assert_not_awaited()

    async def test_ip_restriction_has_clear_message(self) -> None:
        requester = AsyncMock(
            return_value=(
                403,
                {"ok": False, "code": "ip_not_allowed", "error": "Forbidden"},
            )
        )
        lookup = VoidLookup("secret-token", requester=requester)

        result = await lookup.check("+79991234567")

        self.assertEqual(
            result,
            "IP-адрес Amvera не разрешён в настройках второго источника.",
        )

    async def test_api_error_is_returned(self) -> None:
        requester = AsyncMock(
            return_value=(400, {"ok": False, "error": "Некорректный номер"})
        )
        lookup = VoidLookup("secret-token", requester=requester)

        result = await lookup.check("+79991234567")

        self.assertEqual(result, "Некорректный номер")

    async def test_nested_response_becomes_compact_report(self) -> None:
        requester = AsyncMock(
            return_value=(
                200,
                {
                    "ok": True,
                    "data": {
                        "phone": "79991234567",
                        "person": {
                            "full_name": "Иванов Иван Иванович",
                            "birth_date": "01.01.1990",
                            "city": "Москва",
                        },
                        "emails": ["one@example.com", "two@example.com"],
                        "request_id": "technical-value",
                    },
                },
            )
        )
        lookup = VoidLookup("secret-token", requester=requester)

        result = await lookup.check("+79991234567")

        self.assertIn("🔎 Результат поиска", result)
        self.assertIn("📞 Телефон: 79991234567", result)
        self.assertIn("👤 ФИО: Иванов Иван Иванович", result)
        self.assertIn("🎂 Дата рождения: 01.01.1990", result)
        self.assertIn("✉️ Email: one@example.com, two@example.com", result)
        self.assertNotIn("{", result)
        self.assertNotIn("request_id", result)
        self.assertNotIn("technical-value", result)

    async def test_large_response_is_capped(self) -> None:
        requester = AsyncMock(
            return_value=(
                200,
                {"ok": True, "data": {"description": "x" * (MAX_REPORT_LENGTH * 2)}},
            )
        )
        lookup = VoidLookup("secret-token", requester=requester)

        result = await lookup.check("+79991234567")

        self.assertLessEqual(len(result), MAX_REPORT_LENGTH)
