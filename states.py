from aiogram.fsm.state import State, StatesGroup


class CheckStates(StatesGroup):
    waiting_phone = State()
    waiting_telegram_id = State()
    waiting_status_comment = State()
    confirming_status = State()
