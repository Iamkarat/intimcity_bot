from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable

from aiogram import Bot

logger = logging.getLogger(__name__)

PACKS_BY_ROLE: dict[str, tuple[str, ...]] = {
    "main": ("rewodew20emogi", "MergerPlan"),
    "bank": ("MergerPlan", "EdinZakaz_emojipack"),
    "contacts": ("StarGlowCelestialWave", "MergerPlan"),
    "inn": ("ugibddrb", "EdinZakaz_emojipack"),
    "passport": ("ugibddrb",),
    "gosuslugi": ("gosuslugi_logo",),
    "nationality": ("PresidentPR",),
    "search": ("ROSREESTR2023_by_TgEmodziBot", "StarGlowCelestialWave"),
    "conclusion": ("rewodew20emogi", "MergerPlan"),
    "rating": ("StarGlowCelestialWave",),
}

FALLBACK_BY_ROLE = {
    "main": "📄",
    "bank": "🏦",
    "contacts": "🌐",
    "inn": "🆔",
    "passport": "🛂",
    "gosuslugi": "🏛",
    "nationality": "🧑",
    "search": "🔎",
    "conclusion": "✍️",
    "rating": "🟡",
}

PREFERRED_FALLBACKS: dict[str, tuple[str, ...]] = {
    "main": ("📄", "📑", "📝", "📋"),
    "bank": ("🏦", "🏛", "💳", "💰"),
    "contacts": ("🌐", "📊", "📈", "📱"),
    "inn": ("🆔", "💳", "📇"),
    "passport": ("🛂", "📘", "📕"),
    "gosuslugi": ("🏛", "🇷🇺", "🔵"),
    "nationality": ("🧑", "👤", "🧔", "👨", "🇷🇺"),
    "search": ("🔎", "🔍", "📊"),
    "conclusion": ("✍️", "📝", "🖊", "✏️"),
    "rating": ("🟡", "⭐", "🌟", "✨"),
}


def emoji_html(role: str, custom_ids: dict[str, str] | None = None) -> str:
    fallback = FALLBACK_BY_ROLE[role]
    custom_id = (custom_ids or {}).get(role)
    if not custom_id:
        return fallback
    return f'<tg-emoji emoji-id="{custom_id}">{fallback}</tg-emoji>'


def _pick_sticker(role: str, stickers: Iterable[object]) -> object | None:
    available = [
        sticker
        for sticker in stickers
        if getattr(sticker, "custom_emoji_id", None)
    ]
    if not available:
        return None
    preferred = PREFERRED_FALLBACKS.get(role, ())
    for emoji in preferred:
        for sticker in available:
            if getattr(sticker, "emoji", None) == emoji:
                return sticker
    return available[0]


async def load_custom_emoji_ids(bot: Bot) -> dict[str, str]:
    pack_names = sorted({
        name
        for names in PACKS_BY_ROLE.values()
        for name in names
    })

    async def fetch(name: str):
        try:
            return name, await bot.get_sticker_set(name)
        except Exception as exc:
            logger.warning(
                "Could not load custom emoji pack %s (%s).",
                name,
                type(exc).__name__,
            )
            return name, None

    loaded = dict(await asyncio.gather(*(fetch(name) for name in pack_names)))
    result: dict[str, str] = {}
    for role, names in PACKS_BY_ROLE.items():
        for name in names:
            sticker_set = loaded.get(name)
            if sticker_set is None:
                continue
            sticker = _pick_sticker(role, sticker_set.stickers)
            if sticker is not None:
                result[role] = str(sticker.custom_emoji_id)
                break
    logger.info("Loaded custom emoji roles: %d/%d.", len(result), len(PACKS_BY_ROLE))
    return result
