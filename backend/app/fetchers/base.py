from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


@dataclass
class RawDoc:
    url: str
    status: int
    html: str
    fetched_at: str
    fetcher: str


class Fetcher(Protocol):
    async def fetch(self, url: str) -> RawDoc: ...
