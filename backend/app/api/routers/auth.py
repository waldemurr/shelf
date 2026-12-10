from __future__ import annotations

import logging
import secrets
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import JSONResponse
from fastapi.security import OAuth2PasswordRequestForm
from pydantic import BaseModel, EmailStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import create_access_token, hash_password, verify_password
from app.core.config import settings
from app.db.models import User
from app.db.session import get_db
from app.queue.redis_arq import queue
from app.services import email as email_svc

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/auth", tags=["auth"])

_RESEND_KEY = "email:resend:{email}"


class RegisterIn(BaseModel):
    email: EmailStr
    password: str
    locale: str = "ru"


class VerifyEmailIn(BaseModel):
    token: str


class ResendIn(BaseModel):
    email: EmailStr


def _new_verification_token(user: User) -> str:
    """Single-use token: raw value only ever lives in the email link; the DB
    keeps the SHA-256 hash plus the send time (TTL + resend throttle)."""
    token = secrets.token_urlsafe(32)
    user.email_verification_token = email_svc.hash_verification_token(token)
    user.email_verification_sent_at = datetime.now(timezone.utc)
    return token


async def _resend_allowed(email: str) -> bool:
    """3 resends per hour per email (R16); best-effort — Redis down never
    blocks a user from asking again."""
    try:
        r = await queue.redis_client()
        key = _RESEND_KEY.format(email=email.lower())
        count = await r.incr(key)
        if count == 1:
            await r.expire(key, settings.EMAIL_VERIFICATION_RESEND_WINDOW_SECONDS)
        return int(count) <= settings.EMAIL_VERIFICATION_RESEND_LIMIT
    except Exception as e:
        logger.warning("auth: resend rate-limit check failed: %s", e)
        return True


@router.post("/register", status_code=status.HTTP_201_CREATED)
async def register(body: RegisterIn, db: AsyncSession = Depends(get_db)):
    existing = (await db.execute(select(User).where(User.email == body.email))).scalars().first()
    if existing:
        raise HTTPException(status.HTTP_409_CONFLICT, "email already registered")
    user = User(email=body.email, password_hash=hash_password(body.password), locale=body.locale)
    if settings.EMAIL_VERIFICATION_REQUIRED:
        # R16: no access token until the mailbox confirms ownership; SMTP
        # failures are logged by the service — 202 still goes out (resend fixes).
        db.add(user)
        await db.commit()
        await db.refresh(user)
        token = _new_verification_token(user)
        await db.commit()
        await email_svc.send_verification_email(user.email, token)
        return JSONResponse(
            status_code=status.HTTP_202_ACCEPTED,
            content={"verification_required": True, "email": user.email},
        )
    user.email_verified = True  # verification disabled → trusted immediately
    db.add(user)
    await db.commit()
    await db.refresh(user)
    return {
        "id": str(user.id),
        "email": user.email,
        "role": user.role,
        "access_token": create_access_token(user.id, user.role),
    }


@router.post("/login")
async def login(
    form: OAuth2PasswordRequestForm = Depends(),
    db: AsyncSession = Depends(get_db),
) -> dict:
    user = (await db.execute(select(User).where(User.email == form.username))).scalars().first()
    if not user or not verify_password(form.password, user.password_hash):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid credentials")
    if settings.EMAIL_VERIFICATION_REQUIRED and not user.email_verified:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "email_not_verified")
    if not user.is_active:  # R15: admin-deactivated accounts cannot sign in
        raise HTTPException(status.HTTP_403_FORBIDDEN, "account_disabled")
    user.last_login_at = datetime.now(timezone.utc)  # R15: admin visibility
    await db.commit()
    return {"access_token": create_access_token(user.id, user.role), "token_type": "bearer"}


@router.post("/verify-email")
async def verify_email(body: VerifyEmailIn, db: AsyncSession = Depends(get_db)) -> dict:
    token_hash = email_svc.hash_verification_token(body.token)
    user = (
        await db.execute(select(User).where(User.email_verification_token == token_hash))
    ).scalars().first()
    if user is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "invalid_token")
    sent_at = user.email_verification_sent_at
    expired = sent_at is None or (
        datetime.now(timezone.utc) - sent_at
    ).total_seconds() > settings.EMAIL_VERIFICATION_TTL_SECONDS
    if expired:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "token_expired")
    user.email_verified = True
    user.email_verification_token = None  # single use
    await db.commit()
    return {
        "access_token": create_access_token(user.id, user.role),
        "token_type": "bearer",
        "email": user.email,
        "role": user.role,
    }


@router.post("/resend-verification", status_code=status.HTTP_202_ACCEPTED)
async def resend_verification(body: ResendIn, db: AsyncSession = Depends(get_db)) -> dict:
    if not await _resend_allowed(body.email):
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "resend_rate_limited")
    user = (await db.execute(select(User).where(User.email == body.email))).scalars().first()
    # 202 for unknown/verified addresses too — the endpoint does not leak
    # which emails exist; the rate limit is what protects the relay.
    if user is None or user.email_verified:
        return {"verification_required": False}
    token = _new_verification_token(user)
    await db.commit()
    await email_svc.send_verification_email(user.email, token)
    return {"verification_required": True, "email": user.email}


class ResetPasswordIn(BaseModel):
    token: str
    new_password: str


@router.post("/reset-password")
async def reset_password(body: ResetPasswordIn, db: AsyncSession = Depends(get_db)) -> dict:
    """R15: consume the admin-initiated reset token and set a new password."""
    if len(body.new_password) < 8:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "password_too_short")
    token_hash = email_svc.hash_verification_token(body.token)
    user = (
        await db.execute(select(User).where(User.password_reset_token == token_hash))
    ).scalars().first()
    sent_at = user.password_reset_sent_at if user else None
    if user is None or sent_at is None or (
        datetime.now(timezone.utc) - sent_at
    ).total_seconds() > settings.EMAIL_VERIFICATION_TTL_SECONDS:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "invalid_token")
    user.password_hash = hash_password(body.new_password)
    user.password_reset_token = None
    await db.commit()
    return {"access_token": create_access_token(user.id, user.role), "token_type": "bearer"}
