from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
ENV_PATH = BASE_DIR / ".env"
DEFAULT_INTIMCITY_URL = "https://rlc.intimcity.cards/blacklist/probiv"
DEFAULT_WELCOME_IMAGE_PATH = BASE_DIR / "assets" / "welcome.jpg"


def _parse_allowed_user_ids(raw: str) -> frozenset[int]:
    user_ids: set[int] = set()
    for chunk in raw.split(","):
        value = chunk.strip()
        if not value:
            continue
        if not value.isdigit():
            raise ValueError(
                "Некорректный Telegram ID в ALLOWED_USER_IDS: ожидается целое число"
            )
        user_ids.add(int(value))
    return frozenset(user_ids)


def _parse_bool(raw: str | None, default: bool) -> bool:
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() not in {"0", "false", "no", "off"}


@dataclass(frozen=True, repr=False)
class Settings:
    bot_token: str
    allowed_user_ids: frozenset[int]
    void_api_token: str
    intimcity_login: str
    intimcity_password: str
    intimcity_url: str
    headless: bool
    request_timeout_ms: int
    session_dir: Path
    storage_state_path: Path
    verified_users_path: Path
    access_answer: str
    welcome_image_path: Path
    intimcity_access_code: str = ""
    openai_api_key: str = ""
    openai_model: str = "gpt-5-mini"
    openai_reasoning_effort: str = "minimal"
    required_channel_id: int = -1004454074483
    required_channel_url: str = "https://t.me/+sKrL8ukXGHViMjQy"
    admin_contact_url: str = "https://t.me/Video_lifeee"
    admin_notifications_chat_id: int = 0
    access_db_path: Path = BASE_DIR / ".browser_state" / "access.sqlite3"
    google_spreadsheet_id: str = ""
    google_service_account_json_b64: str = ""

    def __repr__(self) -> str:
        return (
            "Settings("
            f"bot_token={'***' if self.bot_token else '<empty>'}, "
            f"allowed_user_ids_count={len(self.allowed_user_ids)}, "
            f"void_api_token={'***' if self.void_api_token else '<empty>'}, "
            f"openai_api_key={'***' if self.openai_api_key else '<empty>'}, "
            f"openai_model={self.openai_model!r}, "
            f"intimcity_login={'***' if self.intimcity_login else '<empty>'}, "
            f"intimcity_password={'***' if self.intimcity_password else '<empty>'}, "
            f"intimcity_url={self.intimcity_url!r}, "
            f"headless={self.headless}"
            ")"
        )

    def validate_intimcity(self) -> None:
        missing: list[str] = []
        if not self.intimcity_login:
            missing.append("INTIMCITY_LOGIN")
        if not self.intimcity_password:
            missing.append("INTIMCITY_PASSWORD")
        if not self.intimcity_url:
            missing.append("INTIMCITY_URL")
        if missing:
            raise ValueError(
                f"В файле .env не заполнены обязательные переменные: {', '.join(missing)}"
            )

    def validate_bot(self) -> None:
        self.validate_intimcity()
        missing: list[str] = []
        if not self.bot_token:
            missing.append("BOT_TOKEN")
        if not self.allowed_user_ids:
            missing.append("ALLOWED_USER_IDS")
        if missing:
            raise ValueError(
                f"В файле .env не заполнены обязательные переменные: {', '.join(missing)}"
            )


def _resolve_session_dir() -> Path:
    custom = os.getenv("SESSION_DIR", "").strip()
    if custom:
        return Path(custom)
    # Use Amvera persistent mount /data automatically when running in container
    amvera_data = Path("/data")
    if amvera_data.is_dir() and os.access(amvera_data, os.W_OK):
        return amvera_data
    return BASE_DIR / ".browser_state"


def load_settings(env_path: Path = ENV_PATH) -> Settings:
    load_dotenv(dotenv_path=env_path, override=False)

    session_dir = _resolve_session_dir()
    timeout_raw = os.getenv("INTIMCITY_TIMEOUT_MS", "25000").strip()
    timeout_ms = int(timeout_raw) if timeout_raw.isdigit() else 25000

    return Settings(
        bot_token=os.getenv("BOT_TOKEN", "").strip(),
        allowed_user_ids=_parse_allowed_user_ids(os.getenv("ALLOWED_USER_IDS", "")),
        void_api_token=os.getenv("VOID_API_TOKEN", "").strip(),
        intimcity_login=os.getenv("INTIMCITY_LOGIN", "").strip(),
        intimcity_password=os.getenv("INTIMCITY_PASSWORD", "").strip(),
        intimcity_url=os.getenv("INTIMCITY_URL", DEFAULT_INTIMCITY_URL).strip()
        or DEFAULT_INTIMCITY_URL,
        headless=_parse_bool(os.getenv("INTIMCITY_HEADLESS"), default=True),
        request_timeout_ms=timeout_ms,
        session_dir=session_dir,
        storage_state_path=session_dir / "storage_state.json",
        verified_users_path=session_dir / "verified_users.json",
        access_answer=os.getenv("ACCESS_ANSWER", "ананас").strip().lower() or "ананас",
        welcome_image_path=DEFAULT_WELCOME_IMAGE_PATH,
        intimcity_access_code=os.getenv("INTIMCITY_ACCESS_CODE", "").strip(),
        openai_api_key=os.getenv("OPENAI_API_KEY", "").strip(),
        openai_model=os.getenv("OPENAI_MODEL", "gpt-5-mini").strip() or "gpt-5-mini",
        openai_reasoning_effort=os.getenv("OPENAI_REASONING_EFFORT", "minimal").strip(),
        required_channel_id=int(
            os.getenv("REQUIRED_CHANNEL_ID", "-1004454074483").strip()
            or "-1004454074483"
        ),
        required_channel_url=os.getenv(
            "REQUIRED_CHANNEL_URL", "https://t.me/+sKrL8ukXGHViMjQy"
        ).strip(),
        admin_contact_url=os.getenv(
            "ADMIN_CONTACT_URL", "https://t.me/Video_lifeee"
        ).strip(),
        admin_notifications_chat_id=int(
            os.getenv("ADMIN_NOTIFICATIONS_CHAT_ID", "0").strip() or "0"
        ),
        access_db_path=session_dir / "access.sqlite3",
        google_spreadsheet_id=os.getenv("GOOGLE_SPREADSHEET_ID", "").strip(),
        google_service_account_json_b64=os.getenv(
            "GOOGLE_SERVICE_ACCOUNT_JSON_B64", ""
        ).strip(),
    )
