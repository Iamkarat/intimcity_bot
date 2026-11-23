from __future__ import annotations

import unittest
from datetime import date, timedelta
from unittest.mock import AsyncMock

from services.gpt_analysis import GPTAnalyzer, build_rating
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
        "summary": "Данные согласованы.",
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

    async def test_analyzer_formats_nine_criteria_and_rating(self) -> None:
        requester = AsyncMock(return_value=_evidence())
        analyzer = GPTAnalyzer("secret", requester=requester)

        result = await analyzer.analyze(self._report(), "IntimCity", "VOID")

        self.assertIsNotNone(result)
        self.assertIn("🧠 <b>ИИ-анализ по 9 критериям</b>", result)
        self.assertIn("1. <b>Проходки за 12 месяцев:</b> +30", result)
        self.assertIn("2. <b>Проходки за предыдущие 2 года:</b> +15", result)
        self.assertIn("9. <b>Количество запросов:</b> +5", result)
        self.assertIn("<b>Рейтинг: 100/100 🟡</b>", result)
        requester.assert_awaited_once_with("IntimCity", "VOID")

    def test_serious_gemor_reduces_rating_to_zero(self) -> None:
        report = self._report(serious_review=True)
        result = build_rating(
            report,
            _evidence(serious_gemor=True, gemor_reason="Подтверждено воровство"),
        )

        self.assertIn("<b>Геморы:</b> -100", result)
        self.assertIn("<b>Рейтинг: 25/100 🔴</b>", result)

    def test_missing_evidence_receives_negative_points(self) -> None:
        result = build_rating(
            self._report(),
            _evidence(
                documents_found=[],
                qualifying_banks=[],
                phonebook_entries=2,
                name_match="unknown",
                report_requests=20,
            ),
        )

        self.assertIn("<b>Документы:</b> -20", result)
        self.assertIn("<b>Банки:</b> -20", result)
        self.assertIn("<b>Телефонная книга:</b> -10", result)
        self.assertIn("<b>Совпадение имени:</b> -15", result)
        self.assertIn("<b>Количество запросов:</b> -5", result)

    async def test_missing_key_skips_analysis(self) -> None:
        requester = AsyncMock()
        analyzer = GPTAnalyzer("", requester=requester)

        result = await analyzer.analyze(self._report(), "IntimCity", "VOID")

        self.assertIsNone(result)
        requester.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
