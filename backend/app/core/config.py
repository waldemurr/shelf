from pydantic_settings import BaseSettings, SettingsConfigDict

class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    APP_ENV: str = "development"
    APP_BASE_URL: str = "http://localhost:8000"
    FRONTEND_BASE_URL: str = "http://localhost:3000"

    POSTGRES_HOST: str = "postgres"
    POSTGRES_PORT: int = 5432
    POSTGRES_DB: str = "shelfsense"
    POSTGRES_USER: str = "shelfsense"
    POSTGRES_PASSWORD: str = "change_me"

    REDIS_URL: str = "redis://redis:6379/0"

    JWT_SECRET: str = "change_me"
    JWT_ACCESS_TTL_MIN: int = 60
    JWT_REFRESH_TTL_DAYS: int = 30

    OPENROUTER_API_KEY: str = ""
    OPENROUTER_BASE_URL: str = "https://openrouter.ai/api/v1"
    OPENROUTER_MODEL_EXTRACT: str = "openrouter/auto"
    OPENROUTER_MODEL_CLASSIFY: str = "openrouter/auto"
    OPENROUTER_MODEL_RATIONALE: str = "openrouter/auto"
    OPENROUTER_MODEL_AGENT: str = "openrouter/auto"
    OPENROUTER_HTTP_REFERER: str = "http://localhost:3000"
    OPENROUTER_APP_TITLE: str = "shelfsense Supplier Discovery"

    FETCHER_DEFAULT: str = "http"
    ENABLE_CAMOUFOX: bool = False
    CRAWL_MAX_CONCURRENCY: int = 4
    CRAWL_PER_DOMAIN_RPS: float = 0.5
    USER_AGENT: str = "shelfsenseBot/0.1"

    DISCOVER_MAX_URLS_PER_RUN: int = 20
    DISCOVER_MAX_DEPTH: int = 1
    DISCOVER_SEARCH_PROVIDERS: str = "duckduckgo_html"

    QUEUE_BACKEND: str = "redis_arq"
    QUEUE_LAG_PAUSE_THRESHOLD: int = 1000

    SEED_SUPPLIERS_PATH: str = "data/seed_suppliers.csv"
    SEED_CATEGORIES_PATH: str = "data/categories.csv"

    @property
    def database_url(self) -> str:
        return (
            f"postgresql+asyncpg://{self.POSTGRES_USER}:{self.POSTGRES_PASSWORD}"
            f"@{self.POSTGRES_HOST}:{self.POSTGRES_PORT}/{self.POSTGRES_DB}"
        )

settings = Settings()