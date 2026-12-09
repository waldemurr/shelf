import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.ai.client import llm, validate_llm_config
from app.api.routers import (
    account,
    admin,
    agent,
    agent_history,
    auth,
    discover,
    feed,
    offers,
    supplier_admin,
    suppliers,
)
from app.core.config import settings
from app.db.session import SessionLocal
from app.scripts.seed import load_categories

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    validate_llm_config()  # fail fast on missing/contradictory config
    # R11: taxonomy re-seed on boot — load_categories is an idempotent upsert
    # that also refreshes synonyms, so new rows in data/categories.csv (the
    # compose-mounted seed CSV) reach match_categories without a manual step.
    try:
        async with SessionLocal() as db:
            await load_categories(db)
    except Exception as e:  # a read-only FS or DB hiccup must not block boot
        logger.warning("category re-seed skipped: %s", e)
    caps = await llm.probe_capabilities()  # non-fatal: the LLM may boot later
    if not caps.reachable:
        logger.warning("LLM provider unreachable at startup: %s", caps.detail)
    yield


app = FastAPI(title="Shelfsense Supplier Discovery", version="0.1.0", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[settings.FRONTEND_BASE_URL],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(auth.router)
app.include_router(suppliers.router)
app.include_router(feed.router)
app.include_router(discover.router)
app.include_router(agent.router)
app.include_router(agent_history.router)
app.include_router(account.router)
app.include_router(admin.router)
app.include_router(offers.router)
app.include_router(supplier_admin.router)


@app.get("/healthz")
async def healthz():
    caps = await llm.probe_capabilities()
    return {
        "ok": True,
        "llm": {
            "reachable": caps.reachable,
            "base_url": settings.LLM_BASE_URL,
            "model": settings.LLM_MODEL,
            "json_mode": caps.json_mode(),
            "tools": caps.tools,
        },
    }
