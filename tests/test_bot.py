from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage

import bot as bot_module
from config import Settings
from keyboards import intro_keyboard, main_menu_keyboard, result_keyboard
from services.intimcity import (
    CheckType,
    IntimCityError,
    IntimCityService,
    IntimCityTimeoutError,
    RecordStatus,
    is_maintenance_page,
    normalize_contact_for_match,
    sanitize_site_comment,
    _safe_error_text,
    select_unambiguous_record,
)
from playwright.async_api import Error as PlaywrightError
from services.access_repository import AccessRepository
from services.parser import (
    CheckReport,
    CheckStats,
    ModelReview,
    StatsDiscrepancyError,
    format_check_report,
    parse_check_result,
    split_telegram_messages,
)
from states import CheckStates


async def _let_background_run() -> None:
    for _ in range(10):
        await asyncio.sleep(0)


def _make_settings(welcome_image_path: Path) -> Settings:
    return Settings(
        bot_token="123456:TESTTOKEN",
        allowed_user_ids=frozenset({111111}),
        void_api_token="test_void_token",
        intimcity_login="test_login",
        intimcity_password="test_password",
        intimcity_url="https://rlc.intimcity.cards/blacklist/probiv",
        headless=True,
        request_timeout_ms=5000,
        session_dir=welcome_image_path.parent,
        storage_state_path=welcome_image_path.parent / "storage_state.json",
        verified_users_path=welcome_image_path.parent / "verified_users.json",
        access_answer="ананас",
        welcome_image_path=welcome_image_path,
    )


class TestParserAndFormatting(unittest.TestCase):
    def test_compact_card_does_not_include_full_void_report(self) -> None:
        compact = bot_module.format_combined_report(
            "17 проверок всего",
            "📑 <b>Основные данные</b>\n<b>Рейтинг 85% 🟡</b>",
        )

        self.assertIn("17 проверок всего", compact)
        self.assertIn("Рейтинг 85%", compact)
        self.assertNotIn("Источник 1", compact)
        self.assertNotIn("Полный отчёт VOID API", compact)

    def test_exact_prompt_example_counts(self) -> None:
        payload = {
            "declared_total_text": "Ранее проверялся: 38 раз  (показать проверявших)",
            "not_found_in_checked": False,
            "probivka_rows": [
                "01.10.2025 (10 проверок, из них в 10 не был)",
                "02.10.2025 (10 проверок, из них в 8 не был, в 2 проходящий)",
                "03.10.2025 (15 проверок, из них в 15 не был)",
                "04.10.2025 (2 проверки, из них в 2 проходящий)",
                "05.10.2025 (1 проверка, не отмечен) Ваша проверка",
            ],
            "gemor_entries": [],
            "public_notes": [],
        }
        stats, reviews = parse_check_result(payload)
        self.assertEqual(stats.total, 38)
        self.assertEqual(stats.not_visited, 33)
        self.assertEqual(stats.passed, 4)
        self.assertEqual(stats.unmarked, 1)
        self.assertEqual(stats.gemor, 0)
        self.assertEqual(stats.virt, 0)
        self.assertEqual(reviews, [])

        report = CheckReport(check_type="phone", query="+79990000000", stats=stats, reviews=reviews)
        text = format_check_report(report)
        expected = (
            "04.10.2025 2 проходящий✅\n"
            "02.10.2025 2 проходящий✅\n\n"
            "38 проверок всего\n"
            "4 был 🟢\n"
            "34 не был ⚪️\n\n"
            "Геморы не найдены ✅"
        )
        self.assertEqual(text, expected)

    def test_reference_screenshot_design(self) -> None:
        payload = {
            "declared_total_text": "Ранее проверялся: 5 раз",
            "not_found_in_checked": False,
            "probivka_rows": [
                "10.02.2024 (1 проверка, проходящий)",
                "29.09.2024 (1 проверка, не был)",
                "16.12.2024 (1 проверка, не был)",
                "21.11.2026 (2 проверки, из них в 1 не был, в 1 гемор)",
            ],
            "gemor_entries": [
                {
                    "header": "Найдена запись о реальном геморе: Другое от 21.11.2026",
                    "body_text": "Тушит бычки об женщин",
                    "extra_comments": [],
                }
            ],
            "public_notes": [],
        }
        stats, reviews = parse_check_result(payload)
        report = CheckReport(check_type="phone", query="+79990000000", stats=stats, reviews=reviews)
        text = format_check_report(report)
        expected = (
            "21.11.2026 гемор 🔴\n"
            "10.02.2024 проходящий✅\n\n"
            "5 проверок всего\n"
            "1 был 🟢\n"
            "3 не был ⚪️\n"
            "1 гемор 🔴\n\n"
            "Геморы найдены ❌\n"
            "21.11.2026 Тушит бычки об женщин"
        )
        self.assertEqual(text, expected)
        locked = format_check_report(report, mask_gemor_comments=True)
        self.assertIn("Найден 1 гемор ❌ (доступно в подписке PRO)", locked)
        self.assertNotIn("Тушит бычки", locked)

    def test_no_double_counting_your_check_annotation(self) -> None:
        payload = {
            "declared_total_text": "Ранее проверялся: 8 раз (показать проверявших)",
            "not_found_in_checked": False,
            "probivka_rows": [
                "14.12.2025 (2 проверки, из них в 2 не был)",
                "27.05.2026 (1 проверка, проходящий)",
                "01.07.2026 (2 проверки, из них в 1 не был, в 1 не отмечен) одна из них Ваша (не отмечен)",
                "05.08.2026 (2 проверки, из них в 1 проходящий, в 1 гемор) одна из них Ваша (проходящий)",
                "07.11.2026 (1 проверка, вирт.) Ваша проверка",
            ],
            "gemor_entries": [],
            "public_notes": [],
        }
        stats, _ = parse_check_result(payload)
        self.assertEqual(stats.total, 8)
        self.assertEqual(stats.not_visited, 3)
        self.assertEqual(stats.passed, 2)
        self.assertEqual(stats.unmarked, 1)
        self.assertEqual(stats.gemor, 1)
        self.assertEqual(stats.virt, 1)
        self.assertEqual(stats.computed_sum, 8)

    def test_zero_checks_not_found(self) -> None:
        payload = {
            "declared_total_text": "Поиск в списке проверявшихся телефонов:\nПо запросу ничего не найдено",
            "not_found_in_checked": True,
            "probivka_rows": [],
            "gemor_entries": [],
            "public_notes": [],
        }
        stats, reviews = parse_check_result(payload)
        self.assertEqual(stats, CheckStats(total=0, not_visited=0, passed=0, unmarked=0))
        self.assertEqual(reviews, [])

    def test_missing_declared_total_without_flag_is_pervahod(self) -> None:
        payload = {
            "declared_total_text": "",
            "not_found_in_checked": False,
            "probivka_rows": [],
            "gemor_entries": [],
            "public_notes": [],
        }
        stats, reviews = parse_check_result(payload)
        self.assertEqual(stats.total, 0)
        self.assertEqual(reviews, [])
        text = format_check_report(
            CheckReport(
                check_type="phone",
                query="+79882846098",
                stats=stats,
                reviews=[],
            )
        )
        self.assertIn("Первоход", text)
        self.assertIn("0 проверок", text)
        self.assertIn("0 был 🟢", text)
        self.assertIn("0 не был ⚪️", text)
        self.assertIn("Геморы не найдены", text)
        unavailable = format_check_report(
            CheckReport(
                check_type="phone",
                query="+79031783205",
                stats=CheckStats(total=0, not_visited=0, passed=0, unmarked=0),
                reviews=[],
                history_available=False,
            )
        )
        self.assertNotIn("Первоход", unavailable)
        self.assertNotIn("Геморы не найдены", unavailable)
        self.assertNotIn("Рейтинг", unavailable)
        self.assertTrue(
            unavailable.startswith(
                "⚠️ Ведутся временные технические работы. "
                "Доступна не вся информация."
            )
        )
        self.assertEqual(unavailable.splitlines()[2:5], ["?", "?", "?"])
        self.assertIn("? проверок всего", unavailable)
        self.assertIn("? был 🟢", unavailable)
        self.assertIn("? не был ⚪", unavailable)
        self.assertIn("Геморы неизвестны", unavailable)
        self.assertNotIn("0 проверок всего", text)


    def test_discrepancy_declared_vs_rows_raises(self) -> None:
        payload = {
            "declared_total_text": "Ранее проверялся: 10 раз",
            "not_found_in_checked": False,
            "probivka_rows": [
                "01.10.2025 (2 проверки, из них в 2 не был)",
                "02.10.2025 (1 проверка, не отмечен)",
            ],
            "gemor_entries": [],
            "public_notes": [],
        }
        with self.assertRaises(StatsDiscrepancyError):
            parse_check_result(payload)

    def test_discrepancy_inside_single_date_raises(self) -> None:
        payload = {
            "declared_total_text": "Ранее проверялся: 5 раз",
            "not_found_in_checked": False,
            "probivka_rows": [
                "01.10.2025 (5 проверок, из них в 2 не был, в 1 не отмечен)",
            ],
            "gemor_entries": [],
            "public_notes": [],
        }
        with self.assertRaises(StatsDiscrepancyError):
            parse_check_result(payload)

    def test_unknown_status_raises(self) -> None:
        payload = {
            "declared_total_text": "Ранее проверялся: 1 раз",
            "not_found_in_checked": False,
            "probivka_rows": ["01.10.2025 (1 проверка, загадочный статус)"],
            "gemor_entries": [],
            "public_notes": [],
        }
        with self.assertRaises(StatsDiscrepancyError):
            parse_check_result(payload)

    def test_full_reviews_preserved_and_split_without_truncation(self) -> None:
        long_review_1 = "Отзыв 1: " + ("Подробный текст без сокращений. " * 90)
        long_review_2 = "Отзыв 2: " + ("Ещё один очень длинный отзыв модели! " * 90)
        payload = {
            "declared_total_text": "Ранее проверялся: 2 раза",
            "not_found_in_checked": False,
            "probivka_rows": [
                "20.09.2025 (1 проверка, гемор)",
                "28.10.2025 (1 проверка, гемор)",
            ],
            "gemor_entries": [
                {
                    "header": "Найдена запись: Подозрительнй клиент от 20 сентября 2025",
                    "body_text": long_review_1,
                    "extra_comments": [],
                },
                {
                    "header": "Найдена запись о легком геморе: Динамщик от 28 октября 2025",
                    "body_text": long_review_2,
                    "extra_comments": [],
                },
            ],
            "public_notes": [],
        }
        stats, reviews = parse_check_result(payload)
        self.assertEqual(len(reviews), 2)
        self.assertEqual(reviews[0].date, "20 сентября 2025")
        self.assertEqual(reviews[0].category, "Подозрительный клиент")
        self.assertEqual(reviews[0].text, long_review_1.strip())
        self.assertEqual(reviews[1].text, long_review_2.strip())

        report = CheckReport(check_type="phone", query="+79990000000", stats=stats, reviews=reviews)
        formatted = format_check_report(report)
        chunks = split_telegram_messages(formatted, max_len=4096)
        self.assertGreater(len(chunks), 1)
        for c in chunks:
            self.assertLessEqual(len(c), 4096)
        rejoined = "\n\n".join(chunks)
        self.assertIn(long_review_1.strip()[:120], rejoined)
        self.assertIn(long_review_2.strip()[-120:], rejoined)


