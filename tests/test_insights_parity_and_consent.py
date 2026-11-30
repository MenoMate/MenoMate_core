import uuid
from datetime import date, timedelta
from types import SimpleNamespace

import pytest

from app.schemas.care import CareIntentEnum
from app.services.care import apply_care_consent_filter, handle_care_interaction
from app.services.pattern_engine import analyze_user_patterns
from app.main import app
from app.core.security import get_current_user
from app.models.care_consent import CareConsent
from app.models.care_memory import CareMemory
from app.models.cycle import Cycle
from app.models.daily_log import DailyLog
from app.models.profile import Profile
from app.models.therapy_session import TherapySession
from app.services.ai_provider import BaseAIProvider


def test_pattern_engine_parity_window_and_tracked_cycles_denominator():
    """Matches the Dart local_insights_engine parity fixture."""
    today = date(2026, 6, 15)
    # Earliest cycle started 14 days ago -> effective window = 15 days (inclusive).
    c1_start = today - timedelta(days=14)
    c2_start = today - timedelta(days=4)

    cycles = [
        SimpleNamespace(
            id=1,
            period_start=c1_start,
            period_end=c1_start + timedelta(days=4),
        ),
        SimpleNamespace(
            id=2,
            period_start=c2_start,
            period_end=c2_start + timedelta(days=3),
        ),
        # Older cycle outside 90-day window without logs must not inflate denominator
        SimpleNamespace(
            id=3,
            period_start=today - timedelta(days=120),
            period_end=today - timedelta(days=116),
        ),
    ]

    logs = [
        # Cycle 1, Day 1 (pain=2, cramps)
        SimpleNamespace(
            id=1,
            log_date=c1_start,
            pain=2,
            mood=["calm"],
            symptoms=[SimpleNamespace(symptom_type="cramps", severity=2)],
        ),
        # Cycle 1, Day 2 (pain=None -> must not be imputed as 0)
        SimpleNamespace(
            id=2,
            log_date=c1_start + timedelta(days=1),
            pain=None,
            mood=[],
            symptoms=[SimpleNamespace(symptom_type="cramps", severity=None)],
        ),
        # Cycle 2, Day 2 (pain=7, cramps)
        SimpleNamespace(
            id=3,
            log_date=c2_start + timedelta(days=1),
            pain=7,
            mood=["irritable"],
            symptoms=[SimpleNamespace(symptom_type="cramps", severity=4)],
        ),
        # Cycle 2, Day 3 (pain=8)
        SimpleNamespace(
            id=4,
            log_date=c2_start + timedelta(days=2),
            pain=8,
            mood=[],
            symptoms=[],
        ),
    ]

    result = analyze_user_patterns(
        cycles=cycles,
        logs=logs,
        sessions=[],
        today=today,
        window_days=90,
    )

    assert result.tracking_completeness.logged_days == 4
    # Effective window starts at c1_start (15 days inclusive) rather than 90 days
    assert result.tracking_completeness.window_days == 15
    assert result.tracking_completeness.coverage_ratio == pytest.approx(round(4 / 15, 2))

    cramps = next(s for s in result.frequent_symptoms if s["symptom"] == "cramps")
    assert cramps["count"] == 3
    # Cycle 1 has only 1 non-null pain log because pain=None is never imputed as 0
    assert result.pain_trend is None

    cd_insights = [i for i in result.insights if i.insight_type == "cycle_day_pattern"]
    assert cd_insights, "Expected cycle_day_pattern insight when both tracked cycles match days 1-2"
    assert "2 of your 2 tracked cycles" in cd_insights[0].explanation


