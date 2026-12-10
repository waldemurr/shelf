"""Grant a role to a user (ops bootstrap: manager for R3 offers, admin for
the R15 admin panel). Ops-managed accounts are marked verified (R16).

Usage: python -m app.scripts.promote <email> [manager|admin]
"""
from __future__ import annotations

import asyncio
import sys

from sqlalchemy import select

from app.db.models import User
from app.db.session import SessionLocal


async def promote(email: str, role: str = "manager") -> None:
    if role not in ("manager", "admin"):
        print(f"unsupported role: {role}")
        sys.exit(2)
    async with SessionLocal() as db:
        user = (await db.execute(select(User).where(User.email == email))).scalars().first()
        if user is None:
            print(f"user not found: {email}")
            sys.exit(1)
        user.role = role
        # ops-managed accounts bypass mailbox verification (R16)
        user.email_verified = True
        await db.commit()
        print(f"{email} is now {role}")


if __name__ == "__main__":
    if len(sys.argv) not in (2, 3):
        print(__doc__)
        sys.exit(2)
    asyncio.run(promote(sys.argv[1], sys.argv[2] if len(sys.argv) == 3 else "manager"))
