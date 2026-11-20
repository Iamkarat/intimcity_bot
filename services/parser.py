from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

TELEGRAM_MAX_MESSAGE_LEN = 4096

_DECLARED_TOTAL_RE = re.compile(
    r"Ранее\s+проверялся\s*:\s*(\d+)\s*раз(?:а)?",
    re.IGNORECASE,
)

# Captures ONLY the date and the FIRST parenthetical summary right after it,
# ignoring trailing annotations like "одна из них Ваша (не отмечен)" to prevent double counting.
_DATE_ROW_RE = re.compile(
    r"^\s*(\d{2}\.\d{2}\.\d{4})\s*\(([^()]+)\)",
)

_DAY_TOTAL_RE = re.compile(
    r"^\s*(\d+)\s+провер(?:ка|ки|ок)\s*,\s*(.+?)\s*$",
    re.IGNORECASE,
)

_SUB_PART_RE = re.compile(
    r"^\s*в\s+(\d+)\s+(.+?)\s*$",
    re.IGNORECASE,
)

_HEADER_DATE_RE = re.compile(
    r"^(.*?)\s+от\s+(.+?)\s*$",
    re.IGNORECASE,
)


class StatsDiscrepancyError(ValueError):
    """Raised when IntimCity statistics cannot be parsed cleanly or totals do not match."""


@dataclass(frozen=True)
class ModelReview:
    date: str
    category: str
    text: str


@dataclass(frozen=True)
class CheckStats:
    total: int
    not_visited: int
    passed: int
    unmarked: int
    gemor: int = 0
    virt: int = 0

    @property
    def computed_sum(self) -> int:
        return self.not_visited + self.passed + self.unmarked + self.gemor + self.virt


@dataclass(frozen=True)
class CheckReport:
    check_type: str
    query: str
    stats: CheckStats
    reviews: list[ModelReview] = field(default_factory=list)
    record_id: str | None = None
    record_ambiguous: bool = False
    searchn_url: str | None = None


def _classify_status(raw_status: str) -> str:
    """Map an IntimCity status phrase to an internal bucket without guessing."""
    s = re.sub(r"\s+", " ", raw_status.strip().lower()).rstrip(".")
    # Remove parenthetical qualifiers like "(спорный)" if ever attached inside status text
    s_clean = re.sub(r"\s*\([^)]*\)", "", s).strip()

    if s_clean in {"не был", "не были", "не была"}:
        return "not_visited"
    if s_clean in {
        "проходящий",
        "проходящая",
        "проходящие",
        "проходящих",
        "проходящий спорный",
        "спорный",
    }:
        return "passed"
    if s_clean in {"не отмечен", "не отмечена", "не отмечены", "не отмечено"}:
        return "unmarked"
    if s_clean in {
        "гемор",
        "геморы",
        "легкий гемор",
        "лёгкий гемор",
        "реальный гемор",
    }:
        return "gemor"
    if s_clean in {"вирт", "виртуальный"}:
        return "virt"

    raise StatsDiscrepancyError(
        f"Обнаружен неизвестный статус проверки на сайте IntimCity: «{raw_status.strip()}»."
    )


def _plural_raz(count: int) -> str:
    mod100 = count % 100
    mod10 = count % 10
    if 12 <= mod100 <= 14:
        return "раз"
    if mod10 in (2, 3, 4):
        return "раза"
    return "раз"