def test_apply_care_consent_filter_strips_disallowed_and_sensitive_keys():
    ctx = {
        "user_id": "secret-id",
        "email": "user@example.com",
        "conditions": ["PCOS"],
        "medications": ["ibuprofen"],
        "intent": "pattern_summary",
        "topic": "pattern_summary",
        "cycle_day": 14,
        "phase": "ovulation",
        "frequent_symptoms": [{"symptom_type": "cramps", "count": 3}],
        "recent_therapy_sessions": [{"profile": "warm_relief"}],
        "memories": [{"key": "pref", "value": "gentle"}],
    }
    facts = {
        "cycle_day": 14,
        "frequent_symptoms": ["cramps"],
        "recent_therapy_sessions": ["warm_relief"],
        "memories": ["gentle"],
        "medications": ["ibuprofen"],
    }

    # Consent denied for external provider -> zero personal records
    no_ctx, no_facts = apply_care_consent_filter(
        ctx, facts, consent_granted=False
    )
    assert no_ctx == {"intent": "pattern_summary", "topic": "pattern_summary", "consent_granted": False}
    assert no_facts == {"consent_granted": False}

    # Consent granted with only ["cycles"] -> daily_logs, device_history, memories, and sensitive keys stripped
    cyc_ctx, cyc_facts = apply_care_consent_filter(
        ctx,
        facts,
        consent_granted=True,
        allowed_categories=["cycles"],
    )
    assert cyc_ctx["cycle_day"] == 14
    assert cyc_ctx["phase"] == "ovulation"
    for forbidden in (
        "user_id",
        "email",
        "conditions",
        "medications",
        "frequent_symptoms",
        "recent_therapy_sessions",
        "memories",
    ):
        assert forbidden not in cyc_ctx
        assert forbidden not in cyc_facts


@pytest.mark.asyncio
async def test_handle_care_interaction_enforces_consent_before_external_llm(
    db_session, monkeypatch
):
    class RecordingExternalProvider(BaseAIProvider):
        def __init__(self):
            self.calls = []

        async def generate_reply(self, context, user_message, intent):
            return "Generic wellness guidance."

        async def generate_care_response(
            self, context, user_message, intent, facts, topic, recent_turns=None
        ):
            self.calls.append({"context": context, "facts": facts})
            return {
                "response_text": "Gentle warmth and rest may help.",
                "is_ai_generated": True,
                "followup": None,
                "therapy_profile": None,
            }

    recorder = RecordingExternalProvider()
    monkeypatch.setattr("app.services.care.get_ai_provider", lambda: recorder)

    user_id = uuid.uuid4()
    today = date.today()
    db_session.add(Profile(user_id=user_id, name="Alice", timezone="UTC"))
    db_session.add(Cycle(user_id=user_id, period_start=today - timedelta(days=5)))
    db_session.add(DailyLog(user_id=user_id, log_date=today, pain=6, mood='["tired"]'))
    await db_session.commit()

    # 1. No CareConsent row -> fail closed even if client sends consent_granted=True
    res1 = await handle_care_interaction(
        db=db_session,
        user_id=user_id,
        intent=CareIntentEnum.symptom_insight,
        user_message="Why do I feel tired and crampy?",
        consent_granted=True,
    )
    assert res1["response_text"]
    assert len(recorder.calls) == 1
    sent_ctx = recorder.calls[0]["context"]
    assert "frequent_symptoms" not in sent_ctx
    assert "cycle_day" not in sent_ctx
    assert "recent_therapy_sessions" not in sent_ctx

    # 2. Server CareConsent granted for ["cycles"] only (memories & daily_logs excluded)
    db_session.add(
        CareMemory(
            user_id=user_id,
            category="care_preference",
            key="tone",
            value="brief",
        )
    )
    db_session.add(
        CareConsent(
            user_id=user_id,
            consent_granted=True,
            allowed_categories=["cycles"],
        )
    )
    await db_session.commit()

    await handle_care_interaction(
        db=db_session,
        user_id=user_id,
        intent=CareIntentEnum.symptom_insight,
        user_message="How does my cycle relate to symptoms?",
        consent_granted=True,
        allowed_categories=["cycles", "daily_logs", "memories"],
    )
    assert len(recorder.calls) == 2
    sent_ctx2 = recorder.calls[1]["context"]
    assert "cycle_day" in sent_ctx2
    assert "frequent_symptoms" not in sent_ctx2
    assert "recent_therapy_sessions" not in sent_ctx2
    assert "memories" not in sent_ctx2

    # 3. Cross-user isolation: another user without consent still gets zero personal records
    other_user = uuid.uuid4()
    db_session.add(Profile(user_id=other_user, name="Bob", timezone="UTC"))
    await db_session.commit()
    await handle_care_interaction(
        db=db_session,
        user_id=other_user,
        intent=CareIntentEnum.symptom_insight,
        user_message="Tell me about my cycle",
        consent_granted=True,
    )
    assert len(recorder.calls) == 3
    assert "cycle_day" not in recorder.calls[2]["context"]


