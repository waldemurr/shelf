"""R16: outbound email via any SMTP provider (Mailtrap in dev/staging).

Contract:
  - `send_email` raises on failure — callers decide what "never crash
    registration" means for their flow (the auth router logs and continues);
  - `send_verification_email` is the registration path wrapper: it never
    raises, returns True when the message was handed to the SMTP server.

Both plain-text and minimal HTML bodies are sent (multipart/alternative);
no tracking pixels, no remote images — this product delivers text.
"""
from __future__ import annotations

import logging
from email.message import EmailMessage
from hashlib import sha256
from urllib.parse import quote

import aiosmtplib

from app.core.config import settings

logger = logging.getLogger(__name__)

VERIFICATION_SUBJECT = "ShelfSense: подтвердите email"
VERIFICATION_TTL_HOURS = settings.EMAIL_VERIFICATION_TTL_SECONDS // 3600


class EmailNotConfiguredError(RuntimeError):
    """SMTP_HOST is empty — sending is disabled on this stack."""


def hash_verification_token(token: str) -> str:
    """Tokens are stored hashed: a leaked DB dump cannot verify anyone."""
    return sha256(token.encode("utf-8")).hexdigest()


def verification_link(token: str) -> str:
    return f"{settings.FRONTEND_URL.rstrip('/')}/verify-email?token={quote(token)}"


def _message(to: str, subject: str, text: str, html: str) -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = settings.SMTP_FROM
    msg["To"] = to
    msg["Subject"] = subject
    msg.set_content(text)
    msg.add_alternative(html, subtype="html")
    return msg


async def send_email(to: str, subject: str, text: str, html: str) -> None:
    if not settings.SMTP_HOST:
        raise EmailNotConfiguredError("SMTP_HOST is not configured; email disabled")
    await aiosmtplib.send(
        _message(to, subject, text, html),
        hostname=settings.SMTP_HOST,
        port=settings.SMTP_PORT,
        username=settings.SMTP_USER or None,
        password=settings.SMTP_PASSWORD or None,
        start_tls=settings.SMTP_TLS,
        timeout=15,
    )


def _verification_bodies(link: str, ttl_hours: int) -> tuple[str, str]:
    text = (
        "Подтвердите email, чтобы войти в ShelfSense.\n\n"
        f"{link}\n\n"
        f"Ссылка действует {ttl_hours} ч. и срабатывает один раз.\n"
        "Если вы не регистрировались — просто проигнорируйте письмо."
    )
    # minimal inline HTML: one styled button, no remote content
    html = (
        '<div style="font-family:Arial,Helvetica,sans-serif;max-width:520px">'
        "<h2>Подтвердите email</h2>"
        "<p>Подтвердите email, чтобы войти в ShelfSense. "
        f"Ссылка действует {ttl_hours} ч. и срабатывает один раз.</p>"
        f'<p><a href="{link}" '
        'style="display:inline-block;padding:10px 18px;background:#0284c7;'
        'color:#ffffff;border-radius:8px;text-decoration:none">'
        "Подтвердить email</a></p>"
        f'<p style="color:#64748b;font-size:12px">{link}</p>'
        "</div>"
    )
    return text, html


async def send_verification_email(to: str, token: str) -> bool:
    """Best-effort send of the registration verification email.

    Returns False (and logs) when SMTP is misconfigured/unreachable — the
    user still gets a 202 and can press "Resend"; a broken mail relay must
    not take down sign-up.
    """
    link = verification_link(token)
    text, html = _verification_bodies(link, VERIFICATION_TTL_HOURS)
    try:
        await send_email(to, VERIFICATION_SUBJECT, text, html)
    except Exception as e:
        logger.error("email: verification send to %s failed: %s", to, e)
        return False
    logger.info("email: verification sent to=%s subject=%r", to, VERIFICATION_SUBJECT)
    return True


PASSWORD_RESET_SUBJECT = "ShelfSense: сброс пароля"


def _reset_bodies(link: str, ttl_hours: int) -> tuple[str, str]:
    text = (
        "Был запрошен сброс пароля для вашего аккаунта ShelfSense.\n\n"
        f"{link}\n\n"
        f"Ссылка действует {ttl_hours} ч. и срабатывает один раз.\n"
        "Если вы не запрашивали сброс — просто проигнорируйте письмо."
    )
    html = (
        '<div style="font-family:Arial,Helvetica,sans-serif;max-width:520px">'
        "<h2>Сброс пароля</h2>"
        f"<p>Ссылка для сброса пароля (действует {ttl_hours} ч., один раз):</p>"
        f'<p><a href="{link}" '
        'style="display:inline-block;padding:10px 18px;background:#0284c7;'
        'color:#ffffff;border-radius:8px;text-decoration:none">'
        "Задать новый пароль</a></p>"
        f'<p style="color:#64748b;font-size:12px">{link}</p>'
        "</div>"
    )
    return text, html


async def send_password_reset_email(to: str, token: str) -> bool:
    """Best-effort admin-initiated password reset (R15) — same contract as the
    verification email: log failures, never raise."""
    link = f"{settings.FRONTEND_URL.rstrip('/')}/reset-password?token={quote(token)}"
    text, html = _reset_bodies(link, VERIFICATION_TTL_HOURS)
    try:
        await send_email(to, PASSWORD_RESET_SUBJECT, text, html)
    except Exception as e:
        logger.error("email: password reset send to %s failed: %s", to, e)
        return False
    logger.info("email: password reset sent to=%s subject=%r", to, PASSWORD_RESET_SUBJECT)
    return True
