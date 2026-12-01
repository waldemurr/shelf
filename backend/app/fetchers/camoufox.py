from __future__ import annotations
import datetime as dt
from app.core.config import settings
from .base import RawDoc

class CamoufoxFetcher:
    async def fetch(self, url: str) -> RawDoc:
        if not settings.ENABLE_CAMOUFOX:
            raise RuntimeError("Camoufox disabled by config")
        from camoufox.async_api import AsyncCamoufox  # type: ignore
        async with AsyncCamoufox(headless=True) as browser:
            page = await browser.new_page()
            await page.goto(url, wait_until="networkidle")
            html = await page.content()
        return RawDoc(url=url, status=200, html=html,
                      fetched_at=dt.datetime.utcnow().isoformat(), fetcher="camoufox")