@pytest.mark.asyncio
async def test_care_consent_api_lifecycle_and_revocation(async_client, db_session):
    user_id = uuid.uuid4()
    other_id = uuid.uuid4()
    db_session.add(Profile(user_id=user_id, name="Alice", timezone="UTC"))
    db_session.add(Profile(user_id=other_id, name="Bob", timezone="UTC"))
    await db_session.commit()

    app.dependency_overrides[get_current_user] = lambda: user_id

    # Default fail-closed
    r0 = await async_client.get("/api/v1/care/consent")
    assert r0.status_code == 200
    assert r0.json()["consent_granted"] is False
    assert r0.json()["allowed_categories"] == []

    # Grant selected categories
    r1 = await async_client.put(
        "/api/v1/care/consent",
        json={"consent_granted": True, "allowed_categories": ["cycles", "memories"]},
    )
    assert r1.status_code == 200
    assert r1.json()["consent_granted"] is True
    assert r1.json()["allowed_categories"] == ["cycles", "memories"]
    assert r1.json()["revoked_at"] is None

    # Cross-user isolation
    app.dependency_overrides[get_current_user] = lambda: other_id
    r_other = await async_client.get("/api/v1/care/consent")
    assert r_other.status_code == 200
    assert r_other.json()["consent_granted"] is False
    assert r_other.json()["allowed_categories"] == []

    # Revoke for user_id
    app.dependency_overrides[get_current_user] = lambda: user_id
    r2 = await async_client.put(
        "/api/v1/care/consent",
        json={"consent_granted": False, "allowed_categories": ["cycles"]},
    )
    assert r2.status_code == 200
    assert r2.json()["consent_granted"] is False
    assert r2.json()["allowed_categories"] == []
    assert r2.json()["revoked_at"] is not None

    app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_external_therapy_payload_requires_all_categories(async_client, auth_headers, monkeypatch):
    # Exercise field gating with synthetic records only. Release configuration is off.
    monkeypatch.setattr("app.services.care.CARE_WEARABLE_VALIDATED", True)
    seen = []

    class RecordingProvider(BaseAIProvider):
        async def generate_reply(self, context, user_message, intent):
            return "General comfort guidance."

        async def generate_care_response(self, **payload):
            seen.append(payload)
            return {"response_text": "General comfort guidance.", "is_ai_generated": False}

    async def synthetic_context(*args, **kwargs):
        evidence = {"preferred_profile": "MODERATE", "total_sessions": 3, "user_id": "hidden"}
        return {
            "intent": "pain_help",
            "cycle_day": 5,
            "current_pain": 6,
            "recent_pain_avg": 5.2,
            "recommendation": {"profile": "MODERATE", "pain_score": 6, "temperature": 40},
            "recent_pattern": {"moderate_pain": evidence, "unknown_band": evidence},
            "recent_therapy_sessions": [{"profile": "GENTLE", "pain_before": 4, "notes": "hidden"}],
            "sensitivity_index": 1.2,
            "unknown_field": "hidden",
        }

    monkeypatch.setattr("app.services.care.build_care_context", synthetic_context)
    monkeypatch.setattr("app.services.care.get_ai_provider", RecordingProvider)
    for categories in ([], ["cycles"], ["daily_logs"], ["device_history"], ["memories"],
                       ["cycles", "daily_logs"], ["daily_logs", "device_history"],
                       ["cycles", "daily_logs", "device_history", "memories"]):
        saved = await async_client.put(
            "/api/v1/care/consent", headers=auth_headers,
            json={"consent_granted": bool(categories), "allowed_categories": categories},
        )
        assert saved.status_code == 200
        reply = await async_client.post(
            "/api/v1/care/interactions", headers=auth_headers,
            json={
                "intent": "pain_help",
                "user_message": "What setting helps my cramps?",
                "consent_granted": True,
                "allowed_categories": ["cycles", "daily_logs", "device_history", "memories"],
                "recent_turns": [
                    {"role": "user", "text": "I have a question."},
                    {"role": "care", "text": "Your earlier saved pain rating was 9."},
                ],
            },
        )
        assert reply.status_code == 200, reply.text
        outbound = seen[-1]
        assert outbound["recent_turns"] == [{"role": "user", "text": "I have a question."}]
        logs = "daily_logs" in categories
        devices = "device_history" in categories
        for payload in (outbound["context"], outbound["facts"]):
            assert ("current_pain" in payload) is logs
            assert ("cycle_day" in payload) is ("cycles" in categories)
            assert ("recommendation" in payload) is (logs and devices)
            assert "sensitivity_index" not in payload
            assert "unknown_field" not in payload
            if logs and devices:
                assert payload["recommendation"] == {"profile": "MODERATE", "pain_score": 6}
        assert ("recent_pattern" in outbound["context"]) is (logs and devices)
        assert ("band_evidence" in outbound["facts"]) is (logs and devices)
        if logs and devices:
            evidence = {"moderate_pain": {"preferred_profile": "MODERATE", "total_sessions": 3}}
            assert outbound["context"]["recent_pattern"] == evidence
            assert outbound["facts"]["band_evidence"]["moderate_pain"]["total_sessions"] == 3
        if devices:
            assert outbound["context"]["recent_therapy_sessions"] == [
                {"profile": "GENTLE", "pain_before": 4, "pain_after": None},
            ]

    for narrowing in ({"consent_granted": False}, {"allowed_categories": []}):
        response = await async_client.post(
            "/api/v1/care/interactions", headers=auth_headers,
            json={"intent": "pain_help", "user_message": "What setting helps my cramps?", **narrowing},
        )
        assert response.status_code == 200
        assert "current_pain" not in seen[-1]["context"]
        assert "recommendation" not in seen[-1]["facts"]


