from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

BACKEND_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = BACKEND_ROOT / "data"
DEFAULT_DB = DATA_DIR / "gate_ai_trader.db"

# Gate official write rate ceilings (docs dated ~2026; keep conservative defaults below)
GATE_WRITE_MAX_RPS = 100
GATE_CANCEL_MAX_RPS = 200


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    bind_host: str = "127.0.0.1"
    bind_port: int = 8000
    database_url: str = f"sqlite+aiosqlite:///{DEFAULT_DB.as_posix()}"
    secrets_master_key: str = ""
    app_data_dir: str = ""

    def resolve_app_data_dir(self) -> Path:
        if self.app_data_dir:
            return Path(self.app_data_dir)
        local = os.environ.get("LOCALAPPDATA")
        if local:
            return Path(local) / "gate-ai-trader"
        return BACKEND_ROOT / "runtime"


@lru_cache
def get_settings() -> Settings:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    return Settings()


AI_PROVIDER_PRESETS = {
    "openai": {
        "base_url": "https://api.openai.com/v1",
        "model": "gpt-4o-mini",
    },
    "deepseek": {
        "base_url": "https://api.deepseek.com/v1",
        "model": "deepseek-reasoner",
    },
}
