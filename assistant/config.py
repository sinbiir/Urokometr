import re
from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    bot_token: str = ""
    telegram_proxy: str = ""
    # Telegram ID администраторов через запятую: им доступна рассылка /broadcast
    admin_ids: str = ""
    broadcast_pause_seconds: float = 0.05

    llm_api_key: str = ""
    llm_base_url: str = "https://contest.ctai.dev/v1"
    llm_model: str = "GigaChat/GigaChat-4-708B-A41"
    llm_aux_model: str = ""
    llm_timeout: float = 120.0

    secret_key: str = ""
    default_timezone: str = "Europe/Moscow"
    database_url: str = "sqlite+aiosqlite:///./data/assistant.db"

    web_host: str = "127.0.0.1"
    web_port: int = 8080
    public_base_url: str = ""

    google_client_id: str = ""
    google_client_secret: str = ""

    diary_base_url: str = "http://127.0.0.1:8080/diary"
    diary_db_path: str = "./data/diary.db"
    diary_teacher_password: str = ""

    whisper_model: str = "small"
    whisper_device: str = "cpu"
    whisper_compute_type: str = "int8"
    whisper_cpu_threads: int = 0  # 0 — автоматический выбор; на VPS с одним vCPU задайте 1

    event_reminder_minutes: int = 30
    task_reminder_minutes: int = 30
    scheduler_interval_seconds: int = 30
    history_messages: int = 30
    agent_max_steps: int = 6

    @property
    def admin_id_set(self) -> set[int]:
        return {int(part) for part in re.split(r"[,;\s]+", self.admin_ids) if part.isdigit()}


@lru_cache
def get_settings() -> Settings:
    return Settings()
