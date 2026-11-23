from __future__ import annotations

import unittest
from unittest.mock import AsyncMock

from services.void_lookup import VoidLookup


class TestVoidLookup(unittest.IsolatedAsyncioTestCase):
    async def test_successful_phone_lookup(self) -> None:
        requester = AsyncMock(
            return_value=(200, {"ok": True, "data": {"result": "Найдена запись"}})
        )
        lookup = VoidLookup("secret-token", requester=requester)

        result = await lookup.check("+79991234567")

        self.assertEqual(result, "Найдена запись")
        requester.assert_awaited_once_with("secret-token", "+79991234567")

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
