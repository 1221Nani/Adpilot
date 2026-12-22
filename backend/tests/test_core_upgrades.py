"""Unit tests for security hardening, Meta conversion deduplication, live mutations,
scheduled sync auth, and audit negative keywords."""

import asyncio
import os
import sys
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from cryptography.fernet import Fernet
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

# Ensure backend package root is importable
BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

# Set test secret before importing modules
os.environ.setdefault("SECRET_KEY", "test-secret-key-for-unit-tests-only")
os.environ["DATABASE_URL"] = "sqlite+aiosqlite:///:memory:"

import crypto  # noqa: E402
import main as app_main  # noqa: E402
from database import Base  # noqa: E402
from models import ActionLog, AppSetting, Campaign, OptimizerRecommendation, PasswordResetToken, User  # noqa: E402
from routers import ai_chat, audit, auth as auth_router, optimizer, sync  # noqa: E402
from utils import get_user_settings_dict, upsert_user_setting  # noqa: E402


async def _make_session():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    return engine, session_factory


# ---------------------------------------------------------------------------
# 1. Secret Encryption
# ---------------------------------------------------------------------------

def test_encrypt_decrypt_roundtrip(monkeypatch):
    key = Fernet.generate_key().decode("utf-8")
    monkeypatch.setenv("SETTINGS_ENCRYPTION_KEY", key)

    raw = "sk-ant-api03-super-secret-value"
    encrypted = crypto.encrypt_secret(raw)
    assert encrypted is not None
    assert encrypted != raw
    assert crypto.is_encrypted(encrypted)
    # Double-encrypting must be idempotent
    assert crypto.encrypt_secret(encrypted) == encrypted
    assert crypto.decrypt_secret(encrypted) == raw


def test_decrypt_legacy_plaintext_passes_through():
    assert crypto.decrypt_secret("legacy-plain-token") == "legacy-plain-token"
    assert crypto.decrypt_secret("") == ""
    assert crypto.decrypt_secret(None) is None


def test_settings_helpers_encrypt_in_db_and_decrypt_on_read(monkeypatch):
    monkeypatch.setenv("SETTINGS_ENCRYPTION_KEY", Fernet.generate_key().decode("utf-8"))

    async def _run():
        engine, factory = await _make_session()
        async with factory() as db:
            user = User(email="sec@example.com", hashed_password="x")
            db.add(user)
            await db.commit()
            await db.refresh(user)

            await upsert_user_setting(db, user.id, "META_ACCESS_TOKEN", "EAAG-live-token", is_secret=True, commit=True)
            await upsert_user_setting(db, user.id, "LAST_SYNC_META_STATUS", "ok", is_secret=False, commit=True)

            # Raw DB row must be encrypted for secrets and plain for non-secrets
            rows = (await db.execute(select(AppSetting).where(AppSetting.user_id == user.id))).scalars().all()
            raw_map = {r.key: r.value for r in rows}
            assert crypto.is_encrypted(raw_map["META_ACCESS_TOKEN"])
            assert "EAAG-live-token" not in raw_map["META_ACCESS_TOKEN"]
            assert raw_map["LAST_SYNC_META_STATUS"] == "ok"

            # Reader transparently decrypts
            settings = await get_user_settings_dict(db, user.id)
            assert settings["META_ACCESS_TOKEN"] == "EAAG-live-token"
            assert settings["LAST_SYNC_META_STATUS"] == "ok"
        await engine.dispose()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 2. CORS Configuration
# ---------------------------------------------------------------------------

def test_cors_origins_never_wildcard(monkeypatch):
    monkeypatch.setenv("ALLOWED_ORIGINS", "https://app.example.com, https://admin.example.com/, *")
    origins = app_main.get_allowed_origins()
    assert origins == ["https://app.example.com", "https://admin.example.com"]
    assert "*" not in origins


def test_cors_defaults_include_frontend_url_origin(monkeypatch):
    monkeypatch.delenv("ALLOWED_ORIGINS", raising=False)
    monkeypatch.setenv("FRONTEND_URL", "https://custom.example.org/Adpilot")
    origins = app_main.get_allowed_origins()
    assert "https://adpilotai.online" in origins
    assert "https://www.adpilotai.online" in origins
    assert "https://custom.example.org" in origins
    assert "https://1221nani.github.io" in origins


# ---------------------------------------------------------------------------
# 3. Password Reset Hardening
# ---------------------------------------------------------------------------

