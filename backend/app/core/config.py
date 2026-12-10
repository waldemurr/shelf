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

    # ---- Email (R16: Mailtrap SMTP, registration verification) ----
    # Empty SMTP_HOST disables sending (dev stacks); failures never crash
    # registration — resend covers them.
    SMTP_HOST: str = ""
    SMTP_PORT: int = 2525  # Mailtrap sandbox default
    SMTP_USER: str = ""
    SMTP_PASSWORD: str = ""
    SMTP_FROM: str = "ShelfSense <no-reply@shelfsense.test>"
    # True = STARTTLS (Mailtrap 2525); set False for a plain local relay.
    SMTP_TLS: bool = True
    EMAIL_VERIFICATION_REQUIRED: bool = True
    EMAIL_VERIFICATION_TTL_SECONDS: int = 86400
    # resend-verification per email (R16): 3 per hour.
    EMAIL_VERIFICATION_RESEND_LIMIT: int = 3
    EMAIL_VERIFICATION_RESEND_WINDOW_SECONDS: int = 3600
    # Public web origin used inside verification links.
    FRONTEND_URL: str = "http://localhost:8510"

    # ---- LLM provider (any OpenAI-compatible Chat Completions endpoint) ----
    # Required: base URL + API key (dummy ok for local servers) + model name.
    LLM_BASE_URL: str = ""  # e.g. https://openrouter.ai/api/v1, http://localhost:8006/v1
    LLM_API_KEY: str = ""
    LLM_MODEL: str = ""
    # Optional per-task overrides; each falls back to LLM_MODEL.
    LLM_MODEL_EXTRACTION: str = ""
    LLM_MODEL_CLASSIFIER: str = ""
    LLM_MODEL_RATIONALE: str = ""
    LLM_MODEL_AGENT: str = ""
    # Optional tuning.
    LLM_TIMEOUT_SECONDS: int = 120
    LLM_MAX_RETRIES: int = 2
    # auto | true | false — manual capability override for servers that lie.
    LLM_SUPPORTS_TOOLS: str = "auto"
    LLM_SUPPORTS_JSON_SCHEMA: str = "auto"
    # Tuning knobs (qwen4 config matrix, docs/reports/qwen4-config-matrix.md).
    # All default to auto/empty = behavior identical to the pre-matrix stack.
    # auto|json_schema|json_object|plain|none — force chat_json structured mode
    # (bypasses the capability probe); "none" never sends response_format.
    LLM_RESPONSE_FORMAT_MODE: str = "auto"
    # auto|true|false — llama.cpp chat_template_kwargs.enable_thinking.
    LLM_ENABLE_THINKING: str = "auto"
    # ""|off|low|medium|high — llama.cpp chat_template_kwargs.reasoning_effort.
    LLM_REASONING_EFFORT: str = ""
    # Per-task overrides (empty = fall back to the global knob above). Matrix
    # evidence: thinking OFF for extraction, ON for the agent.
    LLM_ENABLE_THINKING_EXTRACTION: str = ""
    LLM_ENABLE_THINKING_CLASSIFIER: str = ""
    LLM_ENABLE_THINKING_RATIONALE: str = ""
    LLM_ENABLE_THINKING_AGENT: str = ""
    LLM_REASONING_EFFORT_EXTRACTION: str = ""
    LLM_REASONING_EFFORT_CLASSIFIER: str = ""
    LLM_REASONING_EFFORT_RATIONALE: str = ""
    LLM_REASONING_EFFORT_AGENT: str = ""

    # ---- BYO LLM key (R4) ----
    # Fernet key for encrypting user-supplied LLM credentials at rest.
    # Empty/unset = the whole BYO feature is disabled.
    USER_SECRETS_KEY: str = ""
    BYO_LLM_ENABLED: bool = True

    FETCHER_DEFAULT: str = "http"
    ENABLE_CAMOUFOX: bool = False
    # Where the Camoufox browser build is expected (mounted volume in compose).
    CAMOUFOX_CACHE_DIR: str = "/home/app/.cache/camoufox"
    CRAWL_MAX_CONCURRENCY: int = 4
    CRAWL_PER_DOMAIN_RPS: float = 0.5
    USER_AGENT: str = "shelfsenseBot/0.1"

    DISCOVER_MAX_URLS_PER_RUN: int = 20
    DISCOVER_MAX_DEPTH: int = 1
    DISCOVER_SEARCH_PROVIDERS: str = "duckduckgo_html"
    # Search improvement layer: reformulate queries until enough sources pass
    # the classifier (or rounds are exhausted).
    DISCOVER_MAX_ROUNDS: int = 3
    DISCOVER_TARGET_SOURCES: int = 3
    DISCOVER_QUERIES_PER_ROUND: int = 3
    # The agent proposes discovery when a search returns fewer results than this.
    DISCOVER_MIN_RESULTS: int = 3
    # R11: relaxed classification threshold. When a round's candidates are ALL
    # rejected by the strict pass, they are re-classified once and accepted on
    # `is_supplier_page OR confidence >= this` — narrow/local queries otherwise
    # die on one conservative boolean verdict.
    DISCOVER_CLASSIFIER_MIN_CONFIDENCE: float = 0.3

    # ---- Agent ----
    # (query, region) -> filters cache, so repeated asks skip the extraction call.
    AGENT_FILTERS_CACHE_TTL_SECONDS: int = 3600
    # start_discovery cooldown per user (Redis SETNX): max one run per window.
    AGENT_DISCOVER_COOLDOWN_SECONDS: int = 600
    # R10: wall-clock budget for one /agent/ask (caps probe + filters + tool
    # loop + summary). Exceeding it returns the fallback contract (HTTP 200)
    # with a "model did not answer in time" rationale — never a 500.
    AGENT_LLM_TIMEOUT_SECONDS: int = 120
    # Q-015: conversation memory. When /agent/ask gets a session_id, the last
    # AGENT_HISTORY_MAX_MESSAGES persisted turns (user + assistant, display-text
    # projection, see agent_history.contract_display_text) are replayed into the
    # LLM context between the system prompt and the current query. Each entry is
    # also truncated to AGENT_HISTORY_MAX_MESSAGE_CHARS so a giant search result
    # can never blow the context window.
    AGENT_HISTORY_MAX_MESSAGES: int = 16
    AGENT_HISTORY_MAX_MESSAGE_CHARS: int = 1000

    # ---- Enrichment (homepage -> supplier) ----
    # Accept a corporate homepage as a partial supplier card; otherwise a
    # discovered source registers but no supplier row is ever created.
    ENRICH_SECOND_HOP: bool = True
    ENRICH_MIN_FIELDS: int = 3
    ENRICH_SECOND_HOP_PATHS: str = (
        "/contacts,/contact,/about,/o-kompanii,/catalog,/produkty,/kontakty"
    )

    # ---- Deep enrich (R13): targeted per-supplier re-crawl via the agent ----
    # Depth hard cap 2 (admin panel may lower it, never raise past 2).
    DEEP_ENRICH_MAX_DEPTH: int = 1
    DEEP_ENRICH_MAX_PAGES: int = 8
    # How many LLM-ranked same-domain links are followed beyond the default paths.
    DEEP_ENRICH_LLM_LINKS: int = 5
    # Cooldowns: per supplier (re-crawl of one domain) and per user (abuse cap).
    DEEP_ENRICH_COOLDOWN_SECONDS: int = 1800
    DEEP_ENRICH_USER_COOLDOWN_SECONDS: int = 600
    # Off by default (R13 decision): when true, a search answer automatically
    # deep-enriches the top supplier with empty contacts (depth 1, 5 pages).
    AGENT_DEEP_ENRICH_AUTO: bool = False

    # ---- Run lifecycle (R18): cancellation + heartbeat observability ----
    # A run whose stats.last_heartbeat_at is older than this is reaped to
    # failed/stats.error='stale_worker' by the scheduler (Q-018).
    RUN_STALE_SECONDS: int = 900
    # Cancel-token TTL and the hard wall-clock deadline for one run.
    RUN_MAX_LIFETIME_SECONDS: int = 3600

    # ---- Discovery requests (R17): buyer queue for manager approval ----
    DISCOVERY_REQUEST_COOLDOWN_SECONDS: int = 3600

    # ---- Offers (R3) ----
    # Freshness traffic lights computed server-side from recorded_at/valid_until.
    OFFER_FRESHNESS_DAYS_WARN: int = 30
    OFFER_FRESHNESS_DAYS_STALE: int = 90

    # ---- Crawl plan (R6A): sitemap/pagination, per-domain politeness ----
    CRAWL_DOMAIN_CONCURRENCY: int = 4
    CRAWL_MAX_PAGES_PER_DOMAIN: int = 10
    CRAWL_PAGE_BUDGET: int = 50
    CRAWL_PAGE_TIMEOUT_SECONDS: int = 20
    CRAWL_DOMAIN_JITTER_MS: int = 200
    EXTRACTION_BATCH_SIZE: int = 5

    # ---- Subagent crawler (R6B, docs/tickets/r6b-subagent-crawler.md) ----
    # Default off; R6A's plan stays the production path until the benchmark
    # in the ticket passes. When on, job_crawl hands deep crawling to an
    # isolated arq job whose LLM planner picks the next pages each iteration.
    ENABLE_SUBAGENT_CRAWL: bool = False
    SUBAGENT_MAX_ITERATIONS: int = 3
    SUBAGENT_PAGE_BUDGET: int = 15
    SUBAGENT_WALL_CLOCK_SECONDS: int = 300
    SUBAGENT_PLAN_BATCH: int = 5
    # cleaned-text length below which the subagent asks Camoufox for a render
    SUBAGENT_BROWSER_MIN_CHARS: int = 500
    SUBAGENT_BROWSER_CONCURRENCY: int = 2

    # ---- Semantic search (Q-016): hybrid lexical + pgvector embeddings ----
    # Embeddings come from any OpenAI-compatible /v1/embeddings endpoint; the
    # local stack serves bge-m3 (1024 dims) via llama.cpp on host port 8007.
    EMBEDDER_BASE_URL: str = ""  # e.g. http://host.docker.internal:8007/v1
    EMBEDDER_API_KEY: str = ""  # llama.cpp needs none; set for hosted providers
    EMBEDDER_MODEL: str = "/models/bge-m3-q8_0.gguf"
    EMBEDDER_DIM: int = 1024
    EMBEDDER_TIMEOUT_SECONDS: int = 30
    EMBEDDER_BATCH_SIZE: int = 64  # texts per /embeddings request (backfill/hook)
    EMBEDDER_MAX_RETRIES: int = 2
    # Kill switch: False = pure lexical search (ILIKE + tsvector), no embedder
    # calls at all — instant rollback without reverting code.
    SEMANTIC_SEARCH_ENABLED: bool = False

    QUEUE_BACKEND: str = "redis_arq"
    QUEUE_LAG_PAUSE_THRESHOLD: int = 1000

    # ---- Backup (pg_dump service, app/services/backup.py) ----
    # ---- Backup (pg_dump service, app/services/backup.py) ----
    BACKUP_ENABLED: bool = True
    # Dump destination; compose mounts the `backups` volume here (rw).
    BACKUP_DIR: str = "/backups"
    # Keep the newest N dumps; older ones (and their .sha256 sidecars) are pruned.
    BACKUP_RETENTION_COUNT: int = 14
    BACKUP_TIMEOUT_SECONDS: int = 1800
    # Daily arq-cron schedule (UTC) for job_backup, inside the worker container.
    BACKUP_CRON_HOUR: int = 3
    BACKUP_CRON_MINUTE: int = 0

    SEED_SUPPLIERS_PATH: str = "data/seed_suppliers.csv"
    SEED_CATEGORIES_PATH: str = "data/categories.csv"

    @property
    def database_url(self) -> str:
        return (
            f"postgresql+asyncpg://{self.POSTGRES_USER}:{self.POSTGRES_PASSWORD}"
            f"@{self.POSTGRES_HOST}:{self.POSTGRES_PORT}/{self.POSTGRES_DB}"
        )


settings = Settings()
