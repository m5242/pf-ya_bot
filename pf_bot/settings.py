import os
from dataclasses import dataclass

from dotenv import load_dotenv

load_dotenv()


@dataclass(frozen=True)
class Settings:
    yandex_bot_token: str
    planfix_account: str
    planfix_token: str
    planfix_base_url: str
    web_host: str
    web_port: int
    public_url: str
    categories_file: str
    database: str
    analysts_chat_id: str = ""  # chat_id чата «Аналитики»; если пусто — ищем по имени

    @property
    def task_url_template(self) -> str:
        return f"https://{self.planfix_account}.planfix.ru/task/{{task_id}}"


def load_settings() -> Settings:
    token = os.getenv("YANDEX_BOT_API_KEY", "").strip()
    if not token:
        raise RuntimeError("Не задан YANDEX_BOT_API_KEY в .env")
    account = os.getenv("PLANFIX_ACCOUNT", "").strip()
    pf_token = os.getenv("PLANFIX_TOKEN", "").strip()
    if not account or not pf_token:
        raise RuntimeError("Не заданы PLANFIX_ACCOUNT и PLANFIX_TOKEN в .env")
    return Settings(
        yandex_bot_token=token,
        planfix_account=account,
        planfix_token=pf_token,
        planfix_base_url=os.getenv(
            "PLANFIX_BASE_URL", f"https://{account}.planfix.ru/rest"
        ).rstrip("/"),
        web_host=os.getenv("WEB_HOST", "0.0.0.0"),
        web_port=int(os.getenv("WEB_PORT", "8080")),
        public_url=os.getenv("PUBLIC_URL", "").rstrip("/"),
        categories_file=os.getenv("CATEGORIES_FILE", "categories.json"),
        database=os.getenv("DATABASE", "bot.db"),
        analysts_chat_id=os.getenv("ANALYSTS_CHAT_ID", "").strip(),
    )
