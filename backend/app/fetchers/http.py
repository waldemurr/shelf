from __future__ import annotations

import datetime as dt

import httpx

from app.core.config import settings

from .base import RawDoc


class HttpFetcher:
    def __init__(self, timeout: float = 20.0) -> None:
        self._client = httpx.AsyncClient(
            timeout=timeout,
            headers={"User-Agent": settings.USER_AGENT, "Accept-Language": "ru,en;q=0.8"},
            follow_redirects=True,
        )

    async def fetch(self, url: str) -> RawDoc:
        r = await self._client.get(url)
        return RawDoc(
            url=str(r.url),
            status=r.status_code,
            html=r.text,
            fetched_at=dt.datetime.utcnow().isoformat(),
            fetcher="http",
        )
