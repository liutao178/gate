from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="GOLD_", env_file=".env", extra="ignore")

    bind_host: str = "127.0.0.1"
    bind_port: int = 8001
    database_url: str = "sqlite+aiosqlite:///./data/gold_trader.db"
    gate_api_base: str = "http://127.0.0.1:8000"
    default_import_symbol: str = "XAUUSD"
    cors_origins: str = "http://127.0.0.1:5173,http://localhost:5173"

    def resolve_data_dir(self) -> Path:
        root = Path(__file__).resolve().parents[1]
        data = root / "data"
        data.mkdir(parents=True, exist_ok=True)
        return data


@lru_cache
def get_settings() -> Settings:
    return Settings()
