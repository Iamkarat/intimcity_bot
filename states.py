from aiogram.fsm.state import State, StatesGroup


class CheckStates(StatesGroup):
    waiting_phone = State()
    waiting_telegram_id = State()
    waiting_mamba_id = State()
