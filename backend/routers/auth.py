import hashlib
import logging
import os
import secrets
from datetime import datetime, timedelta
from typing import Optional

import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from auth import create_access_token, get_current_user, hash_password, verify_password
from database import get_db
from models import PasswordResetToken, User

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/auth", tags=["auth"])

RESET_TOKEN_TTL_HOURS = 1


def _hash_reset_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


async def _send_reset_email(to_email: str, reset_url: str) -> bool:
    """Send password reset link via Resend if RESEND_API_KEY is configured."""
    api_key = os.getenv("RESEND_API_KEY", "").strip()
    if not api_key:
        logger.warning(
            "Password reset requested for %s, but RESEND_API_KEY is not configured. "
            "No email was sent (token is never returned in API responses).",
            to_email,
        )
        return False

    from_email = os.getenv("RESEND_FROM_EMAIL", "AdPilot AI <no-reply@adpilot.app>")
    async with httpx.AsyncClient(timeout=15.0) as client:
        r = await client.post(
            "https://api.resend.com/emails",
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            json={
                "from": from_email,
                "to": [to_email],
                "subject": "Reset your AdPilot AI password",
                "html": (
                    f"<p>We received a request to reset your AdPilot AI password.</p>"
                    f'<p><a href="{reset_url}">Reset your password</a> (link expires in {RESET_TOKEN_TTL_HOURS} hour).</p>'
                    f"<p>If you did not request this, you can safely ignore this email.</p>"
                ),
            },
        )
        if r.status_code >= 400:
            logger.error("Failed to send password reset email via Resend (%s): %s", r.status_code, r.text[:200])
            return False
        return True


class RegisterRequest(BaseModel):
    email: str
    password: str
    full_name: Optional[str] = None


class LoginRequest(BaseModel):
    email: str
    password: str


class ForgotPasswordRequest(BaseModel):
    email: str


class ResetPasswordRequest(BaseModel):
    token: str
    new_password: str


@router.post("/register")
async def register(payload: RegisterRequest, db: AsyncSession = Depends(get_db)):
    if len(payload.password) < 8:
        raise HTTPException(status_code=400, detail="Password must be at least 8 characters")
    email = payload.email.strip().lower()
    result = await db.execute(select(User).where(User.email == email))
    if result.scalar_one_or_none():
        raise HTTPException(status_code=400, detail="Email already registered")
    user = User(
        email=email,
        hashed_password=hash_password(payload.password),
        full_name=payload.full_name,
    )
    db.add(user)
    await db.commit()
    await db.refresh(user)
    return {"token": create_access_token(user.id), "user": _user_dict(user)}


@router.post("/login")
async def login(payload: LoginRequest, db: AsyncSession = Depends(get_db)):
    email = payload.email.strip().lower()
    result = await db.execute(select(User).where(User.email == email))
    user = result.scalar_one_or_none()
    if not user or not verify_password(payload.password, user.hashed_password):
        raise HTTPException(status_code=401, detail="Invalid email or password")
    return {"token": create_access_token(user.id), "user": _user_dict(user)}


@router.get("/me")
async def me(current_user: User = Depends(get_current_user)):
    return _user_dict(current_user)


@router.post("/forgot-password")
async def forgot_password(payload: ForgotPasswordRequest, db: AsyncSession = Depends(get_db)):
    email = payload.email.strip().lower()
    generic_message = "If an account exists for that email, a password reset link has been sent."

    result = await db.execute(select(User).where(User.email == email))
    user = result.scalar_one_or_none()
    if not user:
        return {"message": generic_message}

    raw_token = secrets.token_urlsafe(32)
    token_row = PasswordResetToken(
        user_id=user.id,
        token_hash=_hash_reset_token(raw_token),
        expires_at=datetime.utcnow() + timedelta(hours=RESET_TOKEN_TTL_HOURS),
    )
    db.add(token_row)
    await db.commit()

    frontend_url = os.getenv("FRONTEND_URL", "http://localhost:5173").rstrip("/")
    reset_url = f"{frontend_url}/reset-password?token={raw_token}"
    await _send_reset_email(user.email, reset_url)

    # Security: never return the reset token in the API response.
    return {"message": generic_message}


@router.post("/reset-password")
async def reset_password(payload: ResetPasswordRequest, db: AsyncSession = Depends(get_db)):
    if len(payload.new_password) < 8:
        raise HTTPException(status_code=400, detail="Password must be at least 8 characters")

    token_hash = _hash_reset_token(payload.token)
    result = await db.execute(
        select(PasswordResetToken).where(PasswordResetToken.token_hash == token_hash)
    )
    entry = result.scalar_one_or_none()
    if not entry or entry.used_at is not None:
        raise HTTPException(status_code=400, detail="Invalid or expired reset token")
    if datetime.utcnow() > entry.expires_at:
        raise HTTPException(status_code=400, detail="Reset token has expired")

    user = await db.get(User, entry.user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    user.hashed_password = hash_password(payload.new_password)
    entry.used_at = datetime.utcnow()
    await db.commit()
    return {"message": "Password reset successfully. You can now log in."}


def _user_dict(u: User) -> dict:
    return {
        "id": u.id,
        "email": u.email,
        "full_name": u.full_name,
        "created_at": u.created_at.isoformat() if u.created_at else None,
    }
