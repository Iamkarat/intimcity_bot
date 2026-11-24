from __future__ import annotations

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup


def intro_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="Авторизоваться",
                    callback_data="access:authorize",
                )
            ],
            [
                InlineKeyboardButton(
                    text="PRESIDENT FORUM ↗",
                    url="https://t.me/+sKrL8ukXGHVjMjQy",
                )
            ],
            [
                InlineKeyboardButton(
                    text="PRESIDENT SCHOOL ↗",
                    url="https://presidentmodel.io/forum/#qa",
                )
            ],
        ]
    )


def main_menu_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📞 Телефон", callback_data="check:phone")],
            [InlineKeyboardButton(text="✈️ Telegram ID", callback_data="check:telegram")],
            [
                InlineKeyboardButton(
                    text="President Probiv",
                    url="https://t.me/Presidentprobiv_bot",
                )
            ],
        ]
    )


def result_keyboard(
    check_type: str | None = None,
    token: str | None = None,
    can_mark: bool = False,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []

    if can_mark and token:
        rows.append(
            [
                InlineKeyboardButton(
                    text="🟡 Не были",
                    callback_data=f"st:nebil:{token}",
                ),
                InlineKeyboardButton(
                    text="🟢 Проходящие",
                    callback_data=f"st:prohod:{token}",
                ),
                InlineKeyboardButton(
                    text="🔴 Геморы",
                    callback_data=f"st:gemor:{token}",
                ),
            ]
        )

    new_check_callback = f"check:{check_type}" if check_type else "action:main_menu"
    rows.append(
        [
            InlineKeyboardButton(
                text="🔄 Новая проверка",
                callback_data=new_check_callback,
            ),
            InlineKeyboardButton(
                text="🏠 Главное меню",
                callback_data="action:main_menu",
            ),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def comment_prompt_keyboard(allow_skip: bool = True) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if allow_skip:
        rows.append(
            [InlineKeyboardButton(text="⏭ Пропустить", callback_data="st_act:skip")]
        )
    rows.append(
        [InlineKeyboardButton(text="❌ Отмена", callback_data="st_act:cancel")]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def confirm_status_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="✅ Сохранить", callback_data="st_act:save"),
                InlineKeyboardButton(text="❌ Отмена", callback_data="st_act:cancel"),
            ]
        ]
    )