def _parse_probivka_row(row_text: str) -> tuple[int, dict[str, int]]:
    """Parse a single date line from #tblusersprobivka."""
    normalized = " ".join(row_text.replace("\xa0", " ").split())
    m_date = _DATE_ROW_RE.match(normalized)
    if not m_date:
        raise StatsDiscrepancyError(
            "Не удалось разобрать строку истории проверок на сайте IntimCity."
        )

    date_str = m_date.group(1)
    summary = m_date.group(2).strip()

    m_day = _DAY_TOTAL_RE.match(summary)
    if not m_day:
        raise StatsDiscrepancyError(
            f"Не удалось разобрать количество проверок за дату {date_str}."
        )

    day_total = int(m_day.group(1))
    remainder = m_day.group(2).strip()
    if day_total <= 0:
        raise StatsDiscrepancyError(
            f"Некорректное число проверок ({day_total}) за дату {date_str}."
        )

    buckets: dict[str, int] = {
        "not_visited": 0,
        "passed": 0,
        "unmarked": 0,
        "gemor": 0,
        "virt": 0,
    }

    if remainder.lower().startswith("из них"):
        body = remainder[6:].strip()
        if not body:
            raise StatsDiscrepancyError(
                f"Пустая разбивка статусов за дату {date_str}."
            )
        parts = [p.strip() for p in body.split(",") if p.strip()]
        if not parts:
            raise StatsDiscrepancyError(
                f"Не удалось разобрать статусы за дату {date_str}."
            )
        parsed_day_sum = 0
        for part in parts:
            m_part = _SUB_PART_RE.match(part)
            if not m_part:
                raise StatsDiscrepancyError(
                    f"Не удалось разобрать фрагмент статистики «{part}» за дату {date_str}."
                )
            cnt = int(m_part.group(1))
            bucket = _classify_status(m_part.group(2))
            buckets[bucket] += cnt
            parsed_day_sum += cnt

        if parsed_day_sum != day_total:
            raise StatsDiscrepancyError(
                f"Расхождение статистики за дату {date_str}: указано {day_total}, "
                f"но сумма статусов составила {parsed_day_sum}."
            )
    else:
        bucket = _classify_status(remainder)
        buckets[bucket] += day_total

    return day_total, buckets


def _clean_review_header(raw_header: str) -> tuple[str, str]:
    header = " ".join(raw_header.replace("\xa0", " ").split())
    date_str = ""
    prefix = header
    m = _HEADER_DATE_RE.match(header)
    if m:
        prefix = m.group(1).strip()
        date_str = m.group(2).strip()

    # Normalize standard IntimCity prefixes and fix common site typo "Подозрительнй"
    prefix = re.sub(r"^Найдена\s+запись\s+о\s+легком\s+геморе\s*:\s*", "Лёгкий гемор: ", prefix, flags=re.IGNORECASE)
    prefix = re.sub(r"^Найдена\s+запись\s+о\s+реальном\s+геморе\s*:\s*", "Реальный гемор: ", prefix, flags=re.IGNORECASE)
    prefix = re.sub(r"^Найдена\s+запись\s*:\s*", "", prefix, flags=re.IGNORECASE)
    prefix = prefix.replace("Подозрительнй", "Подозрительный")
    return date_str, prefix.strip()


def _normalize_review_text(raw_text: str) -> str:
    lines = [line.strip() for line in raw_text.replace("\xa0", " ").splitlines()]
    cleaned: list[str] = []
    for line in lines:
        if line:
            cleaned.append(line)
        elif cleaned and cleaned[-1] != "":
            cleaned.append("")
    return "\n".join(cleaned).strip()


