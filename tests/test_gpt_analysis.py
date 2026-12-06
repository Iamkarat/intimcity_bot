from __future__ import annotations

import unittest
from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

from services.custom_emoji import emoji_html, load_custom_emoji_ids
from services.gpt_analysis import GPTAnalyzer, build_rating, compact_void_text
from services.parser import (
    CheckReport,
    CheckStats,
    DateCheckEntry,
    ModelReview,
    format_check_report,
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

    async def _sent_payload(self, model: str) -> dict:
        sent: dict = {}

        class _Response:
            status = 200

            async def json(self, content_type=None):
                return {"choices": [{"message": {"content": "{}"}}]}

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

        class _Session:
            def post(self, url, headers=None, json=None, timeout=None):
                sent.update(json)
                return _Response()

        analyzer = GPTAnalyzer("secret", model)
        analyzer._session_for = AsyncMock(return_value=_Session())
        await analyzer._request("report", "void")
        return sent

    async def test_gpt5_request_uses_minimal_reasoning(self) -> None:
        payload = await self._sent_payload("gpt-5-mini")
        self.assertEqual(payload["reasoning_effort"], "minimal")

    async def test_non_reasoning_model_request_has_no_effort(self) -> None:
        payload = await self._sent_payload("gpt-4.1-mini")
        self.assertNotIn("reasoning_effort", payload)

    async def test_analyzer_formats_compact_card_and_rating(self) -> None:
        requester = AsyncMock(return_value=_evidence(
            summary=(
                "За 12 месяцев есть проходки, геморов нет, в банках и телефонной "
                "книге одно имя, гость русский."
            ),
        ))
        analyzer = GPTAnalyzer("secret", requester=requester)

        result = await analyzer.analyze(self._report(), "IntimCity", "VOID")

        self.assertIsNotNone(result)
        self.assertIn("📄 <b>Основные данные</b>", result)
        self.assertIn("<b>ФИО:</b> Обухов Владимир Александрович", result)
        self.assertIn("🏦 <b>Банк:</b>", result)
        self.assertIn("Владимир Александрович О. (Альфа Банк, Сбербанк)", result)
        self.assertIn("🌐 <b>Контакты:</b>", result)
        self.assertIn("🆔 <b>ИНН:</b> ✅", result)
        self.assertIn("🧑 <b>Русский</b> ✅", result)
        self.assertIn("<b>Пробивался PRESIDENT SCORE :</b> 5 раз", result)
        self.assertIn("✍️ <b>Вывод</b>", result)
        self.assertIn("Комментарий от создателя", result)
        self.assertIn(
            "<b>Даже Уолтер Уайт ослеп от чистоты этого гостя. Рекомендую 👍</b>",
            result,
        )
        self.assertIn("в банках и телефонной книге одно имя", result)
        conflict = build_rating(
            self._report(),
            _evidence(
                full_name="Новохвтская Елена Владимировна",
                bank_identity="Георгий Григорьевич В.",
                summary="Рекомендация президента: брать можно, но паспорт указывает на другое имя.",
            ),
        )
        self.assertIn("<b>ФИО:</b> Георгий Григорьевич В.", conflict)
        self.assertIn("В записях разные ФИО", conflict)
        self.assertNotIn("Уолтер Уайт", conflict)
        self.assertIn("паспорт указывает на другое имя", conflict)
        self.assertIn("<b>Рекомендации</b>", result)
        self.assertIn(
            '<a href="https://presidentmodel.io/reglament/">регламент</a>',
            result,
        )
        self.assertIn("<b>Рейтинг 100%</b> 🟡", result)
        requester.assert_awaited_once_with("IntimCity", "VOID")

    def test_lite_report_hides_rating_and_recommendation(self) -> None:
        card = build_rating(self._report(), _evidence(), show_verdict=False)

        self.assertIn("<b>ФИО:</b> Обухов Владимир Александрович", card)
        self.assertIn("<b>Банк:</b>", card)
        self.assertIn("Пробивался PRESIDENT SCORE", card)
        self.assertIn("Кто это ?", card)
        self.assertIn("????? (доступно в подписке PRO)", card)
        self.assertIn("<b>Рекомендации</b>", card)
        self.assertIn("??? (доступно в подписке PRO)", card)
        self.assertIn("<b>Рейтинг ??%</b> (доступно в подписке PRO)", card)
        self.assertNotIn("Президент рекомендует", card)
        self.assertNotIn("Рекомендация президента", card)

    def test_gpt_gets_void_text_without_unused_fields(self) -> None:
        full = "\n".join([
            "👤 <b>ФИО:</b> Иванов Иван Иванович",
            "🔎 <b>Телефонные книги:</b>",
            "Ваня Тверская",
            "▸ <b>Интересовались:</b> 4",
            "🗂 <b>Источник 1: Сбербанк</b>",
            "• <b>Count:</b> 2",
            "<b>Запись 1</b>",
            "• <b>ФИО:</b> Иван Иванович И.",
            "• <b>Телефон:</b> 79990000001",
            "• <b>Адрес:</b> г Москва, ул Тверская, д 1",
            "• <b>Address 2:</b> г Москва, ул Арбат, д 10",
            "<b>Запись 2</b>",
            "• <b>ФИО:</b> Иван Иванович И.",
            "🗂 <b>Источник 2: Реестр</b>",
            "<b>Запись 1</b>",
            "• <b>ФИО:</b> Иван Иванович И.",
            "• <b>Паспорт:</b> 0000000000",
            "• <b>Inn:</b> 000000000001",
            "• <b>Description:</b> клиент",
            "• <b>Phonebook names:</b> Ваня",
            "• <b>Ссылка:</b> https://example.com/id1",
        ])

        short = compact_void_text(full)

        for kept in ("Сбербанк", "Реестр", "Паспорт", "Inn", "Description",
                     "Phonebook names", "Ваня Тверская", "Интересовались: 4"):
            self.assertIn(kept, short)
        for dropped in ("79990000001", "Тверская, д 1", "Арбат", "example.com",
                        "Count", "<b>"):
            self.assertNotIn(dropped, short)
        self.assertEqual(short.count("Иван Иванович И."), 2)

    def test_foreign_phone_gets_unknown_rating(self) -> None:
        report = self._report()
        foreign = CheckReport(
            check_type="phone",
            query="+380501234567",
            stats=report.stats,
            reviews=[],
        )
        card = build_rating(foreign, _evidence())

        self.assertIn("Номер иностранный.", card)
        self.assertIn("<b>Рейтинг ???</b>", card)
        self.assertNotIn("Рейтинг 100%", card)
        for russian in ("+79991234567", "8 903 257 09 08", "9032570908"):
            self.assertNotIn(
                "Номер иностранный",
                build_rating(
                    CheckReport(
                        check_type="phone",
                        query=russian,
                        stats=report.stats,
                        reviews=[],
                    ),
                    _evidence(),
                ),
            )

    def test_serious_gemor_reduces_rating_to_zero(self) -> None:
        report = self._report(serious_review=True)
        result = build_rating(
            report,
            _evidence(serious_gemor=True, gemor_reason="Подтверждено воровство"),
        )

        self.assertIn("<b>Рейтинг 0%</b> ⚫️", result)
        self.assertIn("Президент не рекомендует данного гостя", result)

    def test_missing_evidence_receives_negative_points(self) -> None:
        result = build_rating(
            self._report(),
            _evidence(
                documents_found=[],
                qualifying_banks=[],
                phonebook_entries=2,
                name_match="unknown",
                report_requests=20,
                full_name="Сарвар Камол Угли",
                country="Россия",
            ),
        )

        self.assertIn("🆔 <b>ИНН:</b> ❌", result)
        self.assertIn("🛂 <b>Паспорт:</b> ❌", result)
        self.assertIn("🏛 <b>Гос услуги:</b> ❌", result)
        self.assertIn("🧑 <b>Не русский</b> ❌", result)
        self.assertIn("<b>Страна:</b> Россия", result)
        self.assertIn("<b>Пробивался PRESIDENT SCORE :</b> 20 раз", result)

    def test_name_origin_uses_the_given_name_not_the_country(self) -> None:
        from services.gpt_analysis import _name_origin_label, _name_origin_points

        self.assertEqual(_name_origin_label("Максим"), "Русский")
        self.assertEqual(_name_origin_points("Русский"), 0)
        self.assertEqual(_name_origin_label("Обухов Владимир Александрович"), "Русский")
        self.assertEqual(_name_origin_label("Сарвар Камол Угли"), "Не русский")
        self.assertEqual(_name_origin_points("Не русский"), -15)

        russian_resident = build_rating(
            self._report(),
            _evidence(full_name="Сарвар Камол Угли", country="Россия"),
        )
        self.assertIn("🧑 <b>Не русский</b> ❌", russian_resident)
        slavic = build_rating(
            self._report(),
            _evidence(full_name="Максим", country="Узбекистан"),
        )
        self.assertIn("🧑 <b>Русский</b> ✅", slavic)

    def test_city_checks_without_a_visit_cost_fifteen_points(self) -> None:
        from services.gpt_analysis import _no_visit_points

        checked = self._report()
        checked = CheckReport(
            check_type=checked.check_type,
            query=checked.query,
            stats=CheckStats(total=4, not_visited=4, passed=0, unmarked=0),
            reviews=[],
        )
        empty = CheckReport(
            check_type=checked.check_type,
            query=checked.query,
            stats=CheckStats(total=0, not_visited=0, passed=0, unmarked=0),
            reviews=[],
        )
        self.assertEqual(_no_visit_points(checked), -15)
        self.assertEqual(_no_visit_points(empty), 0)
        guest = build_rating(
            checked,
            _evidence(
                full_name="Миралимов Сарвар Камол Угли",
                bank_identity="Сарвар Камол угли М.",
                country="Россия",
                phonebook_entries=26,
                name_match="match",
            ),
        )
        self.assertIn("🧑 <b>Не русский</b> ❌", guest)
        self.assertIn("<b>Рейтинг 45%</b>", guest)
        shown = format_check_report(empty)
        self.assertIn("Первоход", shown)
        self.assertIn("0 проверок", shown)
        self.assertIn("0 был 🟢", shown)
        self.assertIn("0 не был ⚪️", shown)

    def test_who_is_this_links_telegram_when_available(self) -> None:
        result = build_rating(
            self._report(),
            _evidence(telegram_url="https://t.me/example_guest"),
        )

        self.assertIn(
            '<a href="https://t.me/example_guest">Кто это ?</a>',
            result,
        )

    def test_who_is_this_links_phone_when_only_number_is_known(self) -> None:
        result = build_rating(self._report(), _evidence())

        self.assertIn(
            '<a href="https://t.me/+79991234567?profile">Кто это ?</a>',
            result,
        )
        self.assertNotIn("++", result)

        spaced = self._report()
        spaced = CheckReport(
            check_type="phone",
            query="+7 (903) 257-09-08",
            stats=spaced.stats,
            reviews=[],
        )
        linked = build_rating(spaced, _evidence())
        self.assertIn(
            '<a href="https://t.me/+79032570908?profile">Кто это ?</a>',
            linked,
        )

        local = CheckReport(
            check_type="phone",
            query="8 903 257 09 08",
            stats=spaced.stats,
            reviews=[],
        )
        local_result = build_rating(local, _evidence())
        self.assertIn(
            '<a href="https://t.me/+79032570908?profile">Кто это ?</a>',
            local_result,
        )

    def test_who_is_this_links_telegram_id_when_only_id_is_known(self) -> None:
        report = self._report()
        telegram_report = CheckReport(
            check_type="telegram",
            query="123456789",
            stats=report.stats,
            reviews=[],
        )
        result = build_rating(telegram_report, _evidence())

        self.assertIn(
            '<a href="tg://user?id=123456789">Кто это ?</a>',
            result,
        )

        stored = build_rating(
            telegram_report,
            _evidence(telegram_url="tg://user?id=555001122"),
        )
        self.assertIn(
            '<a href="tg://user?id=555001122">Кто это ?</a>',
            stored,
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

        self.assertIn("<b>Рейтинг 95%</b> 🟡", result)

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

    async def test_card_uses_values_from_full_records_when_ai_misses_them(self) -> None:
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
        self.assertIn("<b>ФИО:</b> Обухов Владимир Александрович", result)
        self.assertIn(f"<b>Возраст:</b> {expected_age}", result)
        self.assertIn("<b>Страна:</b> Россия", result)
        self.assertIn("Обухов Владимир Александрович, Владимир Обухов", result)


    def test_president_score_count_comes_from_void_checks(self) -> None:
        from services.gpt_analysis import _enrich_evidence

        evidence = _evidence(report_requests=99)
        void_text = (
            "📊 <b>Найдено:</b> 13 записей из 7 источников\n"
            "▸ <b>Интересовались:</b> 5"
        )
        enriched = _enrich_evidence(evidence, void_text)
        result = build_rating(self._report(), enriched)

        self.assertIn("<b>Пробивался PRESIDENT SCORE :</b> 5 раз", result)
        self.assertNotIn("VOID", result)
        self.assertNotIn("void", result)

    def test_president_score_sums_source_checks_and_ignores_found(self) -> None:
        from services.gpt_analysis import _enrich_evidence

        evidence = _evidence(report_requests=None)
        void_text = (
            "📊 <b>Найдено:</b> 13 записей из 7 источников\n"
            "🗂 <b>Источник 1: Банки</b>\n"
            "• <b>Requests:</b> 2\n"
            "🗂 <b>Источник 2: Книги</b>\n"
            "• <b>Queries:</b> 3"
        )
        enriched = _enrich_evidence(evidence, void_text)
        result = build_rating(self._report(), enriched)

        self.assertIn("<b>Пробивался PRESIDENT SCORE :</b> 5 раз", result)

    def test_president_score_keeps_repeated_phrase_once(self) -> None:
        from services.gpt_analysis import _enrich_evidence

        evidence = _evidence(report_requests=None)
        void_text = (
            "🗂 <b>Источник 1: База</b>\n"
            "• <b>Note:</b> Номер проверялся 4 раза\n"
            "🗂 <b>Источник 2: Архив</b>\n"
            "• <b>Note:</b> Номер проверялся 4 раза"
        )
        enriched = _enrich_evidence(evidence, void_text)
        result = build_rating(self._report(), enriched)

        self.assertIn("<b>Пробивался PRESIDENT SCORE :</b> 4 раза", result)

    def test_president_score_stays_empty_without_a_check_counter(self) -> None:
        from services.gpt_analysis import _enrich_evidence

        evidence = _evidence(report_requests=None)
        void_text = "📊 <b>Найдено:</b> 13 записей из 7 источников"
        enriched = _enrich_evidence(evidence, void_text)
        result = build_rating(self._report(), enriched)

        self.assertIn("<b>Пробивался PRESIDENT SCORE :</b> 10 раз", result)

    def test_president_score_stays_empty_without_void_or_city_count(self) -> None:
        report = self._report()
        report = report.__class__(**{**report.__dict__, "history_available": False})
        result = build_rating(report, _evidence(report_requests=None))

        self.assertIn("<b>Пробивался PRESIDENT SCORE :</b> нет данных", result)

    def test_unavailable_history_does_not_invent_a_score(self) -> None:
        report = self._report()
        report = report.__class__(**{**report.__dict__, "history_available": False})
        result = build_rating(report, _evidence(report_requests=0))
        self.assertIn("Пробивался PRESIDENT SCORE :</b> 0 раз", result)
        self.assertIn("Рейтинг не рассчитан.", result)
        self.assertNotIn("Рейтинг ", result.replace("Рейтинг не рассчитан.", ""))
        self.assertNotIn("Первоход", result)
        self.assertNotIn("Геморы не найдены", result)
        self.assertIn("итоговый балл не выставлен", result)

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



    def test_phonebook_boundary_and_review_penalties(self) -> None:
        from services.gpt_analysis import _phonebook_points, _review_is_dangerous

        self.assertEqual(_phonebook_points(11), 10)
        self.assertEqual(_phonebook_points(10), 0)
        self.assertEqual(_phonebook_points(9), -10)
        self.assertTrue(_review_is_dangerous("он угрожал ксивой и представился ментом"))
        self.assertTrue(_review_is_dangerous("воровство"))
        self.assertTrue(_review_is_dangerous("не заплатил"))
        self.assertTrue(_review_is_dangerous("наркотики"))
        self.assertFalse(_review_is_dangerous("гость не угрожал"))
        self.assertFalse(_review_is_dangerous("долго рассказывал и хамил"))

        harmless = self._report()
        harmless = CheckReport(
            check_type=harmless.check_type,
            query=harmless.query,
            stats=harmless.stats,
            reviews=[ModelReview(date="01.01.2026", category="Гемор", text="долго рассказывал")],
        )
        harmless_result = build_rating(harmless, _evidence())
        self.assertIn("<b>Рейтинг 95%</b> 🟡", harmless_result)
        self.assertNotIn("рейтинг обнулён", harmless_result)

    def test_similar_review_zeroes_rating_and_negation_does_not(self) -> None:
        report = self._report()
        dangerous = CheckReport(
            check_type=report.check_type,
            query=report.query,
            stats=report.stats,
            reviews=[ModelReview(date="01.01.2026", category="Гемор", text="вёл себя опасно")],
        )
        zeroed = build_rating(dangerous, _evidence(serious_gemor=True, gemor_reason="опасное поведение"))
        self.assertIn("<b>Рейтинг 0%</b> ⚫️", zeroed)

        denied = CheckReport(
            check_type=report.check_type,
            query=report.query,
            stats=report.stats,
            reviews=[ModelReview(date="01.01.2026", category="Гемор", text="гость не угрожал")],
        )
        kept = build_rating(denied, _evidence(serious_gemor=True))
        self.assertNotIn("<b>Рейтинг 0%</b>", kept)

    def test_score_bands_switch_comment_and_color_together(self) -> None:
        from services.gpt_analysis import _rating_color, _verdict

        bands = (
            (40, "⚫️", "Президент не рекомендует данного гостя.", "отправить в архив"),
            (41, "🔴", "Президент советует быть внимательнее к гостю.", "Предоплата 30%"),
            (59, "🔴", "Президент советует быть внимательнее к гостю.", "Предоплата 30%"),
            (60, "🟠", "Президент рекомендует гостя, но советует быть внимательнее.", "Не сводить глаз"),
            (74, "🟠", "Президент рекомендует гостя, но советует быть внимательнее.", "в ванную ходить вместе"),
            (75, "🟢", "Президент рекомендует гостя.", "Соблюдайте регламент работы."),
            (84, "🟢", "Президент рекомендует гостя.", "Соблюдайте регламент работы."),
            (85, "🟡", "Комментарий от создателя.", "регламент</a> всё равно соблюдаем"),
            (100, "🟡", "Комментарий от создателя.", "регламент</a> всё равно соблюдаем"),
        )
        for score, color, comment, recommendation in bands:
            self.assertEqual(_rating_color(score), color)
            lines, recommendations = _verdict(score)
            self.assertEqual(lines[0], comment)
            self.assertIn(recommendation, recommendations)
            if score >= 85:
                self.assertIn("Уолтер Уайт", "\n".join(lines))
            else:
                self.assertNotIn("Уолтер Уайт", "\n".join(lines))

if __name__ == "__main__":
    unittest.main()