class TestRecordDisambiguationAndValidators(unittest.TestCase):
    def test_select_unambiguous_new_record(self) -> None:
        before_ids = {"1001"}
        after_rows = [
            {
                "id": "1001",
                "dataType": "phone",
                "contactText": "+7 (999) 111-22-33",
                "href": "/blacklist/searchn?tel=%2B79991112233&nph=aaa",
            },
            {
                "id": "1002",
                "dataType": "phone",
                "contactText": "+7 (999) 111-22-33",
                "href": "/blacklist/searchn?tel=%2B79991112233&nph=bbb",
            },
        ]
        rid, amb, url = select_unambiguous_record(
            CheckType.PHONE, "+79991112233", before_ids, after_rows
        )
        self.assertEqual(rid, "1002")
        self.assertFalse(amb)
        self.assertEqual(url, "/blacklist/searchn?tel=%2B79991112233&nph=bbb")

    def test_select_unambiguous_single_existing_record(self) -> None:
        before_ids = {"1001"}
        after_rows = [
            {
                "id": "1001",
                "dataType": "telegram_userid",
                "contactText": "555666777",
                "href": "/blacklist/searchn?telegram_userid=555666777&nph=ccc",
            }
        ]
        rid, amb, url = select_unambiguous_record(
            CheckType.TELEGRAM, "555666777", before_ids, after_rows
        )
        self.assertEqual(rid, "1001")
        self.assertFalse(amb)
        self.assertIsNotNone(url)

    def test_ambiguous_records_refused(self) -> None:
        before_ids = {"1001", "1002"}
        after_rows = [
            {"id": "1001", "dataType": "phone", "contactText": "+7 (999) 111-22-33", "href": ""},
            {"id": "1002", "dataType": "phone", "contactText": "+7 (999) 111-22-33", "href": ""},
        ]
        rid, amb, _ = select_unambiguous_record(
            CheckType.PHONE, "+79991112233", before_ids, after_rows
        )
        self.assertIsNone(rid)
        self.assertTrue(amb)

    def test_duplicate_records_pick_today_row(self) -> None:
        before_ids = {"16698308", "16724853"}
        after_rows = [
            {
                "id": "16698308",
                "dataType": "phone",
                "contactText": "+7 (999) 984-14-14",
                "href": "/blacklist/searchn?tel=%2B79999841414&nph=old",
                "dateText": "20.11 в 02:40",
            },
            {
                "id": "16724853",
                "dataType": "phone",
                "contactText": "+7 (999) 984-14-14",
                "href": "/blacklist/searchn?tel=%2B79999841414&nph=today",
                "dateText": "Сегодня в 11:13",
            },
        ]
        rid, amb, url = select_unambiguous_record(
            CheckType.PHONE, "+79999841414", before_ids, after_rows
        )
        self.assertEqual(rid, "16724853")
        self.assertFalse(amb)
        self.assertEqual(url, "/blacklist/searchn?tel=%2B79999841414&nph=today")

    def test_duplicate_today_records_pick_highest_id(self) -> None:
        before_ids = {"16724001", "16724999"}
        after_rows = [
            {
                "id": "16724001",
                "dataType": "phone",
                "contactText": "+7 (999) 984-14-14",
                "href": "/blacklist/searchn?tel=%2B79999841414&nph=early",
                "dateText": "Сегодня в 09:10",
            },
            {
                "id": "16724999",
                "dataType": "phone",
                "contactText": "+7 (999) 984-14-14",
                "href": "/blacklist/searchn?tel=%2B79999841414&nph=latest",
                "dateText": "Сегодня в 11:13",
            },
        ]
        rid, amb, url = select_unambiguous_record(
            CheckType.PHONE, "+79999841414", before_ids, after_rows
        )
        self.assertEqual(rid, "16724999")
        self.assertFalse(amb)
        self.assertEqual(url, "/blacklist/searchn?tel=%2B79999841414&nph=latest")

    def test_duplicate_past_only_records_still_refused(self) -> None:
        before_ids = {"16698308", "16713735"}
        after_rows = [
            {
                "id": "16698308",
                "dataType": "phone",
                "contactText": "+7 (999) 984-14-14",
                "href": "",
                "dateText": "20.11 в 02:40",
            },
            {
                "id": "16713735",
                "dataType": "phone",
                "contactText": "+7 (999) 984-14-14",
                "href": "",
                "dateText": "Вчера в 12:36",
            },
        ]
        rid, amb, _ = select_unambiguous_record(
            CheckType.PHONE, "+79999841414", before_ids, after_rows
        )
        self.assertIsNone(rid)
        self.assertTrue(amb)

    def test_validators_and_normalization(self) -> None:
        self.assertEqual(bot_module.validate_phone("8 (999) 123-45-67"), "+79991234567")
        self.assertEqual(bot_module.validate_phone("9991234567"), "+79991234567")
        self.assertIsNone(bot_module.validate_phone("abc"))
        self.assertEqual(bot_module.validate_telegram_id("123456789"), "123456789")
        self.assertIsNone(bot_module.validate_telegram_id("@username"))
        self.assertEqual(normalize_contact_for_match(CheckType.PHONE, "8 (999) 123-45-67"), "79991234567")
        self.assertEqual(sanitize_site_comment("Тест! 123 😊"), "Тест! 123")
        self.assertEqual(sanitize_site_comment("😊🔥"), "")

    def test_no_mamba_in_keyboards_or_enums(self) -> None:
        intro = intro_keyboard()
        intro_texts = [btn.text for row in intro.inline_keyboard for btn in row]
        intro_callbacks = [
            btn.callback_data for row in intro.inline_keyboard for btn in row
        ]
        intro_urls = [btn.url for row in intro.inline_keyboard for btn in row]
        self.assertEqual(
            intro_texts,
            [
                "Подписаться на PRESIDENT SCHOOL ↗",
                "PRESIDENT FORUM ↗",
                "Проверить подписку",
            ],
        )
        self.assertEqual(
            intro_callbacks,
            [None, None, "access:check_subscription"],
        )
        self.assertEqual(intro.inline_keyboard[0][0].style, "success")
        self.assertEqual(
            intro_urls,
            [
                "https://t.me/+sKrL8ukXGHViMjQy",
                "https://presidentmodel.io/forum/#qa",
                None,
            ],
        )

        kb = main_menu_keyboard()
        texts = [btn.text for row in kb.inline_keyboard for btn in row]
        callbacks = [btn.callback_data for row in kb.inline_keyboard for btn in row]
        urls = [btn.url for row in kb.inline_keyboard for btn in row]
        self.assertEqual(texts, ["Новый гость"])
        self.assertEqual(kb.inline_keyboard[0][0].style, "success")
        self.assertEqual(callbacks, ["check:phone"])
        self.assertEqual(urls, [None])
        self.assertEqual([t.value for t in CheckType], ["phone", "telegram"])

        res_kb = result_keyboard("phone", token="abc123", can_mark=True)
        res_texts = [[btn.text for btn in row] for row in res_kb.inline_keyboard]
        self.assertEqual(
            res_texts,
            [
                ["🟢 Был", "⚪ не был", "🔴 гемор"],
                ["📋 Лист ожидания"],
            ],
        )
        self.assertEqual(
            [btn.callback_data for btn in res_kb.inline_keyboard[0]],
            ["st:prohod:abc123", "st:nebil:abc123", "st:gemor:abc123"],
        )
        self.assertEqual(
            [btn.style for btn in res_kb.inline_keyboard[0]],
            [None, None, None],
        )
        self.assertEqual(res_kb.inline_keyboard[1][0].style, "primary")
        self.assertEqual(res_kb.inline_keyboard[1][0].callback_data, "wait:abc123")

        from keyboards import bottom_menu_keyboard

        menu = bottom_menu_keyboard(3)
        self.assertTrue(menu.is_persistent)
        self.assertTrue(menu.resize_keyboard)
        self.assertEqual(
            [[button.text for button in row] for row in menu.keyboard],
            [
                ["Новый гость"],
                ["📋 Мой лист ожидания (3)"],
                ["🛠 Техподдержка", "💳 Статус подписки"],
            ],
        )
        self.assertEqual(menu.keyboard[0][0].style, "success")


