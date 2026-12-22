import os
import secrets
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, Header, HTTPException
from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from auth import get_current_user
from database import get_db
from models import Campaign, PerformanceMetric, User
from services import GoogleAdsService, MetaAdsService
from utils import get_user_settings_dict, log_action, upsert_user_setting

router = APIRouter(prefix="/api/sync", tags=["sync"])

# Priority-ordered action types per conversion family.
# Meta's `actions` / `action_values` arrays frequently include overlapping keys for the
# exact same conversion (e.g. `omni_purchase`, `purchase`, and
# `offsite_conversion.fb_pixel_purchase` all reporting the same sale). Summing them all
# inflates conversions and ROAS 2–3x. Picking the first matching key in each family avoids
# double-counting while still capturing every goal type.
CONVERSION_FAMILIES: dict[str, tuple[str, ...]] = {
    "purchase": (
        "omni_purchase",
        "purchase",
        "offsite_conversion.fb_pixel_purchase",
    ),
    "lead": (
        "lead",
        "onsite_conversion.lead_grouped",
        "leadgen_grouped",
        "offsite_conversion.fb_pixel_lead",
    ),
    "complete_registration": ("complete_registration",),
    "contact": ("contact",),
    "schedule": ("schedule",),
    "find_location": ("find_location",),
    "initiate_checkout": ("initiate_checkout",),
}


def extract_meta_conversions(row: dict) -> tuple[int, float]:
    """Return deduplicated (conversions, revenue) from a Meta insights row."""
    actions_by_type: dict[str, float] = {}
    for action in row.get("actions") or []:
        atype = action.get("action_type")
        if atype:
            actions_by_type[atype] = float(action.get("value") or 0)

    values_by_type: dict[str, float] = {}
    for action in row.get("action_values") or []:
        atype = action.get("action_type")
        if atype:
            values_by_type[atype] = float(action.get("value") or 0)

    conversions = 0
    revenue = 0.0
    for candidates in CONVERSION_FAMILIES.values():
        for key in candidates:
            if key in actions_by_type and actions_by_type[key] > 0:
                conversions += int(actions_by_type[key])
                break
        for key in candidates:
            if key in values_by_type and values_by_type[key] > 0:
                revenue += values_by_type[key]
                break

    return conversions, round(revenue, 2)


async def _record_sync_status(
    db: AsyncSession,
    user_id: int,
    platform: str,
    status: str,
    error: Optional[str] = None,
) -> None:
    prefix = f"LAST_SYNC_{platform.upper()}"
    await upsert_user_setting(
        db, user_id, f"{prefix}_AT", datetime.utcnow().isoformat(), is_secret=False, commit=False
    )
    await upsert_user_setting(
        db, user_id, f"{prefix}_STATUS", status, is_secret=False, commit=False
    )
    await upsert_user_setting(
        db, user_id, f"{prefix}_ERROR", error or "", is_secret=False, commit=False
    )
    await db.commit()