def test_forgot_password_never_leaks_token_and_hashes_in_db():
    async def _run():
        engine, factory = await _make_session()
        async with factory() as db:
            user = User(email="alice@example.com", hashed_password="old")
            db.add(user)
            await db.commit()

            captured = {}

            async def fake_send(to_email, reset_url):
                captured["to"] = to_email
                captured["url"] = reset_url
                return True

            with patch.object(auth_router, "_send_reset_email", side_effect=fake_send):
                resp = await auth_router.forgot_password(
                    auth_router.ForgotPasswordRequest(email="alice@example.com"),
                    db=db,
                )

            assert "reset_token" not in resp
            assert captured["to"] == "alice@example.com"
            raw_token = captured["url"].split("token=")[1]

            # DB stores SHA-256 hash, never raw token
            row = (await db.execute(select(PasswordResetToken))).scalar_one()
            assert row.token_hash != raw_token
            assert row.token_hash == auth_router._hash_reset_token(raw_token)

            # Reset succeeds once
            reset_resp = await auth_router.reset_password(
                auth_router.ResetPasswordRequest(token=raw_token, new_password="new-strong-password"),
                db=db,
            )
            assert "successfully" in reset_resp["message"].lower()

            # Reusing the same token must fail
            with pytest.raises(HTTPException) as exc:
                await auth_router.reset_password(
                    auth_router.ResetPasswordRequest(token=raw_token, new_password="another-password"),
                    db=db,
                )
            assert exc.value.status_code == 400
        await engine.dispose()

    asyncio.run(_run())


def test_expired_reset_token_rejected():
    async def _run():
        engine, factory = await _make_session()
        async with factory() as db:
            user = User(email="bob@example.com", hashed_password="old")
            db.add(user)
            await db.commit()
            await db.refresh(user)

            raw = "expired-token-value"
            db.add(
                PasswordResetToken(
                    user_id=user.id,
                    token_hash=auth_router._hash_reset_token(raw),
                    expires_at=datetime.utcnow() - timedelta(minutes=5),
                )
            )
            await db.commit()

            with pytest.raises(HTTPException) as exc:
                await auth_router.reset_password(
                    auth_router.ResetPasswordRequest(token=raw, new_password="new-strong-password"),
                    db=db,
                )
            assert exc.value.status_code == 400
        await engine.dispose()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 4. Meta Conversion Deduplication
# ---------------------------------------------------------------------------

def test_extract_meta_conversions_deduplicates_overlapping_events():
    row = {
        "actions": [
            {"action_type": "omni_purchase", "value": "5"},
            {"action_type": "purchase", "value": "5"},
            {"action_type": "offsite_conversion.fb_pixel_purchase", "value": "5"},
            {"action_type": "lead", "value": "2"},
            {"action_type": "onsite_conversion.lead_grouped", "value": "2"},
            {"action_type": "offsite_conversion.fb_pixel_lead", "value": "2"},
            {"action_type": "link_click", "value": "120"},  # ignored
        ],
        "action_values": [
            {"action_type": "omni_purchase", "value": "500.00"},
            {"action_type": "purchase", "value": "500.00"},
            {"action_type": "offsite_conversion.fb_pixel_purchase", "value": "500.00"},
        ],
    }
    conversions, revenue = sync.extract_meta_conversions(row)
    assert conversions == 7  # 5 purchases + 2 leads (NOT 15 + 6 = 21)
    assert revenue == 500.0  # NOT 1500.0


def test_extract_meta_conversions_falls_back_to_pixel_action():
    row = {
        "actions": [{"action_type": "offsite_conversion.fb_pixel_lead", "value": "3"}],
        "action_values": [],
    }
    conversions, revenue = sync.extract_meta_conversions(row)
    assert conversions == 3
    assert revenue == 0.0


# ---------------------------------------------------------------------------
# 5. Scheduled Sync Auth
# ---------------------------------------------------------------------------

def test_scheduled_sync_requires_cron_secret(monkeypatch):
    async def _run():
        engine, factory = await _make_session()
        async with factory() as db:
            monkeypatch.delenv("CRON_SECRET", raising=False)
            with pytest.raises(HTTPException) as exc:
                await sync.sync_scheduled(days=7, x_cron_secret="anything", db=db)
            assert exc.value.status_code == 503

            monkeypatch.setenv("CRON_SECRET", "super-secret-cron")
            with pytest.raises(HTTPException) as exc2:
                await sync.sync_scheduled(days=7, x_cron_secret="wrong", db=db)
            assert exc2.value.status_code == 401

            ok_res = await sync.sync_scheduled(days=7, x_cron_secret="super-secret-cron", db=db)
            assert ok_res["ok"] is True
        await engine.dispose()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 6. AI Chat & Optimizer Live Mutations + ActionLog
