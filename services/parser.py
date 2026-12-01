from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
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
    """Raised when проверки statistics cannot be parsed cleanly or totals do not match."""


@dataclass(frozen=True)
class ModelReview:
    date: str
    category: str
    text: str


@dataclass(frozen=True)
class DateCheckEntry:
    date: str
    not_visited: int = 0
    passed: int = 0
    unmarked: int = 0
    gemor: int = 0
    virt: int = 0


@dataclass(frozen=True)
class CheckStats:
    total: int
    not_visited: int
    passed: int
    unmarked: int
    gemor: int = 0
    virt: int = 0
    history: tuple[DateCheckEntry, ...] = ()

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
    history_available: bool = True


def _classify_status(raw_status: str) -> str:
    """Map an проверки status phrase to an internal bucket without guessing."""
    s = re.sub(r"\s+", " ", raw_status.strip().lower()).rstrip(".")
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
        f"Обнаружен неизвестный статус проверки: «{raw_status.strip()}»."
    )


def _plural_ru(count: int, form1: str, form2: str, form5: str) -> str:
    mod100 = count % 100
    mod10 = count % 10
    if 11 <= mod100 <= 14:
        return form5
    if mod10 == 1:
        return form1
    if 2 <= mod10 <= 4:
        return form2
    return form5


def _locked_gemor_line(count: int) -> str:
    word = _plural_ru(count, "гемор", "гемора", "геморов")
    verb = "Найден" if word == "гемор" else "Найдено"
    return f"{verb} {count} {word} ❌ (доступно в подписке PRO)"


