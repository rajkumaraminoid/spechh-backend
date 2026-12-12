from functools import lru_cache
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    environment: str = "dev"  # dev | prod
    database_url: str = "sqlite:///./lexnote.db"
    secret_key: str = "change-me"
    access_token_minutes: int = 480
    cors_origins: str = "http://localhost:5173"
    storage_backend: str = "local"
    storage_dir: str = "./storage"
    max_audio_mb: int = 200
    bootstrap_admin_email: str = "admin@lexnote.local"
    bootstrap_admin_password: str = "ChangeMe#2026"
    bootstrap_admin_name: str = "Administrator"
    seed_demo_data: bool = False
    sarvam_api_key: str = ""
    aminoid_api_url: str = ""
    aminoid_api_key: str = ""
    llm_provider: str = "gemini"
    gemini_api_key: str = ""
    gemini_model: str = "gemini-3.5-flash-lite"
    gemini_fallback_model: str = ""
    llm_allow_real_data: bool = False

    @property
    def cors_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]


@lru_cache
def get_settings() -> Settings:
    return Settings()