# ---------------------------------------------------------------------------

def test_ai_chat_pause_aborts_local_update_on_platform_error():
    async def _run():
        engine, factory = await _make_session()
        async with factory() as db:
            user = User(email="ops@example.com", hashed_password="x")
            db.add(user)
            await db.commit()
            await db.refresh(user)

            camp = Campaign(
                user_id=user.id,
                name="Search Core",
                platform="google",
                platform_id="123456",
                objective="leads",
                status="active",
                daily_budget=100.0,
            )
            db.add(camp)
            await db.commit()
            await db.refresh(camp)

            with patch("routers.campaigns._push_status_to_platform", new=AsyncMock(side_effect=RuntimeError("API down"))):
                res = await ai_chat.run_tool(
                    "pause_campaign",
                    {"campaign_id": camp.id, "reason": "0 conversions"},
                    db,
                    user.id,
                )
            assert "error" in res
            await db.refresh(camp)
            assert camp.status == "active"

            log = (await db.execute(select(ActionLog))).scalar_one()
            assert log.status == "failed"
            assert log.source == "ai_chat"

            # Now succeed
            with patch("routers.campaigns._push_status_to_platform", new=AsyncMock(return_value=None)):
                ok = await ai_chat.run_tool(
                    "pause_campaign",
                    {"campaign_id": camp.id, "reason": "0 conversions"},
                    db,
                    user.id,
                )
            assert ok["success"] is True
            assert ok["pushed_live"] is True
            await db.refresh(camp)
            assert camp.status == "paused"
        await engine.dispose()

    asyncio.run(_run())


def test_optimizer_applies_budget_change_with_explicit_value():
    async def _run():
        engine, factory = await _make_session()
        async with factory() as db:
            user = User(email="opt@example.com", hashed_password="x")
            db.add(user)
            await db.commit()
            await db.refresh(user)

            camp = Campaign(
                user_id=user.id,
                name="Brand Search",
                platform="meta",
                platform_id="98765",
                objective="sales",
                status="active",
                daily_budget=50.0,
            )
            db.add(camp)
            await db.commit()
            await db.refresh(camp)

            rec = OptimizerRecommendation(
                user_id=user.id,
                campaign_id=camp.id,
                type="budget",
                title="Scale Brand Search",
                description="High ROAS",
                impact="high",
            )
            db.add(rec)
            await db.commit()
            await db.refresh(rec)

            push_mock = AsyncMock(return_value=None)
            with patch("routers.campaigns._push_budget_to_platform", new=push_mock):
                res = await optimizer.apply_recommendation(
                    rec.id,
                    payload=optimizer.ApplyRecommendationRequest(new_budget=75.0),
                    current_user=user,
                    db=db,
                )
            assert res["ok"] is True
            assert "75.00" in res["action_taken"]
            push_mock.assert_awaited_once()
            await db.refresh(camp)
            assert camp.daily_budget == 75.0
            await db.refresh(rec)
            assert rec.status == "applied"
        await engine.dispose()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 7. Audit Negative Keywords Endpoint
# ---------------------------------------------------------------------------

def test_audit_add_negative_keywords_pushes_and_logs():
    async def _run():
        engine, factory = await _make_session()
        async with factory() as db:
            user = User(email="aud@example.com", hashed_password="x")
            db.add(user)
            await db.commit()
            await db.refresh(user)

            camp = Campaign(
                user_id=user.id,
                name="Dental Implants Search",
                platform="google",
                platform_id="555000",
                objective="leads",
                status="active",
                daily_budget=80.0,
            )
            db.add(camp)
            await db.commit()

            with patch.object(
                audit.GoogleAdsService,
                "add_campaign_negative_keywords",
                new=AsyncMock(return_value={"results": [{"resourceName": "r1"}]}),
            ) as mock_add:
                resp = await audit.add_negative_keywords(
                    audit.NegativeKeywordsRequest(
                        campaign_name="Dental Implants Search",
                        keywords=["free dental school"],
                        match_type="PHRASE",
                    ),
                    current_user=user,
                    db=db,
                )

            assert resp["ok"] is True
            assert resp["added_count"] == 1
            mock_add.assert_awaited_once()
            log = (await db.execute(select(ActionLog))).scalar_one()
            assert log.source == "audit"
            assert log.action == "add_negative_keywords"
        await engine.dispose()

    asyncio.run(_run())