class TestBotAsyncFlows(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.storage = MemoryStorage()
        self.state = FSMContext(
            storage=self.storage,
            key=StorageKey(bot_id=1, chat_id=100, user_id=111111),
        )
        self.active_checks = bot_module.ActiveCheckStore()
        self.intimcity = MagicMock(spec=IntimCityService)
        self.bot = MagicMock()
        self.bot.edit_message_text = AsyncMock()
        self.bot.edit_message_reply_markup = AsyncMock()
        self.bot.send_message = AsyncMock()

    async def test_menu_comes_back_after_its_message_is_deleted(self) -> None:
        self.bot.delete_message = AsyncMock()
        self.bot.send_message = AsyncMock(return_value=SimpleNamespace(message_id=902))
        bot_module._MENU_CARRIER[100] = 901

        await bot_module._drop_later(self.bot, 100, 50, delay=0)

        self.bot.delete_message.assert_any_await(100, 50)
        menu = self.bot.send_message.await_args.kwargs["reply_markup"]
        self.assertEqual(menu.keyboard[0][0].text, "Новый гость")
        self.bot.delete_message.assert_any_await(100, 901)
        self.assertEqual(bot_module._MENU_CARRIER.pop(100), 902)

    async def test_access_middleware_allows_admin_and_onboarding_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            settings = _make_settings(Path(tmpdir) / "welcome.jpg")
            repository = AccessRepository(Path(tmpdir) / "access.sqlite3")
            mw = bot_module.AllowedUsersMiddleware(
                allowed_user_ids=frozenset({111111}),
                access_repository=repository,
                settings=settings,
            )
            handler = AsyncMock(return_value="ok")

            # Allowed ID passes immediately
            allowed_msg = MagicMock(spec=bot_module.Message)
            allowed_msg.answer = AsyncMock()
            res = await mw(
                handler,
                allowed_msg,
                {"event_from_user": SimpleNamespace(id=111111, username="admin")},
            )
            self.assertEqual(res, "ok")
            handler.assert_awaited_once()

            # /start is passed to the onboarding handler
            handler.reset_mock()
            start_msg = MagicMock(spec=bot_module.Message)
            start_msg.text = "/start"
            start_msg.answer = AsyncMock()
            res = await mw(
                handler,
                start_msg,
                {
                    "event_from_user": SimpleNamespace(
                        id=999999, username="new_user"
                    )
                },
            )
            self.assertEqual(res, "ok")
            handler.assert_awaited_once()

            # Access callbacks are also passed to onboarding handlers
            handler.reset_mock()
            authorize_cb = MagicMock(spec=bot_module.CallbackQuery)
            authorize_cb.data = "access:authorize"
            authorize_cb.from_user = SimpleNamespace(id=999999)
            authorize_cb.answer = AsyncMock()
            authorize_cb.message = MagicMock()
            authorize_cb.message.answer = AsyncMock()
            res = await mw(
                handler,
                authorize_cb,
                {
                    "event_from_user": SimpleNamespace(
                        id=999999, username="new_user"
                    )
                },
            )
            self.assertEqual(res, "ok")
            handler.assert_awaited_once()
            repository.close()

    async def test_welcome_photo_and_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            missing_img = Path(tmpdir) / "welcome.jpg"
            msg = MagicMock()
            msg.answer = AsyncMock()
            msg.answer_photo = AsyncMock()

            await bot_module._send_welcome(msg, _make_settings(missing_img))
            msg.answer_photo.assert_not_awaited()
            self.assertEqual(msg.answer.await_args_list[0].args[0], bot_module.WELCOME_TEXT)
            self.assertIsNone(msg.answer.await_args_list[0].kwargs.get("reply_markup"))
            welcome_menu = msg.answer.await_args_list[1].kwargs["reply_markup"]
            self.assertEqual(
                welcome_menu.keyboard[1][0].text,
                "📋 Мой лист ожидания (0)",
            )

            # Now create non-empty welcome.jpg
            bot_module._WELCOME_PHOTO_CACHE.clear()
            missing_img.write_bytes(b"\xff\xd8\xff\xe0TESTJPEG")
            msg.answer.reset_mock()
            msg.answer_photo = AsyncMock(
                return_value=SimpleNamespace(photo=[SimpleNamespace(file_id="cached_photo_123")])
            )
            await bot_module._send_welcome(msg, _make_settings(missing_img))
            msg.answer_photo.assert_awaited_once()
            self.assertEqual(msg.answer_photo.call_args.kwargs["caption"], bot_module.WELCOME_TEXT)

            # Second call should reuse Telegram file_id without re-uploading FSInputFile
            msg.answer_photo.reset_mock()
            await bot_module._send_welcome(msg, _make_settings(missing_img))
            self.assertEqual(msg.answer_photo.call_args.kwargs["photo"], "cached_photo_123")

    async def test_contact_and_key_onboarding_flow(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            settings = _make_settings(Path(tmpdir) / "welcome.jpg")
            repository = AccessRepository(Path(tmpdir) / "access.sqlite3")
            repository.touch_user(777001, "new_model")
            repository.set_membership_verified(777001)

            await self.state.set_state(bot_module.OnboardingStates.waiting_contact)
            contact_message = MagicMock(spec=bot_module.Message)
            contact_message.from_user = SimpleNamespace(
                id=777001,
                username="new_model",
            )
            contact_message.contact = SimpleNamespace(
                user_id=777001,
                phone_number="+79991234567",
            )
            contact_message.answer = AsyncMock()
            contact_message.bot = MagicMock()
            contact_message.bot.send_message = AsyncMock()

            await bot_module.handle_onboarding_contact(
                contact_message,
                self.state,
                settings,
                repository,
            )

            self.assertEqual(repository.get_user(777001).phone, "+79991234567")
            self.assertIsNone(await self.state.get_state())
            self.assertEqual(
                contact_message.answer.await_args.args[0],
                "Номер сохранён. Выберите, кто вы:",
            )
            self.assertEqual(
                contact_message.answer.await_args.kwargs["reply_markup"].inline_keyboard[0][0].text,
                "Модель",
            )
            contact_message.bot.send_message.assert_awaited_once()
            application_text = contact_message.bot.send_message.call_args.args[1]
            self.assertIn("Новая заявка PRESIDENT SCORE", application_text)
            self.assertIn("<code>777001</code>", application_text)
            self.assertNotIn("$50", application_text)
            self.assertNotIn("PSC-", application_text)
            self.assertNotIn("/genkey", application_text)

            self.assertTrue(
                repository.add_key(
                    "MODEL-KEY",
                    created_by=111111,
                    amount=50,
                    duration_days=30,
                    quota=300,
                )
            )
            await self.state.set_state(bot_module.OnboardingStates.waiting_key)
            key_message = MagicMock(spec=bot_module.Message)
            key_message.from_user = SimpleNamespace(id=777001)
            key_message.text = "MODEL-KEY"
            key_message.answer = AsyncMock()

            await bot_module.handle_access_key(
                key_message,
                self.state,
                repository,
            )

            access = repository.get_user(777001)
            self.assertTrue(access.is_active)
            self.assertEqual(access.quota_remaining, 300)
            self.assertIsNone(await self.state.get_state())
            repository.close()

    async def test_admin_generates_key_bound_to_application_user(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            settings = _make_settings(Path(tmpdir) / "welcome.jpg")
            repository = AccessRepository(Path(tmpdir) / "access.sqlite3")
            repository.touch_user(777002, "paid_user")
            repository.set_contact(777002, "+79991234568")

            admin_message = MagicMock(spec=bot_module.Message)
            admin_message.from_user = SimpleNamespace(id=111111)
            admin_message.text = "/genkey 777002 PRO"
            admin_message.answer = AsyncMock()

            await bot_module.cmd_generate_key(
                admin_message,
                settings,
                repository,
            )

            response = admin_message.answer.call_args.args[0]
            raw_key = response.split("Ключ: <code>", 1)[1].split("</code>", 1)[0]
            self.assertTrue(raw_key.startswith("PSC-"))
            self.assertIn("PRESIDENT SCORE PRO", response)
            activated = repository.activate_key(777002, raw_key)
            self.assertTrue(activated.ok)
            access = repository.get_user(777002)
            self.assertEqual(access.plan, "PRO")
            self.assertEqual(access.quota_total, 600)
            self.assertIsNone(access.access_until)
            repository.close()

    async def test_foreign_contact_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            settings = _make_settings(Path(tmpdir) / "welcome.jpg")
            repository = AccessRepository(Path(tmpdir) / "access.sqlite3")
            repository.touch_user(888001, "safe_user")
            repository.set_membership_verified(888001)
            await self.state.set_state(bot_module.OnboardingStates.waiting_contact)
            message = MagicMock(spec=bot_module.Message)
            message.from_user = SimpleNamespace(id=888001)
            message.contact = SimpleNamespace(
                user_id=999999,
                phone_number="+79990000000",
            )
            message.answer = AsyncMock()

            await bot_module.handle_onboarding_contact(
                message,
                self.state,
                settings,
                repository,
            )

            self.assertEqual(repository.get_user(888001).phone, "")
            self.assertEqual(
                await self.state.get_state(),
                bot_module.OnboardingStates.waiting_contact.state,
            )
            repository.close()

    async def test_model_video_note_replies_to_the_application(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            settings = _make_settings(Path(tmpdir) / "welcome.jpg")
            repository = AccessRepository(Path(tmpdir) / "access.sqlite3")
            repository.touch_user(777003, "model")
            repository.set_contact(777003, "+79990001122")
            repository.set_role(777003, "model")
            repository.set_application_anchors(777003, [(-5547564452, 91)])
            await self.state.set_state(bot_module.OnboardingStates.waiting_model_video)

            text_message = MagicMock()
            text_message.from_user = SimpleNamespace(id=777003)
            text_message.video_note = None
            text_message.text = "это не кружок"
            text_message.answer = AsyncMock()
            await bot_module.handle_model_video_note(
                text_message, self.state, settings, repository
            )
            self.assertEqual(
                await self.state.get_state(),
                bot_module.OnboardingStates.waiting_model_video.state,
            )
            self.assertIn("видеокружок", text_message.answer.await_args.args[0])

            note = MagicMock()
            note.file_id = "video-note-1"
            circle = MagicMock()
            circle.from_user = SimpleNamespace(id=777003)
            circle.video_note = note
            circle.answer = AsyncMock()
            circle.answer_video = AsyncMock()
            circle.bot = MagicMock()
            circle.bot.send_video_note = AsyncMock()
            circle.bot.edit_message_text = AsyncMock()
            circle.bot.send_message = AsyncMock()
            await bot_module.handle_model_video_note(
                circle, self.state, settings, repository
            )
            circle.bot.send_video_note.assert_awaited_once_with(
                -5547564452,
                "video-note-1",
                reply_to_message_id=91,
            )
            self.assertEqual(repository.get_user(777003).video_note_file_id, "video-note-1")
            replies = [call.args[0] for call in circle.answer.await_args_list]
            self.assertEqual(replies, ["Заявка с видеокружком отправлена на проверку."])
            video = circle.answer_video.await_args
            self.assertTrue(str(video.args[0].path).endswith("assets/tariff.mp4"))
            caption = video.kwargs["caption"]
            self.assertEqual(video.kwargs["parse_mode"], "HTML")
            self.assertIn("Только для новых пользователей", caption)
            self.assertIn("подписки LITE", caption)
            self.assertIn("по работе с гостем", caption)
            self.assertIn("комментариям в геморах", caption)
            self.assertIn("СБП", caption)
            self.assertEqual(caption.count("<blockquote>"), 3)
            self.assertNotIn("BUSINESS", caption)
            self.assertNotIn("LITae", caption)
            self.assertNotIn("раьоте", caption)
            buttons = video.kwargs["reply_markup"].inline_keyboard
            self.assertEqual(
                [row[0].text for row in buttons],
                ["Промо", "Лайт", "Про 🔥", "Ввести ключ"],
            )
            self.assertIsNone(buttons[0][0].style)
            self.assertEqual(buttons[1][0].style, "danger")
            self.assertEqual(buttons[2][0].style, "success")
            group_text = circle.bot.edit_message_text.await_args.args[0]
            self.assertNotIn("/genkey", group_text)
            self.assertNotIn("Бизнес", group_text)
            issued = {}
            for label, plan in (("Промо", "PROMO"), ("Лайт", "LITE"), ("Про", "PRO")):
                self.assertIn(f"{label}: <code>PSC-", group_text)
                raw_key = group_text.split(f"{label}: <code>", 1)[1].split("</code>", 1)[0]
                issued[plan] = raw_key
            self.assertEqual(len(set(issued.values())), 3)
            for plan, raw_key in issued.items():
                activated = repository.activate_key(777003, raw_key)
                self.assertTrue(activated.ok, activated.message)
                self.assertEqual(activated.plan, plan)
            self.assertIsNone(await self.state.get_state())
            repository.close()

    async def test_agency_sends_live_site_before_paying_and_model_opens_the_menu(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            settings = _make_settings(Path(tmpdir) / "welcome.jpg")
            repository = AccessRepository(Path(tmpdir) / "access.sqlite3")
            repository.touch_user(777004, "agency")
            repository.set_contact(777004, "+79990001123")
            repository.set_application_anchors(777004, [(-5547564452, 91)])
            callback = MagicMock()
            callback.from_user = SimpleNamespace(id=777004)
            callback.answer = AsyncMock()
            callback.message = MagicMock()
            callback.message.answer = AsyncMock()
            await bot_module.cb_role_agency(
                callback, self.state, settings, repository
            )
            self.assertEqual(repository.get_user(777004).role, "agency")
            self.assertIn("ссылку на сайт", callback.message.answer.await_args.args[0])
            self.assertEqual(
                await self.state.get_state(),
                bot_module.OnboardingStates.waiting_agency_website.state,
            )

            site_message = MagicMock()
            site_message.from_user = SimpleNamespace(id=777004, username="agency")
            site_message.answer = AsyncMock()
            site_message.text = "фывапр"
            await bot_module.handle_agency_website(site_message, self.state, repository)
            self.assertIn("не похоже на адрес", site_message.answer.await_args.args[0])

            site_message.text = "dead-agency.ru"
            with patch.object(bot_module, "website_is_live", AsyncMock(return_value=False)):
                await bot_module.handle_agency_website(site_message, self.state, repository)
            self.assertIn("не открывается", site_message.answer.await_args.args[0])
            self.assertEqual(
                await self.state.get_state(),
                bot_module.OnboardingStates.waiting_agency_website.state,
            )

            site_message.text = "agency.ru"
            with patch.object(bot_module, "website_is_live", AsyncMock(return_value=True)):
                await bot_module.handle_agency_website(site_message, self.state, repository)
            self.assertEqual(repository.get_user(777004).website, "https://agency.ru")

            comment_message = MagicMock()
            comment_message.from_user = SimpleNamespace(id=777004, username="agency")
            comment_message.text = "Москва"
            comment_message.bot = MagicMock()
            comment_message.bot.edit_message_text = AsyncMock()
            comment_message.bot.send_message = AsyncMock()
            comment_message.answer_video = AsyncMock()
            await bot_module.handle_agency_comment(
                comment_message, self.state, settings, repository
            )
            self.assertEqual(repository.get_user(777004).comment, "Москва")
            self.assertEqual(repository.get_user(777004).website, "https://agency.ru")
            agency_video = comment_message.answer_video.await_args
            self.assertTrue(str(agency_video.args[0].path).endswith("assets/tariff.mp4"))
            agency_offer = agency_video.kwargs["caption"]
            self.assertEqual(agency_video.kwargs["parse_mode"], "HTML")
            self.assertIn("криптоперевод", agency_offer)
            self.assertIn("<blockquote>", agency_offer)
            self.assertIn("BUSINESS", agency_offer)
            self.assertNotIn("СБП", agency_offer)
            agency_buttons = agency_video.kwargs["reply_markup"].inline_keyboard
            self.assertEqual(
                [row[0].text for row in agency_buttons],
                ["Промо", "Лайт", "Про 🔥", "Бизнес", "Ввести ключ"],
            )
            agency_keys = comment_message.bot.edit_message_text.await_args.args[0]
            self.assertNotIn("/genkey", agency_keys)
            for label in ("Промо", "Лайт", "Про", "Бизнес"):
                self.assertIn(f"{label}: <code>PSC-", agency_keys)
            self.assertIsNone(await self.state.get_state())

            repository.add_key(
                "AGENCY-KEY",
                created_by=111111,
                assigned_to=777004,
                amount=50,
                duration_days=30,
                quota=300,
            )
            key_message = MagicMock()
            key_message.from_user = SimpleNamespace(id=777004, username="agency")
            key_message.text = "AGENCY-KEY"
            key_message.answer = AsyncMock()
            key_message.bot = MagicMock()
            key_message.bot.send_message = AsyncMock()
            key_message.answer_photo = AsyncMock()
            await bot_module.handle_access_key(
                key_message, self.state, repository, settings, crm=None
            )
            replies = [c.args[0] for c in key_message.answer.await_args_list if c.args]
            self.assertTrue(any("Авторизация завершена" in r for r in replies))
            self.assertIsNone(await self.state.get_state())
            notice = key_message.bot.send_message.await_args_list[-1].args[1]
            self.assertIn("Сайт: https://agency.ru", notice)
            self.assertIn("Комментарий: Москва", notice)

            repository.touch_user(777005, "model")
            repository.set_contact(777005, "+79990001124")
            repository.set_role(777005, "model")
            repository.add_key(
                "MODEL-OPEN",
                created_by=111111,
                assigned_to=777005,
                amount=50,
                duration_days=30,
                quota=300,
            )
            model_message = MagicMock()
            model_message.from_user = SimpleNamespace(id=777005, username="model")
            model_message.text = "MODEL-OPEN"
            model_message.answer = AsyncMock()
            model_message.answer_photo = AsyncMock()
            model_message.bot = MagicMock()
            model_message.bot.send_message = AsyncMock()
            await bot_module.handle_access_key(
                model_message, self.state, repository, settings, crm=None
            )
            self.assertIn(
                "Авторизация завершена",
                model_message.answer.await_args_list[0].args[0],
            )
            self.assertIn(
                bot_module.WELCOME_TEXT,
                model_message.answer.await_args_list[1].args[0],
            )
            posts = [
                call
                for call in model_message.answer.await_args_list
                if call.args and "https://presidentmodel.io/nomer/" in call.args[0]
            ]
            self.assertEqual(len(posts), 1)
            self.assertIn("Гость пишет в Telegram, а номера у вас ещё нет?", posts[0].args[0])
            self.assertFalse(posts[0].kwargs["link_preview_options"].is_disabled)
            button = posts[0].kwargs["reply_markup"].inline_keyboard[0][0]
            self.assertEqual(button.text, "ЧИТАТЬ СТАТЬЮ")
            self.assertEqual(button.url, "https://presidentmodel.io/nomer/")
            self.assertEqual(button.style, "primary")
            self.assertEqual(len(posts[0].kwargs["reply_markup"].inline_keyboard), 1)
            repository.close()

    async def test_fast_check_awaits_background_record_resolution(self) -> None:
        import asyncio

        report = CheckReport(
            check_type="phone",
            query="+79991112233",
            stats=CheckStats(total=1, not_visited=0, passed=0, unmarked=1),
            reviews=[],
            record_id=None,
        )
        ctx = bot_module.ActiveCheckContext(
            user_id=111111, chat_id=100, result_message_id=780, report=report
        )

        async def _slow_resolve() -> None:
            await asyncio.sleep(0.02)
            ctx.report = CheckReport(
                check_type=report.check_type,
                query=report.query,
                stats=report.stats,
                reviews=report.reviews,
                record_id="99901",
                searchn_url="/blacklist/searchn?tel=79991112233&nph=ok",
            )

        ctx.resolve_task = asyncio.create_task(_slow_resolve())
        token = self.active_checks.put(ctx)

        cb = MagicMock()
        cb.data = f"st:nebil:{token}"
        cb.from_user = SimpleNamespace(id=111111)
        cb.answer = AsyncMock()
        cb.message = MagicMock()
        cb.message.answer = AsyncMock()

        await bot_module.cb_select_status(cb, self.state, self.intimcity, self.active_checks)
        self.assertEqual(ctx.report.record_id, "99901")
        self.assertEqual(await self.state.get_state(), CheckStates.waiting_status_comment.state)

    async def test_select_status_retries_with_force_reload_if_background_missed(self) -> None:
        report = CheckReport(
            check_type="telegram",
            query="8612115749",
            stats=CheckStats(total=1, not_visited=0, passed=0, unmarked=1),
            reviews=[],
            record_id=None,
            record_ambiguous=True,
        )
        ctx = bot_module.ActiveCheckContext(
            user_id=111111,
            chat_id=100,
            result_message_id=781,
            report=report,
            before_ids={"16701614"},
        )
        token = self.active_checks.put(ctx)
        self.intimcity.resolve_record_id = AsyncMock(
            return_value=("16711611", False, "/blacklist/searchn?telegram_userid=8612115749&nph=ok")
        )

        cb = MagicMock()
        cb.data = f"st:nebil:{token}"
        cb.from_user = SimpleNamespace(id=111111)
        cb.answer = AsyncMock()
        cb.message = MagicMock()
        cb.message.answer = AsyncMock()

        await bot_module.cb_select_status(cb, self.state, self.intimcity, self.active_checks)
        self.intimcity.resolve_record_id.assert_awaited_once_with(
            check_type=CheckType.TELEGRAM,
            query_value="8612115749",
            before_ids={"16701614"},
            force_reload=True,
        )
        self.assertEqual(ctx.report.record_id, "16711611")
        self.assertEqual(await self.state.get_state(), CheckStates.waiting_status_comment.state)

    async def test_unresolvable_status_leaves_the_waiting_list(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            repository = AccessRepository(Path(tmpdir) / "access.sqlite3")
            report = CheckReport(
                check_type="phone",
                query="+79991112233",
                stats=CheckStats(total=1, not_visited=0, passed=0, unmarked=1),
                reviews=[],
                record_id=None,
            )
            waiting_id = repository.add_waiting_item(
                111111,
                100,
                "карточка",
                bot_module.dump_report(report),
            )
            ctx = bot_module.ActiveCheckContext(
                user_id=111111,
                chat_id=100,
                result_message_id=1,
                report=report,
                waiting_id=waiting_id,
            )
            token = self.active_checks.put(ctx)
            self.intimcity.resolve_record_id = AsyncMock(return_value=(None, True, None))
            cb = MagicMock()
            cb.data = f"st:nebil:{token}"
            cb.from_user = SimpleNamespace(id=111111)
            cb.answer = AsyncMock()
            cb.message = MagicMock()
            cb.message.answer = AsyncMock()

            await bot_module.cb_select_status(
                cb, self.state, self.intimcity, self.active_checks, repository
            )

            self.assertEqual(repository.open_waiting_items(111111), [])
            self.assertIn("Лист ожидания пуст", cb.message.answer.await_args.args[0])
            self.assertEqual(
                cb.message.answer.await_args.kwargs["reply_markup"].keyboard[1][0].text,
                "📋 Мой лист ожидания (0)",
            )
            repository.close()

    async def test_old_status_button_finds_the_site_row_after_restart(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            repository = AccessRepository(Path(tmpdir) / "access.sqlite3")
            report = CheckReport(
                check_type="phone",
                query="+79991112233",
                stats=CheckStats(total=1, not_visited=0, passed=0, unmarked=1),
                reviews=[],
                record_id=None,
            )
            repository.add_waiting_item(
                111111,
                100,
                "карточка +79991112233",
                bot_module.dump_report(report),
            )
            order: list[str] = []

            async def resolve_record_id(**_kwargs):
                order.append("resolve")
                return ("55501", False, "/blacklist/searchn?tel=79991112233&nph=ok")

            async def answer(*_args, **_kwargs):
                order.append("answer")

            self.intimcity.resolve_record_id = AsyncMock(side_effect=resolve_record_id)
            cb = MagicMock()
            cb.data = "st:prohod:deadtoken"
            cb.from_user = SimpleNamespace(id=111111)
            cb.answer = AsyncMock(side_effect=answer)
            cb.message = MagicMock()
            cb.message.message_id = 36
            cb.message.text = "карточка +79991112233"
            cb.message.html_text = None
            cb.message.caption = None
            cb.message.answer = AsyncMock()

            await bot_module.cb_select_status(
                cb, self.state, self.intimcity, self.active_checks, repository
            )

            self.intimcity.resolve_record_id.assert_awaited_once()
            self.assertEqual(await self.state.get_state(), CheckStates.waiting_status_comment.state)
            revived = self.active_checks.get("deadtoken")
            self.assertIsNotNone(revived)
            self.assertEqual(revived.report.record_id, "55501")
            self.assertEqual(repository.open_waiting_items(111111)[0].id, revived.waiting_id)
            stored = bot_module.load_report(repository.open_waiting_items(111111)[0].report_json)
            self.assertEqual(stored.record_id, "55501")
            self.assertEqual(order, ["answer", "resolve"])
            repository.close()

    async def test_saved_card_answers_without_touching_another_contact(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            repository = AccessRepository(Path(tmpdir) / "access.sqlite3")
            report = CheckReport(
                check_type="phone",
                query="+79990000001",
                stats=CheckStats(total=1, not_visited=0, passed=0, unmarked=1),
                reviews=[],
                record_id=None,
            )
            repository.add_waiting_item(
                111111,
                100,
                "другой гость +79990000001",
                bot_module.dump_report(report),
            )
            self.intimcity.resolve_record_id = AsyncMock()
            cb = MagicMock()
            cb.data = "st:nebil:deadtoken"
            cb.from_user = SimpleNamespace(id=111111)
            cb.answer = AsyncMock()
            cb.message = MagicMock()
            cb.message.message_id = 40
            cb.message.text = "уже отмеченная карточка +79990000002"
            cb.message.html_text = None
            cb.message.caption = None
            cb.message.answer = AsyncMock()

            await bot_module.cb_select_status(
                cb, self.state, self.intimcity, self.active_checks, repository
            )

            self.intimcity.resolve_record_id.assert_not_awaited()
            cb.answer.assert_awaited_once()
            self.assertTrue(cb.answer.call_args.kwargs.get("show_alert"))
            self.assertEqual(len(repository.open_waiting_items(111111)), 1)
            repository.close()

    async def test_skip_saves_immediately_and_removes_the_prompt(self) -> None:
        report = CheckReport(
            check_type="phone",
            query="+79991112233",
            stats=CheckStats(total=1, not_visited=0, passed=0, unmarked=1),
            reviews=[],
            record_id="55501",
        )
        token = self.active_checks.put(
            bot_module.ActiveCheckContext(
                user_id=111111,
                chat_id=100,
                result_message_id=777,
                report=report,
            )
        )
        await self.state.set_state(CheckStates.waiting_status_comment)
        await self.state.update_data(
            pending_token=token,
            pending_status="nebil",
            pending_comment="",
            status_prompt_id=55,
        )
        self.intimcity.apply_status_and_comment = AsyncMock(
            return_value=(report, "Статус сохранён")
        )
        cb = MagicMock()
        cb.data = "st_act:skip"
        cb.from_user = SimpleNamespace(id=111111)
        cb.answer = AsyncMock()
        cb.message = MagicMock()
        cb.message.message_id = 55
        cb.message.edit_text = AsyncMock()
        cb.message.delete = AsyncMock()
        cb.message.answer = AsyncMock()

        await bot_module.cb_skip_comment(
            cb,
            self.state,
            self.active_checks,
            bot=self.bot,
            intimcity=self.intimcity,
        )
        await _let_background_run()

        cb.answer.assert_awaited()
        self.intimcity.apply_status_and_comment.assert_awaited_once()
        self.assertEqual(
            self.intimcity.apply_status_and_comment.await_args.kwargs["comment"],
            "",
        )
        cb.message.delete.assert_awaited()
        saved = cb.message.answer.await_args.args[0]
        self.assertIn("✅ Изменения сохранены.", saved)
        self.assertIn("Статус сохранён", saved)
        self.bot.send_message.assert_not_awaited()
        self.bot.edit_message_text.assert_not_awaited()
        self.assertIsNone(self.active_checks.get(token))

    async def test_status_flow_nebil_with_comment_and_save(self) -> None:
        initial_report = CheckReport(
            check_type="phone",
            query="+79991112233",
            stats=CheckStats(total=2, not_visited=1, passed=0, unmarked=1),
            reviews=[],
            record_id="55501",
            searchn_url="/blacklist/searchn?tel=%2B79991112233&nph=xyz",
        )
        updated_report = CheckReport(
            check_type="phone",
            query="+79991112233",
            stats=CheckStats(total=2, not_visited=2, passed=0, unmarked=0),
            reviews=[],
            record_id=None,
        )
        self.intimcity.apply_status_and_comment = AsyncMock(
            return_value=(updated_report, "✅ Статус сохранён: 🟡 Не были\n💬 Комментарий: Не приехал")
        )

        token = self.active_checks.put(
            bot_module.ActiveCheckContext(
                user_id=111111,
                chat_id=100,
                result_message_id=777,
                report=initial_report,
            )
        )

        # Step 1: Click 🟡 Не были
        cb1 = MagicMock()
        cb1.data = f"st:nebil:{token}"
        cb1.from_user = SimpleNamespace(id=111111)
        cb1.answer = AsyncMock()
        cb1.message = MagicMock()
        cb1.message.answer = AsyncMock()
        await bot_module.cb_select_status(cb1, self.state, self.intimcity, self.active_checks)
        self.assertEqual(await self.state.get_state(), CheckStates.waiting_status_comment.state)

        # Step 2: Enter comment -> preview shown
        msg_comment = MagicMock()
        msg_comment.text = "Не приехал"
        msg_comment.from_user = SimpleNamespace(id=111111)
        msg_comment.answer = AsyncMock()
        await bot_module.handle_status_comment_input(msg_comment, self.state, self.active_checks)
        self.assertEqual(await self.state.get_state(), CheckStates.confirming_status.state)
        self.assertIn("Предварительный просмотр", msg_comment.answer.call_args.args[0])
        self.assertIn("Не приехал", msg_comment.answer.call_args.args[0])

        # Step 3: Confirm save
        cb_save = MagicMock()
        cb_save.data = "st_act:save"
        cb_save.from_user = SimpleNamespace(id=111111)
        cb_save.answer = AsyncMock()
        cb_save.message = MagicMock()
        cb_save.message.edit_text = AsyncMock()
        cb_save.message.answer = AsyncMock()
        cb_save.message.delete = AsyncMock()

        await bot_module.cb_confirm_save_status(
            cb_save, self.state, self.bot, self.intimcity, self.active_checks
        )
        await _let_background_run()

        self.intimcity.apply_status_and_comment.assert_awaited_once_with(
            check_type=CheckType.PHONE,
            query_value="+79991112233",
            record_id="55501",
            status=RecordStatus.NEBIL,
            comment="Не приехал",
            searchn_url="/blacklist/searchn?tel=%2B79991112233&nph=xyz",
        )
        self.bot.edit_message_text.assert_not_awaited()
        self.bot.send_message.assert_not_awaited()
        self.bot.edit_message_reply_markup.assert_awaited_once()
        self.assertEqual(
            self.bot.edit_message_reply_markup.await_args.kwargs["reply_markup"].inline_keyboard,
            [],
        )
        cb_save.message.delete.assert_awaited()
        saved = cb_save.message.answer.await_args.args[0]
        self.assertIn("✅ Изменения сохранены.", saved)
        self.assertIn("✅ Статус сохранён: ⚪ Не были", saved)
        self.assertIn("Не приехал", saved)
        self.assertIsNone(self.active_checks.get(token))
        self.assertIsNone(await self.state.get_state())

    async def test_status_flow_skip_and_cancel_and_gemor_requires_comment(self) -> None:
        report = CheckReport(
            check_type="telegram",
            query="123456789",
            stats=CheckStats(total=1, not_visited=0, passed=0, unmarked=1),
            reviews=[],
            record_id="88801",
        )
        token = self.active_checks.put(
            bot_module.ActiveCheckContext(
                user_id=111111, chat_id=100, result_message_id=778, report=report
            )
        )

        # Gemor cannot skip comment
        cb_gemor = MagicMock()
        cb_gemor.data = f"st:gemor:{token}"
        cb_gemor.from_user = SimpleNamespace(id=111111)
        cb_gemor.answer = AsyncMock()
        cb_gemor.message = MagicMock()
        cb_gemor.message.answer = AsyncMock()
        await bot_module.cb_select_status(cb_gemor, self.state, self.intimcity, self.active_checks)

        cb_skip = MagicMock()
        cb_skip.data = "st_act:skip"
        cb_skip.from_user = SimpleNamespace(id=111111)
        cb_skip.answer = AsyncMock()
        cb_skip.message = MagicMock()
        cb_skip.message.edit_text = AsyncMock()
        await bot_module.cb_skip_comment(cb_skip, self.state, self.active_checks)
        cb_skip.answer.assert_awaited_with("Для статуса «Геморы» комментарий обязателен.", show_alert=True)
        self.assertEqual(await self.state.get_state(), CheckStates.waiting_status_comment.state)

        # Cancel clears state without calling intimcity
        cb_cancel = MagicMock()
        cb_cancel.data = "st_act:cancel"
        cb_cancel.from_user = SimpleNamespace(id=111111)
        cb_cancel.answer = AsyncMock()
        cb_cancel.message = MagicMock()
        cb_cancel.message.edit_text = AsyncMock()
        await bot_module.cb_cancel_status(cb_cancel, self.state)
        self.assertIsNone(await self.state.get_state())

    async def test_ambiguous_record_blocks_status_selection(self) -> None:
        report = CheckReport(
            check_type="phone",
            query="+79991112233",
            stats=CheckStats(total=1, not_visited=0, passed=0, unmarked=1),
            reviews=[],
            record_id=None,
            record_ambiguous=True,
        )
        token = self.active_checks.put(
            bot_module.ActiveCheckContext(
                user_id=111111, chat_id=100, result_message_id=779, report=report
            )
        )
        cb = MagicMock()
        cb.data = f"st:prohod:{token}"
        cb.from_user = SimpleNamespace(id=111111)
        cb.answer = AsyncMock()
        cb.message = MagicMock()
        cb.message.answer = AsyncMock()
        self.intimcity.resolve_record_id = AsyncMock(return_value=(None, True, None))
        await bot_module.cb_select_status(cb, self.state, self.intimcity, self.active_checks)
        cb.answer.assert_awaited_once()
        self.assertFalse(cb.answer.call_args.kwargs.get("show_alert"))
        self.assertIn("нельзя отметить", cb.message.answer.await_args.args[0])
        self.assertIsNone(await self.state.get_state())

    async def test_service_safety_guards_without_touching_site(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            svc = IntimCityService(_make_settings(Path(tmpdir) / "welcome.jpg"))
            with self.assertRaises(IntimCityError):
                await svc.apply_status_and_comment(
                    check_type=CheckType.PHONE,
                    query_value="+79991112233",
                    record_id=None,
                    status=RecordStatus.NEBIL,
                )
            with self.assertRaises(IntimCityError):
                await svc.apply_status_and_comment(
                    check_type=CheckType.PHONE,
                    query_value="+79991112233",
                    record_id="12345",
                    status=RecordStatus.GEMOR,
                    comment="   ",
                )

    async def test_check_page_stays_on_the_mirror_that_opened(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            svc = IntimCityService(_make_settings(Path(tmpdir) / "welcome.jpg"))
            mirror = SimpleNamespace(url="https://m.intimcity.bid/user.php")
            self.assertEqual(
                svc._check_page_url(mirror),
                "https://m.intimcity.bid/blacklist/probiv",
            )
            self.assertFalse(svc._on_check_page(mirror))
            cabinet = SimpleNamespace(url="https://a.intimcity.bid/user.php")
            self.assertEqual(
                svc._check_page_url(cabinet),
                "https://a.intimcity.bid/blacklist/probiv",
            )
            auth = SimpleNamespace(url="https://auth.intim-city.lol/login")
            self.assertEqual(
                svc._check_page_url(auth),
                "https://rlc.intimcity.cards/blacklist/probiv",
            )

    async def test_check_fast_fails_fast_on_timeout(self) -> None:
        from playwright.async_api import TimeoutError as PlaywrightTimeoutError

        with tempfile.TemporaryDirectory() as tmpdir:
            svc = IntimCityService(_make_settings(Path(tmpdir) / "welcome.jpg"))
            svc._run_check_once_locked = AsyncMock(
                side_effect=PlaywrightTimeoutError("Timed out waiting for popup")
            )
            svc._close_browser_locked = AsyncMock()

            with self.assertRaises(IntimCityTimeoutError):
                await svc.check_fast(CheckType.PHONE, "+79091573940")
            svc._run_check_once_locked.assert_awaited_once()
            svc._close_browser_locked.assert_awaited_once()

    async def test_check_fast_queue_wait_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            svc = IntimCityService(_make_settings(Path(tmpdir) / "welcome.jpg"))
            await svc._lock.acquire()
            try:
                with self.assertRaises(IntimCityTimeoutError):
                    await svc.check_fast(
                        CheckType.PHONE,
                        "+79091573940",
                        queue_wait_sec=0.01,
                    )
            finally:
                svc._lock.release()


    async def test_waiting_list_archives_and_reminds_with_the_whole_pack(self) -> None:
        from datetime import datetime, timedelta, timezone

        with tempfile.TemporaryDirectory() as tmpdir:
            repository = AccessRepository(Path(tmpdir) / "access.sqlite3")
            report = CheckReport(
                check_type="phone",
                query="+79991112233",
                stats=CheckStats(total=1, not_visited=0, passed=0, unmarked=1),
                reviews=[],
            )
            ctx = bot_module.ActiveCheckContext(
                user_id=111111,
                chat_id=100,
                result_message_id=1,
                report=report,
                displayed_text="карточка гостя",
            )
            token = self.active_checks.put(ctx)
            callback = MagicMock()
            callback.data = f"wait:{token}"
            callback.from_user = SimpleNamespace(id=111111)
            callback.answer = AsyncMock()
            callback.message = MagicMock()
            callback.message.answer = AsyncMock()

            await bot_module.cb_waiting_list(callback, self.active_checks, repository)
            confirmation = callback.message.answer.await_args_list[0]
            self.assertIn("добавлен в лист ожидания", confirmation.args[0])
            self.assertIsNone(confirmation.kwargs.get("reply_markup"))
            refreshed = callback.message.answer.await_args_list[1].kwargs["reply_markup"]
            self.assertEqual(refreshed.keyboard[0][0].text, "Новый гость")
            self.assertEqual(refreshed.keyboard[0][0].style, "success")
            self.assertEqual(refreshed.keyboard[1][0].text, "📋 Мой лист ожидания (1)")

            self.assertIsNotNone(ctx.waiting_id)
            self.assertEqual(
                repository.open_waiting_items(111111)[0].message_text,
                "карточка гостя",
            )
            self.assertEqual(
                await bot_module.dispatch_waiting_reminders(
                    self.bot, repository, self.active_checks
                ),
                0,
            )

            repository.add_waiting_item(
                111111,
                100,
                "вторая карточка",
                bot_module.dump_report(report),
                remind_at=datetime.now(timezone.utc) - timedelta(minutes=1),
            )
            sent = await bot_module.dispatch_waiting_reminders(
                self.bot, repository, self.active_checks
            )
            self.assertEqual(sent, 1)
            texts = [call.args[1] for call in self.bot.send_message.await_args_list]
            self.assertIn("не сможем продолжить", texts[-1])
            self.assertIn("выше", texts[-1])
            self.assertNotIn("ниже", texts[-1])
            self.assertTrue(any("карточка гостя" in text for text in texts[:-1]))
            self.assertTrue(any("вторая карточка" in text for text in texts[:-1]))
            self.assertEqual(
                await bot_module.dispatch_waiting_reminders(
                    self.bot, repository, self.active_checks
                ),
                0,
            )
            repository.close()


    async def test_missing_unmarked_record_leaves_the_waiting_list(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            repository = AccessRepository(Path(tmpdir) / "access.sqlite3")
            report = CheckReport(
                check_type="phone",
                query="+79991112233",
                stats=CheckStats(total=1, not_visited=0, passed=0, unmarked=1),
                reviews=[],
                record_id="55501",
            )
            waiting_id = repository.add_waiting_item(
                111111,
                100,
                "карточка гостя",
                bot_module.dump_report(report),
            )
            token = self.active_checks.put(
                bot_module.ActiveCheckContext(
                    user_id=111111,
                    chat_id=100,
                    result_message_id=777,
                    report=report,
                    waiting_id=waiting_id,
                )
            )
            await self.state.set_state(CheckStates.confirming_status)
            await self.state.update_data(
                pending_token=token,
                pending_status="nebil",
                pending_comment="",
            )
            self.intimcity.apply_status_and_comment = AsyncMock(
                side_effect=bot_module.RecordNotInUnmarkedError("gone")
            )
            callback = MagicMock()
            callback.data = "st_act:save"
            callback.from_user = SimpleNamespace(id=111111, username="model")
            callback.answer = AsyncMock()
            callback.message = MagicMock()
            callback.message.edit_text = AsyncMock()
            callback.message.answer = AsyncMock()

            await bot_module.cb_confirm_save_status(
                callback,
                self.state,
                self.bot,
                self.intimcity,
                self.active_checks,
                access_repository=repository,
            )
            self.assertIn(
                "✅ Изменения сохранены.",
                callback.message.answer.await_args.args[0],
            )
            self.intimcity.apply_status_and_comment.assert_not_awaited()
            await _let_background_run()

            self.assertEqual(repository.open_waiting_items(111111), [])
            notice = self.bot.send_message.await_args.args[1]
            self.assertIn("уже не числится среди неотвеченных", notice)
            repository.close()

    async def test_failed_background_save_returns_the_buttons(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            repository = AccessRepository(Path(tmpdir) / "access.sqlite3")
            report = CheckReport(
                check_type="phone",
                query="+79991112233",
                stats=CheckStats(total=1, not_visited=0, passed=0, unmarked=1),
                reviews=[],
                record_id="55501",
            )
            waiting_id = repository.add_waiting_item(
                111111, 100, "карточка", bot_module.dump_report(report)
            )
            token = self.active_checks.put(
                bot_module.ActiveCheckContext(
                    user_id=111111,
                    chat_id=100,
                    result_message_id=777,
                    report=report,
                    waiting_id=waiting_id,
                )
            )
            await self.state.set_state(CheckStates.confirming_status)
            await self.state.update_data(
                pending_token=token, pending_status="nebil", pending_comment=""
            )
            self.intimcity.apply_status_and_comment = AsyncMock(
                side_effect=bot_module.IntimCityError("Сайт не ответил.")
            )
            callback = MagicMock()
            callback.data = "st_act:save"
            callback.from_user = SimpleNamespace(id=111111, username="model")
            callback.answer = AsyncMock()
            callback.message = MagicMock()
            callback.message.answer = AsyncMock()

            await bot_module.cb_confirm_save_status(
                callback,
                self.state,
                self.bot,
                self.intimcity,
                self.active_checks,
                access_repository=repository,
            )
            self.assertEqual(repository.open_waiting_items(111111), [])
            await _let_background_run()

            self.assertEqual(len(repository.open_waiting_items(111111)), 1)
            warning = self.bot.send_message.await_args.args[1]
            self.assertIn("не сохранился", warning)
            self.assertIn("Сайт не ответил.", warning)
            markup = self.bot.edit_message_reply_markup.await_args.kwargs["reply_markup"]
            new_token = markup.inline_keyboard[0][0].callback_data.split(":")[2]
            restored = self.active_checks.get(new_token)
            self.assertIsNotNone(restored)
            self.assertFalse(restored.saved)
            repository.close()


    async def test_passing_status_asks_amount_and_stores_it(self) -> None:
        from keyboards import premium_amount_keyboard

        report = CheckReport(
            check_type="phone",
            query="+79991112233",
            stats=CheckStats(total=1, not_visited=0, passed=0, unmarked=1),
            reviews=[],
            record_id="55501",
        )
        token = self.active_checks.put(
            bot_module.ActiveCheckContext(
                user_id=111111,
                chat_id=100,
                result_message_id=777,
                report=report,
            )
        )
        await self.state.set_state(CheckStates.confirming_status)
        await self.state.update_data(
            pending_token=token,
            pending_status="prohod",
            pending_comment="",
        )
        self.intimcity.apply_status_and_comment = AsyncMock(
            return_value=(report, "✅ Статус сохранён: 🟢 Проходящие")
        )
        asks = bot_module.PremiumAskStore()
        callback = MagicMock()
        callback.data = "st_act:save"
        callback.from_user = SimpleNamespace(id=111111, username="model")
        callback.answer = AsyncMock()
        callback.message = MagicMock()
        callback.message.edit_text = AsyncMock()
        callback.message.answer = AsyncMock()

        await bot_module.cb_confirm_save_status(
            callback,
            self.state,
            self.bot,
            self.intimcity,
            self.active_checks,
            premium_asks=asks,
        )

        callback.message.answer.assert_awaited()
        self.assertEqual(
            callback.message.answer.await_args_list[0].args[0],
            "Сколько гость оставил?",
        )
        ask = asks.pop(token)
        self.assertIsNotNone(ask)
        self.assertEqual(ask.query, "+79991112233")

        keyboard = premium_amount_keyboard(token)
        labels = [button.text for row in keyboard.inline_keyboard for button in row]
        self.assertEqual(
            labels,
            ["от 1 до 30 тыс.", "от 30 до 70 тыс.", "от 70 до 100 тыс.", "Новый гость"],
        )
        self.assertEqual(keyboard.inline_keyboard[3][0].style, "success")

        asks.put(token, ask)
        crm = MagicMock()
        crm.append_premium_guest = AsyncMock()
        amount = MagicMock()
        amount.data = f"prem:b:{token}"
        amount.from_user = SimpleNamespace(id=111111, username="model")
        amount.answer = AsyncMock()
        amount.message = MagicMock()
        amount.message.edit_text = AsyncMock()
        amount.message.answer = AsyncMock()
        await bot_module.cb_premium_amount(amount, self.state, asks, crm)
        crm.append_premium_guest.assert_awaited_once_with(
            telegram_id=111111,
            username="model",
            contact="+79991112233",
            amount="от 30 до 70 тыс.",
        )
        self.assertEqual(await self.state.get_state(), CheckStates.waiting_phone.state)
        self.assertIn("Сумма записана", amount.message.edit_text.await_args.args[0])




class TestOutageRecovery(unittest.IsolatedAsyncioTestCase):
    def test_maintenance_page_is_recognized(self) -> None:
        self.assertTrue(is_maintenance_page("На сайте ведутся технические работы"))
        self.assertTrue(is_maintenance_page("Сервис временно недоступен"))
        self.assertFalse(is_maintenance_page("Форма проверки номера"))

    async def test_probe_confirms_the_search_form(self) -> None:
        service = IntimCityService.__new__(IntimCityService)
        service._lock = asyncio.Lock()
        service._stage = ""
        page = MagicMock()
        page.locator.return_value.first.wait_for = AsyncMock()
        service._ensure_browser_locked = AsyncMock(return_value=page)
        service._open_target_page_locked = AsyncMock()
        service._page_is_maintenance = AsyncMock(return_value=False)
        service._is_login_required = AsyncMock(return_value=False)
        service._on_check_page = MagicMock(return_value=True)
        service._is_probiv_page_ready_locked = AsyncMock(return_value=True)

        self.assertTrue(await service.probe_search())
        page.locator.assert_called_with("form#phone_form input#tel")

        service._on_check_page = MagicMock(return_value=False)
        self.assertFalse(await service.probe_search())

        service._on_check_page = MagicMock(return_value=True)
        service._page_is_maintenance = AsyncMock(return_value=True)
        self.assertFalse(await service.probe_search())
        service._is_probiv_page_ready_locked.assert_awaited_once()

    def _keep_warm_service(self, page: MagicMock) -> IntimCityService:
        service = IntimCityService.__new__(IntimCityService)
        service._lock = asyncio.Lock()
        service._stage = ""
        service._ensure_browser_locked = AsyncMock(return_value=page)
        service._open_target_page_locked = AsyncMock()
        service._is_login_required = AsyncMock(return_value=False)
        service._perform_login_locked = AsyncMock()
        service._needs_access_code = AsyncMock(return_value=False)
        service._is_probiv_page_ready_locked = AsyncMock(return_value=True)
        service._save_storage_state_locked = AsyncMock()
        service._close_browser_locked = AsyncMock()
        return service

    async def test_keep_warm_refreshes_live_session(self) -> None:
        page = MagicMock()
        page.evaluate = AsyncMock(return_value=1)
        service = self._keep_warm_service(page)

        await service.keep_warm()

        service._save_storage_state_locked.assert_awaited_once()
        service._close_browser_locked.assert_not_awaited()

    async def test_keep_warm_restarts_dead_browser(self) -> None:
        page = MagicMock()
        page.evaluate = AsyncMock(side_effect=PlaywrightError("Target page closed"))
        service = self._keep_warm_service(page)

        await service.keep_warm()

        service._close_browser_locked.assert_awaited_once()
        service._save_storage_state_locked.assert_not_awaited()

    async def test_keep_warm_skips_while_check_runs(self) -> None:
        page = MagicMock()
        service = self._keep_warm_service(page)
        await service._lock.acquire()

        await service.keep_warm()

        service._ensure_browser_locked.assert_not_awaited()

    def _access_code_service(self, code: str, body: str, still_locked: bool) -> tuple:
        service = IntimCityService.__new__(IntimCityService)
        service._settings = SimpleNamespace(
            intimcity_access_code=code,
            intimcity_url="https://rlc.intimcity.cards/blacklist/probiv",
            request_timeout_ms=1000,
        )
        service._stage = ""
        service._open_target_page_locked = AsyncMock()
        service._needs_access_code = AsyncMock(return_value=still_locked)
        service._save_storage_state_locked = AsyncMock()
        page = MagicMock()
        page.url = "https://rlc.intimcity.cards/blacklist/access"
        page.goto = AsyncMock()
        page.evaluate = AsyncMock(return_value=body)
        field = MagicMock()
        field.fill = AsyncMock()
        page.locator.return_value.first.locator.return_value.first = field
        page.get_by_role.return_value.first.click = AsyncMock()
        navigation = MagicMock()
        navigation.__aenter__ = AsyncMock()
        navigation.__aexit__ = AsyncMock(return_value=False)
        page.expect_navigation.return_value = navigation
        return service, page, field

    async def test_access_code_is_entered_and_session_saved(self) -> None:
        service, page, field = self._access_code_service("12345", "Пробивка", False)

        await service._enter_access_code_locked(page)

        field.fill.assert_awaited_once_with("12345")
        service._save_storage_state_locked.assert_awaited_once()

    async def test_rejected_access_code_raises(self) -> None:
        service, page, _ = self._access_code_service("1", "Не верный код", True)

        with self.assertRaises(IntimCityError):
            await service._enter_access_code_locked(page)
        service._save_storage_state_locked.assert_not_awaited()

    async def test_missing_access_code_raises_without_navigation(self) -> None:
        service, page, _ = self._access_code_service("", "", True)

        with self.assertRaises(IntimCityError):
            await service._enter_access_code_locked(page)
        page.goto.assert_not_awaited()

    def test_safe_error_text_masks_phone(self) -> None:
        text = _safe_error_text(PlaywrightError("fill 79991234567 failed\ncall log"))
        self.assertNotIn("79991234567", text)
        self.assertNotIn("call log", text)

    async def test_recovery_notifies_each_chat_once_and_stops(self) -> None:
        sent: list[tuple[int, str]] = []
        probes = {"search": 0}

        async def search_ready() -> bool:
            probes["search"] += 1
            return probes["search"] >= 2

        async def secondary_ready() -> bool:
            return True

        async def send(chat_id: int, text: str) -> None:
            sent.append((chat_id, text))

        watch = bot_module.SourceRecoveryWatch(
            search_ready,
            secondary_ready,
            send,
            interval_sec=120,
            sleep=AsyncMock(),
        )
        await watch.note_outage(10)
        await watch.note_outage(10)
        await watch.note_outage(11)
        task = watch._task
        assert task is not None
        await task

        self.assertEqual(sorted(chat_id for chat_id, _ in sent), [10, 11])
        self.assertEqual({text for _, text in sent}, {bot_module.RECOVERY_MESSAGE})
        self.assertFalse(watch.running())
        self.assertEqual(watch.pending_chats(), set())
        self.assertGreaterEqual(probes["search"], 2)

        await watch.note_restored()
        self.assertEqual(len(sent), 2)

    async def test_live_check_ends_the_outage_without_a_second_notice(self) -> None:
        sent: list[int] = []

        async def sleep(_delay: float) -> None:
            await asyncio.Future()

        async def send(chat_id: int, _text: str) -> None:
            sent.append(chat_id)

        watch = bot_module.SourceRecoveryWatch(
            AsyncMock(return_value=False),
            AsyncMock(return_value=False),
            send,
            sleep=sleep,
        )
        await watch.note_outage(7)
        await asyncio.sleep(0)
        await watch.note_restored()
        await watch.note_restored()
        self.assertEqual(sent, [7])
        self.assertFalse(watch.running())

    async def test_outage_report_keeps_second_source_and_success_stays_clean(self) -> None:
        sent: list[int] = []

        async def sleep(_delay: float) -> None:
            await asyncio.Future()

        async def send(chat_id: int, _text: str) -> None:
            sent.append(chat_id)

        watch = bot_module.SourceRecoveryWatch(
            AsyncMock(return_value=False),
            AsyncMock(return_value=True),
            send,
            sleep=sleep,
        )
        message = MagicMock()
        status = MagicMock()
        status.edit_text = AsyncMock()
        status.chat = SimpleNamespace(id=100)
        status.message_id = 7
        message.answer = AsyncMock(return_value=status)
        message.chat = SimpleNamespace(id=55)
        message.from_user = SimpleNamespace(id=111111)
        state = FSMContext(
            storage=MemoryStorage(),
            key=StorageKey(bot_id=1, chat_id=55, user_id=111111),
        )
        intimcity = MagicMock(spec=IntimCityService)
        intimcity.check_fast = AsyncMock(
            side_effect=IntimCityTimeoutError("форма проверки")
        )
        secondary = MagicMock()
        secondary.check = AsyncMock(return_value="<b>Иванов</b>")

        await bot_module._execute_check(
            message,
            state,
            intimcity,
            bot_module.ActiveCheckStore(),
            CheckType.PHONE,
            "+79991234567",
            secondary,
            None,
            None,
            watch,
        )
        shown = status.edit_text.await_args.args[0]
        self.assertIn("Ведутся временные технические работы", shown)
        self.assertIn("Геморы неизвестны", shown)
        self.assertIn("<b>Иванов</b>", shown)
        self.assertNotIn("Первоход", shown)
        self.assertNotIn("Геморы не найдены", shown)
        self.assertEqual(watch.pending_chats(), {55})
        buttons = status.edit_text.await_args.kwargs["reply_markup"].inline_keyboard[0]
        self.assertEqual(
            [button.callback_data.split(":")[1] for button in buttons],
            ["prohod", "nebil", "gemor"],
        )

        intimcity.check_fast = AsyncMock(
            return_value=(
                CheckReport(
                    check_type="phone",
                    query="+79991234567",
                    stats=CheckStats(total=0, not_visited=0, passed=0, unmarked=0),
                    reviews=[],
                ),
                set(),
            )
        )
        await bot_module._execute_check(
            message,
            state,
            intimcity,
            bot_module.ActiveCheckStore(),
            CheckType.PHONE,
            "+79991234567",
            secondary,
            None,
            None,
            watch,
        )
        restored = status.edit_text.await_args.args[0]
        self.assertIn("Первоход", restored)
        self.assertIn("Геморы не найдены", restored)
        self.assertEqual(sent, [55])
        self.assertFalse(watch.running())


class TestBottomMenu(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.storage = MemoryStorage()
        self.state = FSMContext(
            storage=self.storage,
            key=StorageKey(bot_id=1, chat_id=100, user_id=111111),
        )

    def test_menu_is_handled_before_phone_input(self) -> None:
        names = [handler.callback.__name__ for handler in bot_module.router.message.handlers]
        self.assertLess(
            names.index("handle_bottom_menu"),
            names.index("handle_phone_input"),
        )

    def test_subscription_status_uses_the_paid_balance(self) -> None:
        self.assertEqual(bot_module.format_money(1250), "1 250 $")
        self.assertEqual(bot_module.format_money(50), "50 $")
        text = bot_module.format_subscription_status(None, unlimited=False)
        self.assertEqual(
            text,
            "💳 Статус подписки\n"
            "\n"
            "Тариф: нет\n"
            "Осталось запросов: 0\n"
            "Баланс: 0 $",
        )

    async def test_menu_buttons_keep_the_phone_prompt_open(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            settings = _make_settings(Path(tmpdir) / "welcome.jpg")
            repository = AccessRepository(Path(tmpdir) / "access.sqlite3")
            repository.touch_user(222, "model")
            repository.set_membership_verified(222)
            repository.set_contact(222, "+79990001122")
            repository.add_key(
                "PSC-TEST",
                created_by=111111,
                assigned_to=222,
                amount=1250,
                duration_days=30,
                quota=300,
            )
            repository.activate_key(222, "PSC-TEST")
            repository.consume_request(222)
            report = CheckReport(
                check_type="phone",
                query="+79990001122",
                stats=CheckStats(total=1, not_visited=0, passed=0, unmarked=1),
                reviews=[],
            )
            repository.add_waiting_item(
                222,
                100,
                "карточка гостя",
                bot_module.dump_report(report),
            )
            await self.state.set_state(CheckStates.waiting_phone.state)
            message = MagicMock()
            message.from_user = SimpleNamespace(id=222, username="model")
            message.chat = SimpleNamespace(id=100)
            message.answer = AsyncMock()
            message.bot = MagicMock()
            message.bot.send_message = AsyncMock(
                return_value=SimpleNamespace(message_id=8)
            )
            active_checks = bot_module.ActiveCheckStore()

            message.text = "📋 Мой лист ожидания (1)"
            await bot_module.handle_bottom_menu(
                message, repository, active_checks, settings
            )
            self.assertEqual(await self.state.get_state(), CheckStates.waiting_phone.state)
            self.assertEqual(message.bot.send_message.await_args.args[1], "карточка гостя")
            self.assertNotIn(
                bot_module.WAITING_BLOCK_TEXT,
                [call.args[1] for call in message.bot.send_message.await_args_list],
            )

            message.text = "🛠 Техподдержка"
            await bot_module.handle_bottom_menu(
                message, repository, active_checks, settings
            )
            support_button = message.answer.await_args.kwargs["reply_markup"].inline_keyboard[0][0]
            self.assertEqual(support_button.text, "Техподдержка")
            self.assertEqual(support_button.url, "https://t.me/Video_lifeee")
            self.assertEqual(await self.state.get_state(), CheckStates.waiting_phone.state)

            message.text = "💳 Статус подписки"
            await bot_module.handle_bottom_menu(
                message, repository, active_checks, settings
            )
            status = message.answer.await_args.args[0]
            self.assertIn("Баланс: 1 250 $", status)
            self.assertIn("Осталось запросов: 299", status)
            self.assertEqual(await self.state.get_state(), CheckStates.waiting_phone.state)

            message.text = "📋 Мой лист ожидания (0)"
            repository.resolve_waiting_item(repository.open_waiting_items(222)[0].id)
            await bot_module.handle_bottom_menu(
                message, repository, active_checks, settings
            )
            self.assertEqual(
                message.answer.await_args.args[0],
                "В листе ожидания пока нет контактов",
            )
            self.assertEqual(
                message.answer.await_args.kwargs["reply_markup"].keyboard[1][0].text,
                "📋 Мой лист ожидания (0)",
            )
            self.assertEqual(
                message.answer.await_args.kwargs["reply_markup"].keyboard[0][0].text,
                "Новый гость",
            )

            message.text = "Новый гость"
            await bot_module.handle_bottom_menu(
                message, repository, active_checks, settings, state=self.state
            )
            self.assertEqual(
                message.answer.await_args.args[0],
                "Введите номер телефона или юзернейм гостя.",
            )
            self.assertEqual(await self.state.get_state(), CheckStates.waiting_phone.state)
            self.assertEqual(
                message.answer.await_args.kwargs["reply_markup"].keyboard[0][0].style,
                "success",
            )
            self.assertEqual(await self.state.get_state(), CheckStates.waiting_phone.state)

            message.text = "+79991234567"
            message.answer = AsyncMock(return_value=MagicMock(edit_text=AsyncMock(), chat=SimpleNamespace(id=100), message_id=9))
            intimcity = MagicMock()
            intimcity.check_fast = AsyncMock(
                return_value=(
                    CheckReport(
                        check_type="phone",
                        query="+79991234567",
                        stats=CheckStats(total=0, not_visited=0, passed=0, unmarked=0),
                        reviews=[],
                    ),
                    set(),
                )
            )
            await bot_module.handle_phone_input(
                message,
                self.state,
                intimcity,
                active_checks,
                settings,
                repository,
                MagicMock(sync_pending=AsyncMock()),
                MagicMock(),
            )
            intimcity.check_fast.assert_awaited()
            card = message.answer.return_value.edit_text.await_args.args[0]
            self.assertIn("Тариф: действующий доступ", card)
            self.assertIn("Осталось запросов: 298 из 300", card)
            self.assertEqual(repository.get_user(222).quota_remaining, 298)

            secondary = MagicMock()
            secondary.phone_by_username = AsyncMock(return_value=None)
            secondary.check = AsyncMock(return_value="🔎 Ничего не найдено")
            message.text = "@purichhh"
            await self.state.set_state(CheckStates.waiting_phone.state)
            await bot_module.handle_phone_input(
                message,
                self.state,
                intimcity,
                active_checks,
                settings,
                repository,
                MagicMock(sync_pending=AsyncMock()),
                MagicMock(send_chat_action=AsyncMock()),
                secondary,
            )
            secondary.phone_by_username.assert_awaited_with("purichhh")
            self.assertIn("Номер по этому юзернейму не найден", message.answer.await_args.args[0])
            self.assertEqual(await self.state.get_state(), CheckStates.waiting_phone.state)
            self.assertEqual(repository.get_user(222).quota_remaining, 298)

            secondary.phone_by_username = AsyncMock(return_value="79990001133")
            message.text = "https://t.me/purichhh"
            await bot_module.handle_phone_input(
                message,
                self.state,
                intimcity,
                active_checks,
                settings,
                repository,
                MagicMock(sync_pending=AsyncMock()),
                MagicMock(send_chat_action=AsyncMock()),
                secondary,
            )
            self.assertEqual(intimcity.check_fast.await_args.args[1], "+79990001133")
            secondary.check.assert_awaited_with("+79990001133")
            self.assertEqual(repository.get_user(222).quota_remaining, 297)
            repository.close()

    def test_two_ids_show_their_own_tariffs(self) -> None:
        from urllib.parse import unquote

        with tempfile.TemporaryDirectory() as tmpdir:
            repository = AccessRepository(Path(tmpdir) / "access.sqlite3")
            repository.touch_user(8101, "pro_user")
            repository.touch_user(8102, "lite_user")
            repository.set_contact(8101, "+79990008101")
            repository.set_contact(8102, "+79990008102")
            repository.set_role(8101, "model")
            repository.set_role(8102, "agency")
            repository.add_key(
                "PRO-8101",
                created_by=1,
                assigned_to=8101,
                amount=0,
                duration_days=0,
                quota=600,
                plan="PRO",
            )
            repository.add_key(
                "LITE-8102",
                created_by=1,
                assigned_to=8102,
                amount=0,
                duration_days=0,
                quota=150,
                plan="LITE",
            )
            self.assertTrue(repository.activate_key(8101, "PRO-8101").ok)
            self.assertTrue(repository.activate_key(8102, "LITE-8102").ok)
            repository.consume_request(8101)
            pro_text = bot_module.format_tariff_block(repository.billing_account(8101))
            lite_text = bot_module.format_tariff_block(repository.billing_account(8102))
            self.assertEqual(
                pro_text,
                "Тариф: PRESIDENT SCORE PRO\nОсталось запросов: 599 из 600",
            )
            self.assertEqual(
                lite_text,
                "Тариф: PRESIDENT SCORE LITE\nОсталось запросов: 150 из 150",
            )
            model_keyboard = bot_module.tariff_keyboard(
                "model", 8101, "https://t.me/Video_lifeee"
            )
            promo_url = model_keyboard.inline_keyboard[0][0].url
            pro_url = model_keyboard.inline_keyboard[2][0].url
            self.assertIn(
                "Хочу активировать бесплатный доступ к PRESIDENT SCORE PROMO.",
                unquote(promo_url),
            )
            self.assertIn("ID заявки: 8101", unquote(promo_url))
            self.assertIn(
                "Хочу приобрести доступ к PRESIDENT SCORE PRO.",
                unquote(pro_url),
            )
            self.assertEqual(len(model_keyboard.inline_keyboard), 4)
            agency_keyboard = bot_module.tariff_keyboard(
                "agency", 8102, "https://t.me/Video_lifeee"
            )
            self.assertEqual(agency_keyboard.inline_keyboard[3][0].text, "Бизнес")
            repository.close()


if __name__ == "__main__":
    unittest.main()
