from typing import Optional
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select

from models import AppSetting, ActionLog
from crypto import encrypt_secret, decrypt_secret


async def get_user_settings_dict(db: AsyncSession, user_id: int) -> dict:
    """Return all non-empty settings for a user, transparently decrypting secrets."""
    result = await db.execute(select(AppSetting).where(AppSetting.user_id == user_id))
    out = {}
    for s in result.scalars().all():
        if not s.value:
            continue
        val = decrypt_secret(s.value) if s.is_secret else s.value
        if val:
            out[s.key] = val
    return out


async def upsert_user_setting(
    db: AsyncSession,
    user_id: int,
    key: str,
    value: str,
    *,
    is_secret: bool = True,
    commit: bool = False,
) -> AppSetting:
    """Create or update an AppSetting, encrypting values when is_secret=True."""
    stored = encrypt_secret(value) if is_secret else value
    result = await db.execute(
        select(AppSetting).where(AppSetting.user_id == user_id, AppSetting.key == key)
    )
    existing = result.scalar_one_or_none()
    if existing:
        existing.value = stored
        existing.is_secret = is_secret
        row = existing
    else:
        row = AppSetting(user_id=user_id, key=key, value=stored, is_secret=is_secret)
        db.add(row)
    if commit:
        await db.commit()
    return row


async def delete_user_settings(
    db: AsyncSession,
    user_id: int,
    keys: list[str],
    *,
    commit: bool = True,
) -> None:
    for key in keys:
        result = await db.execute(
            select(AppSetting).where(AppSetting.user_id == user_id, AppSetting.key == key)
        )
        setting = result.scalar_one_or_none()
        if setting:
            await db.delete(setting)
    if commit:
        await db.commit()


async def log_action(
    db: AsyncSession,
    user_id: int,
    source: str,
    action: str,
    *,
    status: str = "success",
    campaign_id: Optional[int] = None,
    details: Optional[dict] = None,
    commit: bool = False,
) -> ActionLog:
    entry = ActionLog(
        user_id=user_id,
        campaign_id=campaign_id,
        source=source,
        action=action,
        status=status,
        details=details or {},
    )
    db.add(entry)
    if commit:
        await db.commit()
    return entry
