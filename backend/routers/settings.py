from datetime import datetime
from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from pydantic import BaseModel
from typing import Optional
import os

from database import get_db
from models import AppSetting, User
from services import MetaAdsService, GoogleAdsService, AnthropicService, ImageGenService, VideoGenService
from auth import get_current_user
from utils import get_user_settings_dict, upsert_user_setting

router = APIRouter(prefix="/api/settings", tags=["settings"])

SECRET_KEYS = [
    "META_APP_ID",
    "META_APP_SECRET",
    "META_PAGE_ID",
    "GOOGLE_ADS_DEVELOPER_TOKEN",
    "GOOGLE_ADS_CLIENT_ID",
    "GOOGLE_ADS_CLIENT_SECRET",
    "GOOGLE_ADS_REFRESH_TOKEN",
    "GOOGLE_ADS_LOGIN_CUSTOMER_ID",
    "GOOGLE_ADS_CUSTOMER_ID",
    "ANTHROPIC_API_KEY",
    "OPENAI_API_KEY",
    "RUNWAY_API_KEY",
]


class SettingsPayload(BaseModel):
    META_APP_ID: Optional[str] = None
    META_APP_SECRET: Optional[str] = None
    META_PAGE_ID: Optional[str] = None
    GOOGLE_ADS_DEVELOPER_TOKEN: Optional[str] = None
    GOOGLE_ADS_CLIENT_ID: Optional[str] = None
    GOOGLE_ADS_CLIENT_SECRET: Optional[str] = None
    GOOGLE_ADS_REFRESH_TOKEN: Optional[str] = None
    GOOGLE_ADS_LOGIN_CUSTOMER_ID: Optional[str] = None
    GOOGLE_ADS_CUSTOMER_ID: Optional[str] = None
    ANTHROPIC_API_KEY: Optional[str] = None
    OPENAI_API_KEY: Optional[str] = None
    RUNWAY_API_KEY: Optional[str] = None


@router.get("")
async def get_settings(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    db_settings = await get_user_settings_dict(db, current_user.id)

    response = {}
    for key in SECRET_KEYS:
        val = db_settings.get(key)
        response[key] = _mask(val) if val else None

    return {"settings": response, "configured": _check_configured(db_settings)}


@router.post("")
async def save_settings(
    payload: SettingsPayload,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    data = payload.model_dump(exclude_none=True)

    for key, value in data.items():
        if not value or value.startswith("***") or "***" in value:
            continue
        await upsert_user_setting(db, current_user.id, key, value, is_secret=True, commit=False)

    await db.commit()
    return {"ok": True, "message": "Settings saved successfully"}


def _meta_token_expiry_days(settings: dict) -> Optional[int]:
    issued_at = settings.get("META_TOKEN_ISSUED_AT")
    if not issued_at:
        return None
    try:
        dt = datetime.fromisoformat(issued_at)
        remaining = 60 - (datetime.utcnow() - dt).days
        return max(remaining, 0)
    except Exception:
        return None


@router.get("/status")
async def get_connection_status(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    settings = await get_user_settings_dict(db, current_user.id)

    # Fall back to .env for any missing keys so status reflects reality
    for key in [
        "GOOGLE_ADS_DEVELOPER_TOKEN", "GOOGLE_ADS_CLIENT_ID", "GOOGLE_ADS_CLIENT_SECRET",
        "GOOGLE_ADS_REFRESH_TOKEN", "GOOGLE_ADS_CUSTOMER_ID",
        "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "RUNWAY_API_KEY",
    ]:
        if not settings.get(key):
            env_val = os.getenv(key)
            if env_val:
                settings[key] = env_val

    statuses = {}

    meta_svc = MetaAdsService(settings=settings)
    selected_name = settings.get("META_SELECTED_ACCOUNT_NAME")
    expiry_days = _meta_token_expiry_days(settings)
    if meta_svc._is_configured():
        try:
            info = await meta_svc.get_ad_account_info()
            account_label = selected_name or (info.get("name") if info else "Connected")
            statuses["meta"] = {
                "connected": True,
                "account": account_label,
                "token_expires_in_days": expiry_days,
                "currency": info.get("currency") if info else settings.get("META_CURRENCY"),
            }
        except Exception as e:
            statuses["meta"] = {"connected": False, "error": str(e)}
    elif settings.get("META_ACCESS_TOKEN"):
        statuses["meta"] = {
            "connected": True,
            "account": selected_name or "Connected — select an account",
            "token_expires_in_days": expiry_days,
        }
    else:
        statuses["meta"] = {"connected": False, "error": "Not connected"}

    google_svc = GoogleAdsService(settings=settings)
    if google_svc._is_configured():
        statuses["google"] = {"connected": True, "account": f"Customer ID: {google_svc.customer_id}"}
    else:
        statuses["google"] = {"connected": False, "error": "API keys not configured"}

    statuses["anthropic"] = {"connected": AnthropicService(settings=settings)._is_configured()}
    statuses["openai"] = {"connected": ImageGenService(settings=settings)._is_configured()}
    statuses["runway"] = {"connected": VideoGenService(settings=settings)._is_configured()}

    return {"services": statuses}


@router.get("/google/accounts")
async def list_google_accounts(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    settings = await get_user_settings_dict(db, current_user.id)
    for key in [
        "GOOGLE_ADS_DEVELOPER_TOKEN", "GOOGLE_ADS_CLIENT_ID", "GOOGLE_ADS_CLIENT_SECRET",
        "GOOGLE_ADS_REFRESH_TOKEN", "GOOGLE_ADS_CUSTOMER_ID", "GOOGLE_ADS_LOGIN_CUSTOMER_ID",
    ]:
        if not settings.get(key):
            env_val = os.getenv(key)
            if env_val:
                settings[key] = env_val
    svc = GoogleAdsService(settings=settings)
    return await svc.list_accessible_customers()


@router.post("/google/select-account")
async def select_google_account(
    payload: dict,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    customer_id = payload.get("customer_id", "").strip()
    if not customer_id:
        from fastapi import HTTPException
        raise HTTPException(status_code=400, detail="customer_id required")
    await upsert_user_setting(db, current_user.id, "GOOGLE_ADS_CUSTOMER_ID", customer_id, is_secret=True, commit=True)
    return {"ok": True, "selected": customer_id}


def _mask(value: str) -> str:
    if len(value) <= 8:
        return "***"
    return value[:4] + "***" + value[-4:]


def _check_configured(settings: dict) -> dict:
    return {
        "meta": bool(settings.get("META_ACCESS_TOKEN")),
        "google": bool(settings.get("GOOGLE_ADS_REFRESH_TOKEN") or os.getenv("GOOGLE_ADS_REFRESH_TOKEN")),
        "anthropic": bool(settings.get("ANTHROPIC_API_KEY") or os.getenv("ANTHROPIC_API_KEY")),
        "openai": bool(settings.get("OPENAI_API_KEY") or os.getenv("OPENAI_API_KEY")),
        "runway": bool(settings.get("RUNWAY_API_KEY") or os.getenv("RUNWAY_API_KEY")),
    }