def parse_check_result(raw_payload: dict[str, Any]) -> tuple[CheckStats, list[ModelReview]]:
    """Parse structured DOM payload extracted from /blacklist/searchn."""
    declared_text = str(raw_payload.get("declared_total_text") or "").replace("\xa0", " ")
    not_found_in_checked = bool(raw_payload.get("not_found_in_checked"))
    probivka_rows = [
        str(r).strip()
        for r in (raw_payload.get("probivka_rows") or [])
        if str(r).strip()
    ]

    m_total = _DECLARED_TOTAL_RE.search(declared_text)
    if m_total:
        declared_total = int(m_total.group(1))
    elif not_found_in_checked and not probivka_rows:
        declared_total = 0
    else:
        raise StatsDiscrepancyError(
            "На странице IntimCity не найдена строка «Ранее проверялся». "
            "Невозможно достоверно сформировать статистику."
        )

    totals = {
        "not_visited": 0,
        "passed": 0,
        "unmarked": 0,
        "gemor": 0,
        "virt": 0,
    }
    sum_day_totals = 0

    for row in probivka_rows:
        day_total, buckets = _parse_probivka_row(row)
        sum_day_totals += day_total
        for key, value in buckets.items():
            totals[key] += value

    stats = CheckStats(
        total=declared_total,
        not_visited=totals["not_visited"],
        passed=totals["passed"],
        unmarked=totals["unmarked"],
        gemor=totals["gemor"],
        virt=totals["virt"],
    )

    if sum_day_totals != declared_total or stats.computed_sum != declared_total:
        raise StatsDiscrepancyError(
            f"Обнаружено расхождение статистики IntimCity: "
            f"указано всего {declared_total}, а по записям суммируется {stats.computed_sum}."
        )

    reviews: list[ModelReview] = []
    for entry in raw_payload.get("gemor_entries") or []:
        header = str(entry.get("header") or "").strip()
        body = _normalize_review_text(str(entry.get("body_text") or ""))
        extra_comments = [
            _normalize_review_text(str(c))
            for c in (entry.get("extra_comments") or [])
            if _normalize_review_text(str(c))
        ]
        if not header and not body:
            continue
        date_str, category = _clean_review_header(header)
        full_body = body
        if extra_comments:
            extras_block = "\n".join(extra_comments)
            full_body = f"{full_body}\n{extras_block}".strip() if full_body else extras_block
        if not full_body:
            full_body = "(текст отзыва отсутствует)"
        reviews.append(ModelReview(date=date_str, category=category, text=full_body))

    for note in raw_payload.get("public_notes") or []:
        note_date = str(note.get("date") or "").strip()
        note_text = _normalize_review_text(str(note.get("text") or ""))
        if note_text:
            reviews.append(ModelReview(date=note_date, category="Пометка модели", text=note_text))

    return stats, reviews


def format_check_report(
    report: CheckReport,
    applied_status_note: str | None = None,
) -> str:
    """Format parsed CheckReport into the exact requested Telegram response format."""
    stats = report.stats
    lines: list[str] = [
        "🔎 Результат проверки",
        "",
        f"Ранее проверялся: {stats.total} {_plural_raz(stats.total)}",
        "",
        f"❌ Не были: {stats.not_visited}",
        "",
        f"❌✅ Проходящие: {stats.passed}",
        "",
        f"✅ Не отмечены: {stats.unmarked}",
    ]

    if stats.gemor > 0:
        lines.extend(["", f"🔴 Геморы: {stats.gemor}"])
    if stats.virt > 0:
        lines.extend(["", f"💻 Вирт: {stats.virt}"])

    lines.extend(["", "❗ Отзывы моделей", ""])

    if not report.reviews:
        lines.append("Отзывов нет.")
    else:
        review_blocks: list[str] = []
        for rev in report.reviews:
            header_parts: list[str] = []
            if rev.date:
                header_parts.append(rev.date)
            if rev.category:
                header_parts.append(f"({rev.category})" if rev.date else rev.category)
            title = " ".join(header_parts)
            if title:
                review_blocks.append(f"{title}\n{rev.text}")
            else:
                review_blocks.append(rev.text)
        lines.append("\n\n".join(review_blocks))

    if applied_status_note:
        lines.extend(["", applied_status_note])

    return "\n".join(lines).strip()


def split_telegram_messages(
    text: str,
    max_len: int = TELEGRAM_MAX_MESSAGE_LEN,
) -> list[str]:
    """Split text into chunks <= max_len without truncating any content."""
    if len(text) <= max_len:
        return [text]

    chunks: list[str] = []
    remaining = text
    while len(remaining) > max_len:
        split_at = remaining.rfind("\n\n", 0, max_len)
        if split_at <= 0:
            split_at = remaining.rfind("\n", 0, max_len)
        if split_at <= 0:
            split_at = remaining.rfind(" ", 0, max_len)
        if split_at <= 0:
            split_at = max_len

        chunk = remaining[:split_at].rstrip()
        if chunk:
            chunks.append(chunk)
        remaining = remaining[split_at:].lstrip()

    if remaining:
        chunks.append(remaining)

    return chunks
