from __future__ import annotations

from urllib.parse import quote

from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
)

TARIFF_TITLES = {
    "PROMO": "PRESIDENT SCORE PROMO",
    "LITE": "PRESIDENT SCORE LITE",
    "PRO": "PRESIDENT SCORE PRO",
    "BUSINESS": "PRESIDENT SCORE BUSINESS",
}
TARIFF_QUOTAS = {
    "PROMO": 25,
    "LITE": 150,
    "PRO": 600,
    "BUSINESS": 2000,
}
_TARIFF_BUTTONS = {
    "PROMO": "Промо",
    "LITE": "Лайт",
    "PRO": "Про 🔥",
    "BUSINESS": "Бизнес",
}
_TARIFF_BUTTON_STYLES = {
    "LITE": "danger",
    "PRO": "success",
}


def entry_post_keyboard(url: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="ЧИТАТЬ СТАТЬЮ",
                    url=url,
                    style="primary",
                )
            ]
        ]
    )


def intro_keyboard(
    channel_url: str = "https://t.me/+sKrL8ukXGHViMjQy",
) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="Подписаться на PRESIDENT SCHOOL ↗",
                    url=channel_url,
                    style="success",
                )
            ],
            [
                InlineKeyboardButton(
                    text="PRESIDENT FORUM ↗",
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


NEW_GUEST_MENU_BUTTON = "Новый гость"
WAITING_MENU_PREFIX = "📋 Мой лист ожидания"
SUPPORT_MENU_BUTTON = "🛠 Техподдержка"
SUBSCRIPTION_MENU_BUTTON = "💳 Статус подписки"


def support_link_keyboard() -> InlineKeyboardMarkup:
    """One tap opens the support chat. Reply-keyboard buttons cannot be links."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="Техподдержка",
                    url="https://t.me/Video_lifeee",
                )
            ]
        ]
    )


def bottom_menu_keyboard(waiting_count: int) -> ReplyKeyboardMarkup:
    """Persistent bottom menu. The first row starts a new check."""
    count = max(0, int(waiting_count))
    return ReplyKeyboardMarkup(
        keyboard=[
            [
                KeyboardButton(
                    text=NEW_GUEST_MENU_BUTTON,
                    style="success",
                )
            ],
            [KeyboardButton(text=f"{WAITING_MENU_PREFIX} ({count})")],
            [
                KeyboardButton(text=SUPPORT_MENU_BUTTON),
                KeyboardButton(text=SUBSCRIPTION_MENU_BUTTON),
            ],
        ],
        resize_keyboard=True,
        is_persistent=True,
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


def admin_link_keyboard(admin_url: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="Написать администратору", url=admin_url)]
        ]
    )


def tariff_draft(plan: str, telegram_id: int) -> str:
    title = TARIFF_TITLES[plan]
    if plan == "PROMO":
        opening = f"Добрый день! Хочу активировать бесплатный доступ к {title}."
    else:
        opening = f"Добрый день! Хочу приобрести доступ к {title}."
    return f"{opening}\nID заявки: {telegram_id}"


def admin_draft_url(admin_url: str, text: str) -> str:
    cleaned = admin_url.strip().split("?", 1)[0].rstrip("/")
    username = cleaned.rsplit("/", 1)[-1]
    if not username or username.startswith("+"):
        return admin_url
    return f"https://t.me/{username}?text={quote(text)}"


def tariff_offer_text(role: str, telegram_id: int) -> str:
    if role != "agency":
        return (
            "Выберите тариф.\n"
            "\n"
            "PROMO — Только для новых пользователей\n"
            "Вы получите\n"
            "<blockquote>"
            "- 25 запросов\n"
            "- все функции тарифа PRO"
            "</blockquote>\n"
            "\n"
            "LITE — 4 999 ₽\n"
            "Вы получите\n"
            "- 150 запросов\n"
            "- список проверок от других моделей с датами посещений\n"
            "- наличие негативных отзывов\n"
            "- основные данные\n"
            "- наличие гос услуг паспорта инн привязанные к номеру\n"
            "- определение национальности\n"
            "- записи в телефонных книгах\n"
            "- наличие банков и какие\n"
            "- урок обучение как смотреть анализ\n"
            "\n"
            "PRO — 8 999 ₽\n"
            "Вы получите\n"
            "<blockquote>"
            "600 запросов.\n"
            "- Весь список функций из подписки LITE\n"
            "- Доступ к выводу о номере\n"
            "- Доступ к рекомендациям по работе с гостем\n"
            "- ДОСТУП К РЕЙТИНГУ"
            "</blockquote>\n"
            "\n"
            "ВАРИАНТЫ ОПЛАТЫ\n"
            "СБП\n"
            "USDT / БИТКОИН\n"
            "\n"
            "реквизиты сообщает администратор.\n"
            "\n"
            f"ID заявки: {telegram_id}\n"
            "После оплаты нажмите «Ввести ключ»."
        )
    return "\n".join(
        [
            "Выберите тариф.",
            "",
            "PROMO — бесплатно, 25 запросов, один раз.",
            "LITE — 4 999 ₽, 150 запросов. В отчёте остаются данные проверки. "
            "Рейтинг и рекомендация не выводятся.",
            "PRO — 8 999 ₽, 600 запросов. В отчёте есть рейтинг и рекомендация.",
            "BUSINESS — 23 999 ₽, 2 000 запросов, функции PRO и до 10 аккаунтов.",
            "",
            "Оплата: криптоперевод в BTC или USDT (TRC-20).",
            "Сумму перевода сообщает администратор.",
            "",
            f"ID заявки: {telegram_id}",
            "После оплаты нажмите «Ввести ключ».",
        ]
    )


def tariff_keyboard(
    role: str,
    telegram_id: int,
    admin_url: str,
) -> InlineKeyboardMarkup:
    plans = ["PROMO", "LITE", "PRO"]
    if role == "agency":
        plans.append("BUSINESS")
    rows = []
    for plan in plans:
        button = InlineKeyboardButton(
            text=_TARIFF_BUTTONS[plan],
            url=admin_draft_url(admin_url, tariff_draft(plan, telegram_id)),
            style=_TARIFF_BUTTON_STYLES.get(plan),
        )
        rows.append([button])
    rows.append(
        [
            InlineKeyboardButton(
                text="Ввести ключ",
                callback_data="access:enter_key",
            )
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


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
            [
                InlineKeyboardButton(
                    text="Новый гость",
                    callback_data="check:phone",
                    style="success",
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
                    text="🟢 Был",
                    callback_data=f"st:prohod:{token}",
                ),
                InlineKeyboardButton(
                    text="⚪ не был",
                    callback_data=f"st:nebil:{token}",
                ),
                InlineKeyboardButton(
                    text="🔴 гемор",
                    callback_data=f"st:gemor:{token}",
                ),
            ]
        )

    if token:
        rows.append(
            [
                InlineKeyboardButton(
                    text="📋 Лист ожидания",
                    callback_data=f"wait:{token}",
                    style="primary",
                )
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


def premium_amount_keyboard(token: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="от 1 до 30 тыс.",
                    callback_data=f"prem:a:{token}",
                )
            ],
            [
                InlineKeyboardButton(
                    text="от 30 до 70 тыс.",
                    callback_data=f"prem:b:{token}",
                )
            ],
            [
                InlineKeyboardButton(
                    text="от 70 до 100 тыс.",
                    callback_data=f"prem:c:{token}",
                )
            ],
            [
                InlineKeyboardButton(
                    text="Новый гость",
                    callback_data=f"prem:skip:{token}",
                    style="success",
                )
            ],
        ]
    )
