"""Grant the manager role to a user (ops bootstrap for R3 offers).

Usage: python -m app.scripts.promote manager@example.com
"""
from __future__ import annotations

import asyncio
import sys

from sqlalchemy import select

from app.db.models import User
from app.db.session import SessionLocal


async def promote(email: str) -> None:
    async with SessionLocal() as db:
        user = (await db.execute(select(User).where(User.email == email))).scalars().first()
        if user is None:
            print(f"user not found: {email}")
            sys.exit(1)
        user.role = "manager"
        # ops-managed accounts bypass mailbox verification (R16)
        user.email_verified = True
        await db.commit()
        print(f"{email} is now a manager")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print(__doc__)
        sys.exit(2)
    asyncio.run(promote(sys.argv[1]))
