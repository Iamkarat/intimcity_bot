from __future__ import annotations

from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
)


def intro_keyboard(
    channel_url: str = "https://t.me/+sKrL8ukXGHViMjQy",
) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="Подписаться на PRESIDENT FORUM ↗",
                    url=channel_url,
                )
            ],
            [
                InlineKeyboardButton(
                    text="PRESIDENT SCHOOL ↗",
                    url="https://presidentmodel.io/forum/#qa",
                )
            ],
            [
                InlineKeyboardButton(
                    text="Проверить подписку",
                    callback_data="access:check_subscription",
                )
            ],
        ]
    )


def authorize_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="Хочу использовать бота",
                    callback_data="access:authorize",
                )
            ]
        ]
    )


def contact_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [
                KeyboardButton(
                    text="Поделиться номером телефона",
                    request_contact=True,
                )
            ]
        ],
        resize_keyboard=True,
        one_time_keyboard=True,
        input_field_placeholder="Отправьте свой контакт",
    )


def payment_keyboard(admin_url: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="Оплатить $50", url=admin_url)],
            [
                InlineKeyboardButton(
                    text="Ввести ключ",
                    callback_data="access:enter_key",
                )
            ],
        ]
    )


def role_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="Модель",
                    callback_data="access:role:model",
                ),
                InlineKeyboardButton(
                    text="Агентство",
                    callback_data="access:role:agency",
                ),
            ]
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
