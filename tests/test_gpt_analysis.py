from __future__ import annotations

import unittest
from dataclasses import replace
from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

from services.custom_emoji import emoji_html, load_custom_emoji_ids
from services.gpt_analysis import GPTAnalyzer, _enrich_evidence, build_rating
from services.void_lookup import _format_data
from services.parser import (
    CheckReport,
    CheckStats,
    DateCheckEntry,
    ModelReview,
)


def _evidence(**overrides):
    result = {
        "serious_gemor": False,
        "gemor_reason": "Геморы не найдены",
        "documents_found": ["Госуслуги", "Паспорт", "ИНН"],
        "qualifying_banks": ["Альфа Банк", "Сбербанк"],
        "excluded_banks": [],
        "phonebook_entries": 12,
        "name_match": "match",
        "name_reason": "Имя и фамилия совпадают",
        "report_requests": 5,
        "full_name": "Обухов Владимир Александрович",
        "age": 59,
        "country": "Россия",
        "bank_identity": "Владимир Александрович О.",
        "phonebook_names": ["Владимир", "Владимир Обухов"],
        "summary": "Рекомендация президента: брать.",
    }
    result.update(overrides)
    return result


class TestGPTRating(unittest.IsolatedAsyncioTestCase):
    def test_conflicting_names_do_not_identify_guest_or_attach_age(self) -> None:
        void_text = _format_data({
            "type": "dossier",
            "summary": {"country": "Россия", "names": ["Случайная Подпись"]},
            "groups": [
                {"source": "Документы", "records": [{
                    "full_name": "Петрова Анна Ивановна", "birth_date": "01.01.1989",
                    "passport": "1234 567890",
                }]},
                {"source": "Альфа Банк", "records": [{"full_name": "Иван Сергеевич П."}]},
            ],
        }, "+79991234567")
        evidence = _enrich_evidence(_evidence(full_name="Петрова Анна Ивановна", age=37), void_text)
        result = build_rating(self._report(), evidence)

        self.assertEqual(evidence["full_name"], "")
        self.assertIsNone(evidence["age"])
        self.assertEqual(evidence["bank_identity"], "Иван Сергеевич П.")
        self.assertIn("Есть разные ФИО; личность не установлена", result)
        self.assertIn("<b>Возраст:</b> Нет данных", result)
        self.assertNotIn("паспорт на Петрова", result)

    def test_phonebook_names_are_not_identity_and_model_facts_are_checked(self) -> None:
        void_text = _format_data({
            "type": "dossier", "summary": {}, "found": 120,
            "groups": [{"source": "Телефонная книга", "records": [{
                "names": ["Иван Иванов", "Мария Петрова"],
            }]}],
        }, "+79991234567")
        evidence = _enrich_evidence(_evidence(
            full_name="Мария Петрова", age=38, report_requests=120,
            bank_identity="Выдуманный Владелец",
        ), void_text)
        self.assertEqual(evidence["full_name"], "")
        self.assertIsNone(evidence["age"])
        self.assertEqual(evidence["bank_identity"], "")
        self.assertEqual(evidence["documents_found"], [])
        self.assertEqual(evidence["qualifying_banks"], [])
        self.assertEqual(evidence["phonebook_entries"], 2)
        self.assertIsNone(evidence["report_requests"])

    def test_partial_history_never_gets_clean_recommendation_or_rating(self) -> None:
        report = replace(self._report(), history_available=False)
        result = build_rating(report, _evidence(summary="Все чисто. Брать."))
        self.assertIn("история проверок и отзывы недоступны", result)
        self.assertIn("Рейтинг не рассчитан", result)
        self.assertNotIn("Все чисто", result)
        self.assertNotIn("Рейтинг 100%", result)
        self.assertNotIn("Уолтер Уайт", result)

    def test_complaints_override_unsubstantiated_positive_model_summary(self) -> None:
        report = replace(self._report(), stats=CheckStats(
            total=120, not_visited=93, passed=21, gemor=6, unmarked=0,
        ), reviews=[ModelReview(date="", category="Гемор", text="Не приехал.")] * 6)
        result = build_rating(report, _evidence(summary="Чистый гость, брать."))
        self.assertIn("найдено отзывов с жалобами: 6", result)
        self.assertNotIn("Чистый гость", result)
        self.assertNotIn("Уолтер Уайт", result)

    def test_gemor_counters_without_review_text_are_not_clean(self) -> None:
        report = replace(self._report(), stats=CheckStats(
            total=120, not_visited=93, passed=21, gemor=6, unmarked=0,
        ))
        result = build_rating(report, _evidence())
        self.assertIn("отметок «гемор»: 6", result)
        self.assertIn("тексты отзывов не получены", result)

    def test_conflicting_birth_dates_do_not_produce_a_chosen_age(self) -> None:
        evidence = _enrich_evidence(_evidence(), (
            "<b>ФИО:</b> Иванов Иван Иванович\n"
            "<b>Возраст:</b> 38\n"
            "<b>Дата рождения:</b> 01.01.1988\n"
            "<b>Дата рождения:</b> 02.02.1990"
        ))
        self.assertIsNone(evidence["age"])

    async def test_model_cannot_invent_identity_documents_or_request_count(self) -> None:
        void_text = _format_data({
            "type": "dossier", "summary": {"country": "Россия"},
            "groups": [{"source": "Запись", "records": [{
                "full_name": "Иванов Пётр Сергеевич", "age": 38,
            }]}], "found": 120, "sources": 1,
        }, "+79991234567")
        analyzer = GPTAnalyzer("secret", requester=AsyncMock(return_value=_evidence(
            summary="В паспорте и соцпрофиле подтверждён Обухов Владимир.",
        )))
        result = await analyzer.analyze(self._report(), "Статистика", void_text)
        self.assertIn("<b>ФИО:</b> Иванов Пётр Сергеевич", result)
        self.assertIn("<b>Возраст:</b> 38", result)
        self.assertIn("<b>Паспорт:</b> ❌", result)
        self.assertIn("Количество запросов в полученных данных:</b> нет данных", result)
        self.assertNotIn("Обухов", result)
        self.assertNotIn("соцпрофиле", result)

    def test_compatible_bank_initials_do_not_create_false_name_conflict(self) -> None:
        void_text = _format_data({
            "type": "dossier", "summary": {"full_name": "Иванов Пётр Сергеевич"},
            "groups": [{"source": "Альфа Банк", "records": [{
                "full_name": "Пётр Сергеевич И.",
            }]}],
        }, "+79991234567")
        evidence = _enrich_evidence(_evidence(), void_text)
        self.assertFalse(evidence["identity_conflict"])
        self.assertEqual(evidence["full_name"], "Иванов Пётр Сергеевич")

    def test_unconfirmed_telegram_record_does_not_identify_a_profile(self) -> None:
        void_text = _format_data({
            "type": "dossier", "summary": {},
            "groups": [{"source": "Произвольная база", "records": [{"telegram_id": "123456789"}]}],
        }, "+79991234567")
        result = build_rating(self._report(), _enrich_evidence(_evidence(), void_text))
        self.assertNotIn("tg://user?id=123456789", result)

    def _report(self, serious_review: bool = False) -> CheckReport:
        recent = (date.today() - timedelta(days=30)).strftime("%d.%m.%Y")
        older = (date.today() - timedelta(days=500)).strftime("%d.%m.%Y")
        return CheckReport(
            check_type="phone",
            query="+79991234567",
            stats=CheckStats(
                total=10,
                not_visited=8,
                passed=2,
                unmarked=0,
                history=(
                    DateCheckEntry(date=recent, passed=1),
                    DateCheckEntry(date=older, passed=1),
                ),
            ),
            reviews=(
                [ModelReview(date=recent, category="Гемор", text="Воровство")]
                if serious_review
                else []
            ),
        )

    async def test_analyzer_formats_compact_card_and_rating(self) -> None:
        requester = AsyncMock(return_value=_evidence())
        analyzer = GPTAnalyzer("secret", requester=requester)

        void_text = _format_data({
            "type": "dossier",
            "summary": {
                "full_name": "Обухов Владимир Александрович",
                "age": 59,
                "country": "Россия",
                "inn": "123456789012",
                "passport": "4500 123456",
                "gosuslugi": "123456789",
                "requests": 5,
                "names": [f"Подпись {index}" for index in range(12)],
            },
            "groups": [{
                "source": "Альфа Банк, Сбербанк",
                "records": [{"full_name": "Обухов Владимир Александрович"}],
            }],
        }, self._report().query)
        result = await analyzer.analyze(self._report(), "История", void_text)

        self.assertIsNotNone(result)
        self.assertIn("📄 <b>Основные данные</b>", result)
        self.assertIn("<b>ФИО:</b> Обухов Владимир Александрович", result)
        self.assertIn("🏦 <b>Банк:</b>", result)
        self.assertIn("Обухов Владимир Александрович (Альфа Банк, Сбербанк)", result)
        self.assertIn("🌐 <b>Контакты:</b>", result)
        self.assertIn("🆔 <b>ИНН:</b> ✅", result)
        self.assertIn("<b>Страна:</b> Россия", result)
        self.assertNotIn("<b>Русский</b>", result)
        self.assertIn("<b>Количество запросов в полученных данных:</b> 5 раз", result)
        self.assertIn("✍️ <b>Вывод</b>", result)
        self.assertNotIn("Комментарий от создателя", result)
        self.assertNotIn("Уолтер Уайт", result)
        self.assertIn("в полученных данных 10 проверок, проходок: 2", result)
        rewritten = build_rating(
            self._report(),
            _evidence(
                summary=(
                    "Президент рекомендует брать данного гостя: не рекомендуется — "
                    "зафиксировано 6 случаев «гемор»."
                )
            ),
        )
        self.assertNotIn("зафиксировано 6", rewritten)
        self.assertNotIn("Президент рекомендует брать", rewritten)
        caveat = build_rating(
            self._report(),
            _evidence(
                documents_found=[],
                summary="Рекомендация президента: с оговоркой.",
            ),
        )
        self.assertIn("в полученных данных 10 проверок", caveat)
        self.assertNotIn("с оговоркой", caveat.casefold())
        self.assertIn("<b>Рекомендации</b>", result)
        self.assertIn(
            '<a href="https://t.me/+sKrL8ukXGHViMjQy">Соблюдаем регламент работы</a>',
            result,
        )
        self.assertIn("<b>Рейтинг 100%</b> 🟡", result)
        self.assertIn("Кто это ?", result)
        requester.assert_awaited_once_with("История", void_text)

    def test_serious_gemor_reduces_rating_to_zero(self) -> None:
        report = self._report(serious_review=True)
        result = build_rating(
            report,
            _evidence(serious_gemor=True, gemor_reason="Воровство"),
        )

        self.assertIn("<b>Рейтинг 20%</b> 🔴", result)

    def test_missing_evidence_receives_negative_points(self) -> None:
        result = build_rating(
            self._report(),
            _evidence(
                documents_found=[],
                qualifying_banks=[],
                phonebook_entries=2,
                name_match="unknown",
                report_requests=20,
                country="Казахстан",
            ),
        )

        self.assertIn("🆔 <b>ИНН:</b> ❌", result)
        self.assertIn("🛂 <b>Паспорт:</b> ❌", result)
        self.assertIn("🏛 <b>Гос услуги:</b> ❌", result)
        self.assertIn("<b>Страна:</b> Казахстан", result)
        self.assertNotIn("<b>Не русский</b>", result)
        self.assertIn("<b>Количество запросов в полученных данных:</b> 20 раз", result)

    def test_who_is_this_links_telegram_when_available(self) -> None:
        result = build_rating(
            self._report(),
            _evidence(telegram_url="https://t.me/example_guest"),
        )

        self.assertIn(
            '<a href="https://t.me/example_guest">Кто это ?</a>',
            result,
        )

    def test_bad_review_hides_walter_white(self) -> None:
        result = build_rating(
            self._report(serious_review=True),
            _evidence(serious_gemor=True, gemor_reason="Воровство"),
        )

        self.assertIn("✍️ <b>Вывод</b>", result)
        self.assertNotIn("Уолтер Уайт", result)
        self.assertNotIn("Комментарий от создателя", result)

    def test_telegram_from_void_text_is_linked_on_who_is_this(self) -> None:
        void_text = "✈️ <b>Telegram:</b> @guest_from_void"
        evidence = _evidence()
        evidence.pop("telegram_url", None)
        from services.gpt_analysis import _enrich_evidence

        enriched = _enrich_evidence(evidence, void_text)
        result = build_rating(self._report(), enriched)

        self.assertIn(
            '<a href="https://t.me/guest_from_void">Кто это ?</a>',
            result,
        )


    def test_reference_example_scores_85(self) -> None:
        today = date.today()
        recent_dates = tuple(
            DateCheckEntry(
                date=(today - timedelta(days=offset)).strftime("%d.%m.%Y"),
                passed=1,
            )
            for offset in range(11)
        )
        report = CheckReport(
            check_type="phone",
            query="+79152120193",
            stats=CheckStats(
                total=17,
                not_visited=6,
                passed=11,
                unmarked=0,
                history=recent_dates,
            ),
            reviews=[],
        )

        result = build_rating(
            report,
            _evidence(
                phonebook_entries=5,
                phonebook_names=["Владимир"] * 5,
            ),
        )

        self.assertIn("<b>Рейтинг 85%</b> 🟡", result)

    def test_contacts_over_five_are_collapsed_for_display(self) -> None:
        names = [f"Имя {index}" for index in range(1, 8)]
        result = build_rating(
            self._report(),
            _evidence(phonebook_names=names),
        )

        self.assertIn("Имя 1, Имя 2, Имя 3, Имя 4, Имя 5", result)
        self.assertIn("Ещё 2 контакта", result)
        self.assertNotIn("Имя 6", result)

    async def test_missing_key_skips_analysis(self) -> None:
        requester = AsyncMock()
        analyzer = GPTAnalyzer("", requester=requester)

        result = await analyzer.analyze(self._report(), "IntimCity", "VOID")

        self.assertIsNone(result)
        requester.assert_not_awaited()

    async def test_phonebook_names_are_contacts_not_confirmed_identity(self) -> None:
        evidence = _evidence(
            full_name="",
            age=None,
            country="",
            phonebook_names=[],
        )
        requester = AsyncMock(return_value=evidence)
        analyzer = GPTAnalyzer("secret", requester=requester)
        void_report = (
            "👤 <b>ФИО:</b> Нет данных\n"
            "📅 <b>Дата рождения:</b> Нет данных\n\n"
            "🗂 <b>Источник 1: Телефонная книга</b>\n"
            "• <b>Имена:</b> Обухов Владимир Александрович, Владимир Обухов\n"
            "• <b>Дата рождения:</b> 1967-03-14\n"
            "• <b>Страна:</b> Россия"
        )

        result = await analyzer.analyze(self._report(), "IntimCity", void_report)

        expected_age = date.today().year - 1967 - (
            (date.today().month, date.today().day) < (3, 14)
        )
        self.assertIn("<b>ФИО:</b> Нет данных", result)
        self.assertIn(f"<b>Возраст:</b> {expected_age}", result)
        self.assertIn("<b>Страна:</b> Россия", result)
        self.assertIn("Обухов Владимир Александрович, Владимир Обухов", result)

    async def test_custom_emoji_ids_are_loaded_and_used(self) -> None:
        sticker = SimpleNamespace(
            emoji="📄",
            custom_emoji_id="5368324170671202286",
        )
        bot = SimpleNamespace(
            get_sticker_set=AsyncMock(
                return_value=SimpleNamespace(stickers=[sticker])
            )
        )

        custom_ids = await load_custom_emoji_ids(bot)
        analyzer = GPTAnalyzer("secret", requester=AsyncMock(return_value=_evidence()))
        analyzer.set_custom_emoji_ids(custom_ids)
        result = await analyzer.analyze(self._report(), "IntimCity", "VOID")

        self.assertIn(
            '<tg-emoji emoji-id="5368324170671202286">📄</tg-emoji>',
            result,
        )
        self.assertEqual(
            emoji_html("main", {}),
            "📄",
        )


if __name__ == "__main__":
    unittest.main()