def test_nested_pattern_evidence_respects_data_provenance():
    context = {
        "intent": "pattern_summary",
        "topic": "pattern_summary",
        "memories": [{"key": "tone", "value": "brief", "owner": "private"}],
        "tracking_completeness": {"logged_days": 6, "complete_cycles": 3, "missing_data_notes": ["private"]},
        "insights": [
            {
                "insight_type": "frequent_symptom", "title": "Cramps",
                "supporting_counts": {"occurrences": 4, "cycle_day": 10},
                "data_completeness": {"complete_cycles": 3},
                "source_record_ids": ["log:321"],
            },
            {"insight_type": "cycle_day_pattern", "title": "Cycle-day pattern"},
            {"insight_type": "future_type", "title": "private"},
        ],
    }
    logs, _ = apply_care_consent_filter(context, {}, consent_granted=True, allowed_categories=["daily_logs"])
    assert logs["insights"] == [
        {"insight_type": "frequent_symptom", "title": "Cramps", "supporting_counts": {"occurrences": 4}},
    ]
    assert "tracking_completeness" not in logs
    both, _ = apply_care_consent_filter(
        context, {}, consent_granted=True, allowed_categories=["daily_logs", "cycles", "memories"],
    )
    assert [item["insight_type"] for item in both["insights"]] == ["frequent_symptom", "cycle_day_pattern"]
    assert both["tracking_completeness"] == {"logged_days": 6, "complete_cycles": 3}
    assert both["memories"] == [{"key": "tone", "value": "brief"}]


def test_mood_projection_preserves_consented_scalar_and_excludes_unrelated_fields():
    context = {"intent": "symptom_insight", "topic": "mood"}
    facts = {"recent_mood": "calm, tired", "today_pain": 0, "cycle_day": 8}
    _, allowed = apply_care_consent_filter(
        context, facts, consent_granted=True, allowed_categories=["daily_logs"],
    )
    assert allowed == {"recent_mood": "calm, tired", "today_pain": 0}
    _, cycles_only = apply_care_consent_filter(
        context, facts, consent_granted=True, allowed_categories=["cycles"],
    )
    assert cycles_only == {"cycle_day": 8}
