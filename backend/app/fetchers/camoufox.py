from __future__ import annotations

import asyncio
import datetime as dt
import logging

from app.core.config import settings

from .base import RawDoc

logger = logging.getLogger(__name__)

# Firefox engine needs ~ this long for networkidle on heavy pages; anything
# beyond it is a stuck connection, not a slow page.
_PAGE_TIMEOUT_MS = 45_000


class CamoufoxFetcher:
    """Stealth-Firefox fetcher (camoufox) for targets that block plain httpx.

    The browser is launched lazily and reused across fetches: starting one
    costs seconds, while pages are cheap. All methods fail with RuntimeError
    when ENABLE_CAMOUFOX is off, so callers must gate on the flag.
    """

    def __init__(self) -> None:
        self._browser: object | None = None
        self._lock = asyncio.Lock()

    async def _ensure_browser(self):
        if self._browser is None:
            async with self._lock:
                if self._browser is None:
                    from camoufox.async_api import AsyncCamoufox  # type: ignore

                    logger.info("camoufox: launching browser")
                    try:
                        self._browser = await AsyncCamoufox(
                            headless=True,
                            locale="ru-RU",
                            humanize=True,
                            i_know_what_im_doing=True,  # canvas noise on purpose
                        ).__aenter__()
                    except FileNotFoundError as e:
                        # The browser build lives in a volume, not in the image;
                        # an empty volume must produce an actionable error.
                        raise RuntimeError(
                            "Camoufox browser not installed — run "
                            "`docker compose --profile init run --rm camoufox-fetch` "
                            f"(cache dir: {settings.CAMOUFOX_CACHE_DIR})"
                        ) from e
        return self._browser

    async def _render(self, url: str, wait_until: str) -> str:
        browser = await self._ensure_browser()
        page = await browser.new_page()  # type: ignore[attr-defined]
        try:
            await page.goto(url, wait_until=wait_until, timeout=_PAGE_TIMEOUT_MS)
            return await page.content()
        finally:
            await page.close()

    async def fetch(self, url: str) -> RawDoc:
        if not settings.ENABLE_CAMOUFOX:
            raise RuntimeError("Camoufox disabled by config")
        html = await self._render(url, wait_until="domcontentloaded")
        return RawDoc(
            url=url,
            status=200,
            html=html,
            fetched_at=dt.datetime.now(dt.UTC).isoformat(),
            fetcher="camoufox",
        )

    async def close(self) -> None:
        if self._browser is not None:
            await self._browser.stop()  # type: ignore[attr-defined]
            self._browser = None