def _parse_probivka_row(row_text: str) -> tuple[str, int, dict[str, int]]:
    """Parse a single date line from #tblusersprobivka."""
    normalized = " ".join(row_text.replace("\xa0", " ").split())
    m_date = _DATE_ROW_RE.match(normalized)
    if not m_date:
        raise StatsDiscrepancyError(
            "Не удалось разобрать строку истории проверок."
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

    return date_str, day_total, buckets


def _clean_review_header(raw_header: str) -> tuple[str, str]:
    header = " ".join(raw_header.replace("\xa0", " ").split())
    date_str = ""
    prefix = header
    m = _HEADER_DATE_RE.match(header)
    if m:
        prefix = m.group(1).strip()
        date_str = m.group(2).strip()

    prefix = re.sub(
        r"^Найдена\s+запись\s+о\s+легком\s+геморе\s*:\s*",
        "Лёгкий гемор: ",
        prefix,
        flags=re.IGNORECASE,
    )
    prefix = re.sub(
        r"^Найдена\s+запись\s+о\s+реальном\s+геморе\s*:\s*",
        "Реальный гемор: ",
        prefix,
        flags=re.IGNORECASE,
    )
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
    elif not probivka_rows:
        # Нет строки «Ранее проверялся» и нет дневных записей — перваход / пустая статистика.
        declared_total = 0
    else:
        raise StatsDiscrepancyError(
            "На странице проверки не найдена строка «Ранее проверялся». "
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
    history_entries: list[DateCheckEntry] = []

    for row in probivka_rows:
        date_str, day_total, buckets = _parse_probivka_row(row)
        sum_day_totals += day_total
        for key, value in buckets.items():
            totals[key] += value
        history_entries.append(
            DateCheckEntry(
                date=date_str,
                not_visited=buckets["not_visited"],
                passed=buckets["passed"],
                unmarked=buckets["unmarked"],
                gemor=buckets["gemor"],
                virt=buckets["virt"],
            )
        )

    stats = CheckStats(
        total=declared_total,
        not_visited=totals["not_visited"],
        passed=totals["passed"],
        unmarked=totals["unmarked"],
        gemor=totals["gemor"],
        virt=totals["virt"],
        history=tuple(history_entries),
    )

    if sum_day_totals != declared_total or stats.computed_sum != declared_total:
        raise StatsDiscrepancyError(
            f"Обнаружено расхождение статистики проверки: "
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


def _is_confirmed_visit(entry: DateCheckEntry) -> bool:
    return entry.passed > 0 or entry.gemor > 0 or entry.virt > 0


def _recent_confirmed_visits(
    history: tuple[DateCheckEntry, ...],
    limit: int = 3,
) -> tuple[DateCheckEntry, ...]:
    """Newest confirmed visits first. Checks without a visit are excluded."""
    confirmed = [entry for entry in history if _is_confirmed_visit(entry)]
    ordered = sorted(
        confirmed,
        key=lambda entry: _parse_history_date(entry.date),
        reverse=True,
    )
    return tuple(ordered[:limit])


def _parse_history_date(value: str) -> datetime:
    try:
        return datetime.strptime(value, "%d.%m.%Y")
    except ValueError:
        return datetime.min


def _format_history_lines(
    history: tuple[DateCheckEntry, ...],
    *,
    confirmed_only: bool = False,
) -> list[str]:
    lines: list[str] = []
    for entry in history:
        if entry.passed > 0:
            prefix = f"{entry.passed} " if entry.passed > 1 else ""
            lines.append(f"{entry.date} {prefix}проходящий✅")
        if not confirmed_only:
            combined_not_visited = entry.not_visited + entry.unmarked
            if combined_not_visited > 0:
                prefix = f"{combined_not_visited} " if combined_not_visited > 1 else ""
                lines.append(f"{entry.date} {prefix}не был ⚪️")
        if entry.gemor > 0:
            prefix = f"{entry.gemor} " if entry.gemor > 1 else ""
            lines.append(f"{entry.date} {prefix}гемор 🔴")
        if entry.virt > 0:
            prefix = f"{entry.virt} " if entry.virt > 1 else ""
            lines.append(f"{entry.date} {prefix}вирт 💻")
    return lines


HISTORY_UNAVAILABLE_REPORT = (
    "⚠️ Ведутся временные технические работы. Доступна не вся информация.\n"
    "\n"
    "?\n"
    "?\n"
    "?\n"
    "\n"
    "? проверок всего\n"
    "? был 🟢\n"
    "? не был ⚪\n"
    "\n"
    "Геморы неизвестны"
)


def format_check_report(
    report: CheckReport,
    applied_status_note: str | None = None,
    *,
    for_display: bool = True,
    mask_gemor_comments: bool = False,
) -> str:
    """Format parsed CheckReport in compact date-history + totals + reviews style."""
    if not report.history_available:
        return HISTORY_UNAVAILABLE_REPORT
    stats = report.stats
    has_city_data = bool(
        stats.total
        or stats.history
        or report.reviews
        or stats.passed
        or stats.not_visited
        or stats.unmarked
        or stats.gemor
        or stats.virt
    )
    if not has_city_data:
        if for_display:
            empty_lines = [
                "Первоход",
                "0 проверок",
                "0 был 🟢",
                "0 не был ⚪️",
                "Геморы не найдены ✅",
            ]
        else:
            empty_lines = [
                "Первоход",
                "0 проверок всего",
                "0 проходок✅",
                "0 не был ⚪️",
                "Геморы не найдены",
            ]
        sections = ["\n".join(empty_lines)]
        if applied_status_note:
            sections.append(applied_status_note)
        return "\n\n".join(sections).strip()

    sections: list[str] = []

    if for_display:
        history_lines = _format_history_lines(
            _recent_confirmed_visits(stats.history),
            confirmed_only=True,
        )
        if history_lines:
            sections.append("\n".join(history_lines))
    else:
        full_history = tuple(
            sorted(stats.history, key=lambda entry: _parse_history_date(entry.date))
        )
        history_lines = _format_history_lines(full_history)
        if history_lines:
            sections.append("\n".join(history_lines))

    total_word = _plural_ru(stats.total, "проверка", "проверки", "проверок")
    total_not_visited = stats.not_visited + stats.unmarked
    if for_display:
        passed_line = f"{stats.passed} был 🟢"
    else:
        passed_word = _plural_ru(stats.passed, "проходка", "проходки", "проходок")
        passed_line = f"{stats.passed} {passed_word}✅"
    summary_lines: list[str] = [
        f"{stats.total} {total_word} всего",
        passed_line,
        f"{total_not_visited} не был ⚪️",
    ]
    if stats.gemor > 0:
        gemor_word = _plural_ru(stats.gemor, "гемор", "гемора", "геморов")
        summary_lines.append(f"{stats.gemor} {gemor_word} 🔴")
    if stats.virt > 0:
        summary_lines.append(f"{stats.virt} вирт 💻")
    sections.append("\n".join(summary_lines))

    if mask_gemor_comments and for_display:
        gemor_count = stats.gemor or len(report.reviews)
        if gemor_count > 0:
            sections.append(_locked_gemor_line(gemor_count))
        else:
            sections.append("Геморы не найдены ✅")
    elif not report.reviews:
        sections.append("Геморы не найдены ✅" if for_display else "Геморы не найдены")
    else:
        review_lines: list[str] = [
            "Геморы найдены ❌" if for_display else "Геморы найдены 🔴"
        ]
        for rev in report.reviews:
            if rev.date:
                review_lines.append(f"{rev.date} {rev.text}")
            else:
                review_lines.append(rev.text)
        sections.append("\n".join(review_lines))

    if applied_status_note:
        sections.append(applied_status_note)

    text = "\n\n".join(sections).strip()
    text = re.sub(r"intim\s*city", "", text, flags=re.IGNORECASE)
    text = re.sub(r"[ \t]{2,}", " ", text)
    text = re.sub(r" +([.,:;!?])", r"\1", text)
    return text.strip()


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
