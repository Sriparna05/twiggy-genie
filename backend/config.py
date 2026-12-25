"""Centralized application settings loaded from environment variables."""

from functools import lru_cache
from pathlib import Path
from pydantic_settings import BaseSettings, SettingsConfigDict


BASE_DIR = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(BASE_DIR / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    database_url: str = f"sqlite:///{BASE_DIR / 'twiggy_genie.db'}"
    jwt_secret: str = "dev-twiggy-genie-secret-replace-in-prod-32bytes"
    jwt_algorithm: str = "HS256"
    jwt_expire_hours: int = 168

    # Optional external LLM configuration (supports gemini, groq, openrouter, openai)
    llm_provider: str = "gemini"
    llm_api_key: str = ""
    llm_model: str = "gemini-2.5-flash"

    # Commerce & Guardrail configuration
    confirmation_ttl_seconds: int = 300
    high_value_threshold_inr: int = 2000
    order_simulator_step_seconds: int = 10
    app_base_url: str = "http://localhost:8000"


CITY_COORDINATES: dict[str, tuple[float, float]] = {
    "Bengaluru": (12.9716, 77.5946),
    "Mumbai": (19.0760, 72.8777),
    "Delhi": (28.6139, 77.2090),
    "Hyderabad": (17.3850, 78.4867),
    "Chennai": (13.0827, 80.2707),
    "Pune": (18.5204, 73.8567),
}


@lru_cache
def get_settings() -> Settings:
    return Settings()