@router.get("/status")
async def get_sync_status(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    settings = await get_user_settings_dict(db, current_user.id)
    meta_issued = settings.get("META_TOKEN_ISSUED_AT")
    meta_expiry_days = None
    if meta_issued:
        try:
            meta_expiry_days = max(60 - (datetime.utcnow() - datetime.fromisoformat(meta_issued)).days, 0)
        except Exception:
            meta_expiry_days = None

    return {
        "meta": {
            "last_sync_at": settings.get("LAST_SYNC_META_AT"),
            "status": settings.get("LAST_SYNC_META_STATUS") or "never",
            "error": settings.get("LAST_SYNC_META_ERROR") or None,
            "token_expires_in_days": meta_expiry_days,
        },
        "google": {
            "last_sync_at": settings.get("LAST_SYNC_GOOGLE_AT"),
            "status": settings.get("LAST_SYNC_GOOGLE_STATUS") or "never",
            "error": settings.get("LAST_SYNC_GOOGLE_ERROR") or None,
        },
    }


@router.post("/meta")
async def sync_meta(
    days: int = 30,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    settings = await get_user_settings_dict(db, current_user.id)
    svc = MetaAdsService(settings=settings)

    if not svc._is_configured():
        return {
            "ok": False,
            "configured": False,
            "error": "Meta Ads not connected. Go to Settings → Meta and connect your account.",
        }

    # 1. Pull campaigns
    campaigns_resp = await svc.get_campaigns()
    if campaigns_resp.get("error"):
        await _record_sync_status(db, current_user.id, "meta", "error", campaigns_resp["error"])
        return {"ok": False, "error": campaigns_resp["error"]}

    meta_campaigns = campaigns_resp.get("data", [])
    campaigns_synced = 0
    campaign_id_map = {}  # meta platform_id -> local Campaign.id

    for mc in meta_campaigns:
        pid = str(mc.get("id", ""))
        if not pid:
            continue

        existing = await db.execute(
            select(Campaign).where(
                Campaign.user_id == current_user.id,
                Campaign.platform_id == pid,
                Campaign.platform == "meta",
            )
        )
        local = existing.scalar_one_or_none()

        status_raw = (mc.get("status") or "PAUSED").upper()
        status = "active" if status_raw == "ACTIVE" else "paused" if status_raw == "PAUSED" else "ended"
        daily_budget = int(mc.get("daily_budget") or mc.get("lifetime_budget") or 0) / 100

        if local:
            local.name = mc.get("name", local.name)
            local.status = status
            local.daily_budget = daily_budget
            local.updated_at = datetime.utcnow()
        else:
            local = Campaign(
                user_id=current_user.id,
                platform="meta",
                platform_id=pid,
                name=mc.get("name", f"Meta Campaign {pid}"),
                objective=mc.get("objective", "LINK_CLICKS").lower().replace("_", " "),
                status=status,
                daily_budget=daily_budget,
                ad_account_id=str(svc.ad_account_id),
            )
            db.add(local)
            await db.flush()
            campaigns_synced += 1

        campaign_id_map[pid] = local.id

    await db.commit()

    # 2. Pull insights (daily breakdown for last N days)
    date_preset = f"last_{days}d"
    insights_resp = await svc.get_insights(
        campaign_ids=list(campaign_id_map.keys()),
        date_preset=date_preset,
    )
    if insights_resp.get("error"):
        await _record_sync_status(db, current_user.id, "meta", "warning", insights_resp["error"])
        return {
            "ok": True,
            "platform": "meta",
            "campaigns_synced": campaigns_synced,
            "metrics_upserted": 0,
            "warning": insights_resp["error"],
            "message": f"Synced {len(meta_campaigns)} Meta campaigns but insights failed: {insights_resp['error']}",
        }

    insight_rows = insights_resp.get("data", [])
    metrics_synced = 0

    for row in insight_rows:
        cid = str(row.get("campaign_id", ""))
        local_campaign_id = campaign_id_map.get(cid)
        if not local_campaign_id:
            continue

        day = row.get("date_start")
        if not day:
            continue

        impressions = int(row.get("impressions") or 0)
        clicks = int(row.get("clicks") or 0)
        spend = float(row.get("spend") or 0)
        conversions, revenue = extract_meta_conversions(row)

        existing_metric = await db.execute(
            select(PerformanceMetric).where(
                and_(
                    PerformanceMetric.user_id == current_user.id,
                    PerformanceMetric.campaign_id == local_campaign_id,
                    PerformanceMetric.date == day,
                )
            )
        )
        metric = existing_metric.scalar_one_or_none()

        ctr = round(clicks / impressions * 100, 4) if impressions else 0
        cpc = round(spend / clicks, 4) if clicks else 0
        roas = round(revenue / spend, 4) if spend else 0

        if metric:
            metric.impressions = impressions
            metric.clicks = clicks
            metric.spend = spend
            metric.conversions = conversions
            metric.revenue = revenue
            metric.ctr = ctr
            metric.cpc = cpc
            metric.roas = roas
            metric.platform = "meta"
        else:
            db.add(
                PerformanceMetric(
                    user_id=current_user.id,
                    campaign_id=local_campaign_id,
                    date=day,
                    impressions=impressions,
                    clicks=clicks,
                    conversions=conversions,
                    spend=spend,
                    revenue=revenue,
                    ctr=ctr,
                    cpc=cpc,
                    roas=roas,
                    platform="meta",
                )
            )
            metrics_synced += 1

    await db.commit()
    await _record_sync_status(db, current_user.id, "meta", "ok")

    return {
        "ok": True,
        "platform": "meta",
        "campaigns_synced": campaigns_synced,
        "metrics_upserted": len(insight_rows),
        "days": days,
        "message": f"Synced {len(meta_campaigns)} Meta campaigns and {len(insight_rows)} daily metric rows.",
    }


@router.post("/google")
async def sync_google(
    days: int = 30,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    settings = await get_user_settings_dict(db, current_user.id)

    # Fall back to .env for Google keys if not in DB
    for key in [
        "GOOGLE_ADS_DEVELOPER_TOKEN",
        "GOOGLE_ADS_CLIENT_ID",
        "GOOGLE_ADS_CLIENT_SECRET",
        "GOOGLE_ADS_REFRESH_TOKEN",
        "GOOGLE_ADS_CUSTOMER_ID",
    ]:
        if not settings.get(key):
            env_val = os.getenv(key)
            if env_val:
                settings[key] = env_val

    svc = GoogleAdsService(settings=settings)

    if not svc._is_configured():
        return {
            "ok": False,
            "configured": False,
            "error": "Google Ads not configured. Check your credentials in Settings.",
        }

    if days <= 7:
        date_range = "LAST_7_DAYS"
    elif days <= 30:
        date_range = "LAST_30_DAYS"
    else:
        date_range = "LAST_90_DAYS"

    # 1. Pull campaigns
    campaigns_resp = await svc.get_campaigns()
    if campaigns_resp.get("error"):
        await _record_sync_status(db, current_user.id, "google", "error", campaigns_resp["error"])
        return {"ok": False, "error": campaigns_resp["error"]}

    google_campaigns = campaigns_resp.get("data", [])
    campaigns_synced = 0
    campaign_resource_map = {}

    for gc in google_campaigns:
        campaign = gc.get("campaign", {})
        gid = str(campaign.get("id", ""))
        if not gid:
            continue

        existing = await db.execute(
            select(Campaign).where(
                Campaign.user_id == current_user.id,
                Campaign.platform_id == gid,
                Campaign.platform == "google",
            )
        )
        local = existing.scalar_one_or_none()

        g_status = (campaign.get("status") or "PAUSED").upper()
        status = "active" if g_status == "ENABLED" else "paused" if g_status == "PAUSED" else "ended"
        budget = gc.get("campaignBudget", {})
        daily_budget = int(budget.get("amountMicros") or 0) / 1_000_000

        channel = campaign.get("advertisingChannelType", "SEARCH").lower()
        objective = "traffic" if channel == "search" else "awareness" if channel == "display" else "traffic"

        if local:
            local.name = campaign.get("name", local.name)
            local.status = status
            local.daily_budget = daily_budget or local.daily_budget
            local.updated_at = datetime.utcnow()
        else:
            local = Campaign(
                user_id=current_user.id,
                platform="google",
                platform_id=gid,
                name=campaign.get("name", f"Google Campaign {gid}"),
                objective=objective,
                status=status,
                daily_budget=daily_budget,
                ad_account_id=str(svc.customer_id),
            )
            db.add(local)
            await db.flush()
            campaigns_synced += 1

        campaign_resource_map[gid] = local.id

    await db.commit()

    # 2. Pull metrics
    metrics_resp = await svc.get_campaign_metrics(date_range=date_range)
    if metrics_resp.get("error"):
        await _record_sync_status(db, current_user.id, "google", "warning", metrics_resp["error"])
        return {
            "ok": True,
            "platform": "google",
            "campaigns_synced": campaigns_synced,
            "metrics_upserted": 0,
            "warning": metrics_resp["error"],
            "message": f"Synced {len(google_campaigns)} campaigns but metrics failed: {metrics_resp['error']}",
        }

    metric_rows = metrics_resp.get("data", [])
    metrics_synced = 0

    for row in metric_rows:
        campaign = row.get("campaign", {})
        gid = str(campaign.get("id", ""))
        local_campaign_id = campaign_resource_map.get(gid)
        if not local_campaign_id:
            continue

        segments = row.get("segments", {})
        day = segments.get("date")
        if not day:
            continue

        m = row.get("metrics", {})
        impressions = int(m.get("impressions") or 0)
        clicks = int(m.get("clicks") or 0)
        cost_micros = int(m.get("costMicros") or 0)
        spend = round(cost_micros / 1_000_000, 4)
        conversions_primary = float(m.get("conversions") or 0)
        conversions_all = float(m.get("allConversions") or 0)
        phone_calls = float(m.get("phoneCalls") or 0)
        conversions = conversions_all if conversions_all > 0 else conversions_primary
        if conversions == 0 and phone_calls > 0:
            conversions = phone_calls
        revenue = float(m.get("allConversionsValue") or 0)

        ctr = round(clicks / impressions * 100, 4) if impressions else 0
        cpc = round(spend / clicks, 4) if clicks else 0
        roas = round(revenue / spend, 4) if spend else 0

        existing_metric = await db.execute(
            select(PerformanceMetric).where(
                and_(
                    PerformanceMetric.user_id == current_user.id,
                    PerformanceMetric.campaign_id == local_campaign_id,
                    PerformanceMetric.date == day,
                )
            )
        )
        metric = existing_metric.scalar_one_or_none()

        if metric:
            metric.impressions = impressions
            metric.clicks = clicks
            metric.spend = spend
            metric.conversions = int(conversions)
            metric.revenue = revenue
            metric.ctr = ctr
            metric.cpc = cpc
            metric.roas = roas
            metric.platform = "google"
        else:
            db.add(
                PerformanceMetric(
                    user_id=current_user.id,
                    campaign_id=local_campaign_id,
                    date=day,
                    impressions=impressions,
                    clicks=clicks,
                    conversions=int(conversions),
                    spend=spend,
                    revenue=revenue,
                    ctr=ctr,
                    cpc=cpc,
                    roas=roas,
                    platform="google",
                )
            )
            metrics_synced += 1

    await db.commit()
    await _record_sync_status(db, current_user.id, "google", "ok")

    return {
        "ok": True,
        "platform": "google",
        "campaigns_synced": campaigns_synced,
        "metrics_upserted": len(metric_rows),
        "days": days,
        "message": f"Synced {len(google_campaigns)} Google campaigns and {len(metric_rows)} daily metric rows.",
    }


@router.post("/all")
async def sync_all(
    days: int = 30,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    meta_result = await sync_meta(days=days, current_user=current_user, db=db)
    google_result = await sync_google(days=days, current_user=current_user, db=db)
    return {
        "ok": True,
        "meta": meta_result,
        "google": google_result,
    }


@router.post("/scheduled")
async def sync_scheduled(
    days: int = 7,
    x_cron_secret: Optional[str] = Header(default=None, alias="X-Cron-Secret"),
    db: AsyncSession = Depends(get_db),
):
    """Sync all active users' connected accounts. Intended for a daily cron job."""
    configured_secret = os.getenv("CRON_SECRET", "").strip()
    if not configured_secret:
        raise HTTPException(
            status_code=503,
            detail="CRON_SECRET is not configured on this server.",
        )
    if not x_cron_secret or not secrets.compare_digest(x_cron_secret, configured_secret):
        raise HTTPException(status_code=401, detail="Invalid cron secret")

    result = await db.execute(select(User).where(User.is_active == True))  # noqa: E712
    users = result.scalars().all()
    summary = []

    for user in users:
        entry = {"user_id": user.id}
        try:
            meta_res = await sync_meta(days=days, current_user=user, db=db)
            entry["meta"] = "ok" if meta_res.get("ok") else meta_res.get("error", "skipped")
        except Exception as e:
            entry["meta"] = f"error: {e}"
            await _record_sync_status(db, user.id, "meta", "error", str(e))
        try:
            google_res = await sync_google(days=days, current_user=user, db=db)
            entry["google"] = "ok" if google_res.get("ok") else google_res.get("error", "skipped")
        except Exception as e:
            entry["google"] = f"error: {e}"
            await _record_sync_status(db, user.id, "google", "error", str(e))
        await log_action(
            db,
            user.id,
            source="sync",
            action="scheduled_sync",
            status="success",
            details={"days": days, "meta": entry["meta"], "google": entry["google"]},
            commit=True,
        )
        summary.append(entry)

    return {"ok": True, "users_processed": len(summary), "results": summary}
