from __future__ import annotations

import unittest
from unittest.mock import AsyncMock

from services.void_lookup import VoidLookup


class TestVoidLookup(unittest.IsolatedAsyncioTestCase):
    async def test_successful_phone_lookup(self) -> None:
        requester = AsyncMock(
            return_value=(
                200,
                {
                    "ok": True,
                    "data": {
                        "type": "dossier",
                        "summary": {"phone": "79991234567"},
                        "groups": [],
                        "found": 1,
                        "sources": 1,
                    },
                },
            )
        )
        lookup = VoidLookup("secret-token", requester=requester)

        result = await lookup.check("+79991234567")

        self.assertIn("📱 <b>Телефон:</b> +79991234567", result)
        self.assertIn("📊 <b>Найдено:</b> 1 записей из 1 источников", result)
        requester.assert_awaited_once_with("secret-token", "79991234567")

    async def test_username_lookup_returns_own_phone_only(self) -> None:
        telegram = AsyncMock(
            return_value=(
                200,
                {
                    "ok": True,
                    "data": {
                        "type": "telegram",
                        "found": 1,
                        "accounts": [
                            {
                                "username": "Purichhh",
                                "contacts": {
                                    "phones": ["79990000001"],
                                    "contacts": ["79990000002"],
                                },
                            }
                        ],
                    },
                },
            )
        )
        lookup = VoidLookup("secret-token", telegram_requester=telegram)

        self.assertEqual(await lookup.phone_by_username("purichhh"), "79990000001")
        telegram.assert_awaited_once_with("secret-token", "purichhh")

        telegram.return_value = (
            200,
            {"ok": True, "data": {"accounts": [{"contacts": {"contacts": ["79990000002"]}}]}},
        )
        self.assertIsNone(await lookup.phone_by_username("purichhh"))
        telegram.return_value = (200, {"ok": False, "error": "Ничего не найдено"})
        self.assertIsNone(await lookup.phone_by_username("purichhh"))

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

    async def test_dossier_with_13_records_from_7_sources(self) -> None:
        groups = [
            {
                "source": f"Телефонная книга {index}",
                "records": [
                    {
                        "names": [f"Подпись {index}-{item}"],
                        "phone": "79991234567",
                    }
                    for item in range(2 if index < 6 else 1)
                ],
            }
            for index in range(7)
        ]
        requester = AsyncMock(
            return_value=(
                200,
                {
                    "ok": True,
                    "data": {
                        "type": "dossier",
                        "summary": {
                            "phone": "79991234567",
                            "full_name": "Иванов Иван Иванович",
                            "birth_date": "1990-01-01",
                            "carrier": "МТС",
                            "region": "Москва",
                            "country": "Россия",
                            "passport": "4510 123456",
                        },
                        "groups": groups,
                        "found": 13,
                        "sources": 7,
                        "requests": 4,
                    },
                },
            )
        )
        lookup = VoidLookup("secret-token", requester=requester)

        result = await lookup.check("+79991234567")

        self.assertIn("📱 <b>Телефон:</b> +79991234567", result)
        self.assertIn("▸ <b>Оператор:</b> МТС", result)
        self.assertIn("👤 <b>ФИО:</b> Иванов Иван Иванович", result)
        self.assertIn("📅 <b>Дата рождения:</b> 01.01.1990", result)
        self.assertIn("🔎 <b>Телефонные книги:</b>", result)
        self.assertIn("Подпись 0-0", result)
        self.assertIn("🛂 <b>Паспорт:</b> 4510 123456", result)
        self.assertIn("📊 <b>Найдено:</b> 13 записей из 7 источников", result)
        self.assertIn("▸ <b>Интересовались:</b> 4", result)
        self.assertIn("🗂 <b>Источник 7: Телефонная книга 6</b>", result)
        self.assertIn("Подпись 6-0", result)
        self.assertNotIn("{", result)

    async def test_partial_dossier_hides_unconfirmed_messengers(self) -> None:
        requester = AsyncMock(
            return_value=(
                200,
                {
                    "ok": True,
                    "data": {
                        "type": "dossier",
                        "summary": {"phone": "79991234567"},
                        "groups": [
                            {
                                "source": "Произвольная база",
                                "records": [{"telegram_id": "123", "max_id": "456"}],
                            }
                        ],
                        "found": 1,
                        "sources": 1,
                    },
                },
            )
        )
        lookup = VoidLookup("secret-token", requester=requester)

        result = await lookup.check("+79991234567")

        self.assertIn("👤 <b>ФИО:</b> Нет данных", result)
        self.assertNotIn("<b>Telegram:</b>", result)
        self.assertNotIn("<b>MAX:</b>", result)
        self.assertNotIn("<b>WhatsApp:</b>", result)

    async def test_conflicting_identity_data_is_not_presented_as_fact(self) -> None:
        requester = AsyncMock(
            return_value=(
                200,
                {
                    "ok": True,
                    "data": {
                        "type": "dossier",
                        "summary": {},
                        "groups": [
                            {
                                "source": "Источник один",
                                "records": [
                                    {"full_name": "Иванов Иван", "birth_date": "01.01.1990"}
                                ],
                            },
                            {
                                "source": "Источник два",
                                "records": [
                                    {"full_name": "Петров Пётр", "birth_date": "02.02.1992"}
                                ],
                            },
                        ],
                        "found": 2,
                        "sources": 2,
                    },
                },
            )
        )
        lookup = VoidLookup("secret-token", requester=requester)

        result = await lookup.check("+79991234567")

        self.assertIn("👤 <b>ФИО:</b> Нет данных", result)
        self.assertIn("📅 <b>Дата рождения:</b> Нет данных", result)
        self.assertIn("🔹 <b>Возраст:</b> Нет данных", result)

    async def test_nothing_found_error_is_short(self) -> None:
        requester = AsyncMock(
            return_value=(404, {"ok": False, "error": "Ничего не найдено"})
        )
        lookup = VoidLookup("secret-token", requester=requester)

        result = await lookup.check("+79991234567")

        self.assertEqual(result, "🔎 Ничего не найдено")

    async def test_large_response_is_not_truncated(self) -> None:
        long_value = "x" * 5000
        requester = AsyncMock(
            return_value=(
                200,
                {
                    "ok": True,
                    "data": {
                        "type": "dossier",
                        "summary": {"possible_names": [long_value]},
                        "groups": [],
                        "found": 1,
                        "sources": 1,
                    },
                },
            )
        )
        lookup = VoidLookup("secret-token", requester=requester)

        result = await lookup.check("+79991234567")

        self.assertIn(long_value, result)
        self.assertNotIn("часть данных скрыта", result)

    async def test_all_record_fields_are_formatted(self) -> None:
        requester = AsyncMock(
            return_value=(
                200,
                {
                    "ok": True,
                    "data": {
                        "type": "dossier",
                        "summary": {"phone": "79991234567"},
                        "groups": [
                            {
                                "source": "Полная база",
                                "records": [
                                    {
                                        "passport": "4510 123456",
                                        "address": "Москва, Тверская, 1",
                                        "custom_field": "Полное значение",
                                    }
                                ],
                            }
                        ],
                        "found": 1,
                        "sources": 1,
                    },
                },
            )
        )
        lookup = VoidLookup("secret-token", requester=requester)

        result = await lookup.check("+79991234567")

        self.assertIn("<b>Паспорт:</b> 4510 123456", result)
        self.assertIn("<b>Адрес:</b> Москва, Тверская, 1", result)
        self.assertIn("<b>Custom field:</b> Полное значение", result)
        self.assertNotIn("Интересовались", result)

    async def test_check_count_is_summed_across_sources(self) -> None:
        requester = AsyncMock(
            return_value=(
                200,
                {
                    "ok": True,
                    "data": {
                        "type": "dossier",
                        "summary": {"phone": "79991234567"},
                        "groups": [
                            {"source": "Банки", "requests": 2, "records": []},
                            {"source": "Телефонные книги", "queries": 5, "records": []},
                        ],
                        "found": 13,
                        "sources": 2,
                    },
                },
            )
        )
        lookup = VoidLookup("secret-token", requester=requester)

        result = await lookup.check("+79991234567")

        self.assertIn("▸ <b>Интересовались:</b> 7", result)
        self.assertIn("📊 <b>Найдено:</b> 13 записей из 2 источников", result)

    async def test_repeated_check_count_is_not_multiplied(self) -> None:
        requester = AsyncMock(
            return_value=(
                200,
                {
                    "ok": True,
                    "data": {
                        "type": "dossier",
                        "summary": {"phone": "79991234567"},
                        "groups": [
                            {
                                "source": "База 1",
                                "records": [{"note": "Номер проверялся 6 раз"}],
                            },
                            {
                                "source": "База 2",
                                "records": [{"note": "Номер проверялся 6 раз"}],
                            },
                        ],
                        "found": 2,
                        "sources": 2,
                    },
                },
            )
        )
        lookup = VoidLookup("secret-token", requester=requester)

        result = await lookup.check("+79991234567")

        self.assertIn("▸ <b>Интересовались:</b> 6", result)

    async def test_check_count_reads_text_and_nested_fields(self) -> None:
        requester = AsyncMock(
            return_value=(
                200,
                {
                    "ok": True,
                    "data": {
                        "type": "dossier",
                        "summary": {
                            "phone": "79991234567",
                            "statistics": {"queries": 11},
                        },
                        "groups": [],
                        "found": 4,
                        "sources": 1,
                    },
                },
            )
        )
        lookup = VoidLookup("secret-token", requester=requester)

        result = await lookup.check("+79991234567")

        self.assertIn("▸ <b>Интересовались:</b> 11", result)
