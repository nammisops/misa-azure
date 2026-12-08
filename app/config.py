"""Settings read from environment variables (and from .env when running locally)."""

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    db_host: str
    db_port: int = 5432
    db_name: str = "misa"
    db_user: str = "misa_app"
    db_password: SecretStr
    db_sslmode: str = "require"

    pool_min_size: int = 1
    pool_max_size: int = 10


settings = Settings()
