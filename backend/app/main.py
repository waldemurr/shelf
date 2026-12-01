from backend.app.api.routers import discover
from backend.app.api.routers import account, admin, agent, auth, feed
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from backend.app.api.routers import suppliers
from app.core.config import settings

app = FastAPI(title="Goulash Supplier Discovery", version="0.1.0")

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
app.include_router(account.router)
app.include_router(admin.router)

@app.get("/healthz")
async def healthz():
    return {"ok": True}