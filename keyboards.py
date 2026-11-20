from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup


def main_menu_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📞 Телефон", callback_data="check:phone")],
            [InlineKeyboardButton(text="✈️ Telegram ID", callback_data="check:telegram")],
            [InlineKeyboardButton(text="👤 Мамба ID", callback_data="check:mamba")],
        ]
    )


def result_keyboard(check_type: str | None = None) -> InlineKeyboardMarkup:
    new_check_callback = f"check:{check_type}" if check_type else "action:main_menu"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="🔄 Новая проверка", callback_data=new_check_callback),
                InlineKeyboardButton(text="🏠 Главное меню", callback_data="action:main_menu"),
            ]
        ]
    )
