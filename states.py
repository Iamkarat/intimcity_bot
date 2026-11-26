from aiogram.fsm.state import State, StatesGroup


class CheckStates(StatesGroup):
    waiting_phone = State()
    waiting_telegram_id = State()
    waiting_status_comment = State()
    confirming_status = State()


class OnboardingStates(StatesGroup):
    waiting_contact = State()
    waiting_key = State()
    waiting_model_comment = State()
    waiting_model_video = State()
    waiting_agency_website = State()
    waiting_agency_comment = State()
