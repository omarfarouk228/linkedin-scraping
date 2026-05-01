from functools import lru_cache
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    # App
    APP_TITLE: str = "LinkedIn Scraper API"
    APP_VERSION: str = "1.0.0"
    DEBUG: bool = False

    # Redis
    REDIS_URL: str = "redis://localhost:6379"
    CACHE_TTL: int = 86400  # 24h

    # Playwright
    STATE_JSON_PATH: str = "state.json"
    HEADLESS: bool = True
    PAGE_TIMEOUT: int = 60000        # 60s en ms
    NAVIGATION_TIMEOUT: int = 90000  # 90s en ms

    # Délais aléatoires anti-détection (ms)
    MIN_DELAY_MS: int = 1000
    MAX_DELAY_MS: int = 3000

    # Logging
    LOG_LEVEL: str = "INFO"

    model_config = {"env_file": ".env", "case_sensitive": True}


@lru_cache()
def get_settings() -> Settings:
    return Settings()
