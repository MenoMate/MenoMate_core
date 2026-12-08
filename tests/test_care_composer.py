"""Step 3 — composer facts, select-then-enhance, validation gates."""

import json
from datetime import date, timedelta

import pytest
from httpx import AsyncClient

from app.services.care_composer import (
    compose_ai_reply,
    cross_check_therapy_profile,
    validate_explained_text,
    validate_followup,
)


def _facts(**overrides):
    base = {"cycle_day": 5, "phase": "menstrual"}
    base.update(overrides)
    return base


# --- Validation unit tests -------------------------------------------------

def test_fact_backed_numbers_pass():
    assert validate_explained_text(
        "Around day 5, cramping can feel uncomfortable.", _facts()
    ) is True


def test_invented_day_number_rejected():
    assert validate_explained_text(
        "Around day 99, cramping can feel uncomfortable.", _facts()
    ) is False


def test_unsupported_date_rejected():
    assert validate_explained_text(
        "Your next period is around 2030-01-01.", _facts()
    ) is False


def test_fact_date_and_human_form_accepted():
    facts = _facts(predicted_next_period="2026-09-12")
    assert validate_explained_text("Estimated around 2026-09-12.", facts) is True
    assert validate_explained_text("Estimated around Sep 12.", facts) is True


def test_population_phrase_rejected():
    assert validate_explained_text("Many users find heat helps.", _facts()) is False
    assert validate_explained_text("Many people start with gentle settings.", _facts()) is False


def test_empty_text_rejected():
    assert validate_explained_text("   ", _facts()) is False


def test_followup_rules():
    assert validate_followup(None) is True
    assert validate_followup("Is it sharper than usual?") is True
    assert validate_followup("Would you like to know more?") is False
    assert validate_followup("Anything else?") is False
    assert validate_followup("Not a question.") is False
    assert validate_followup("x" * 200 + "?") is False


def test_therapy_cross_check_accepts_without_evidence():
    facts = {"current_pain": 6, "band_evidence": {}}
    assert cross_check_therapy_profile("MODERATE", facts) == "MODERATE"
    assert cross_check_therapy_profile(None, facts) is None


def test_therapy_cross_check_rejects_no_pain():
    assert cross_check_therapy_profile("GENTLE", {"current_pain": 0}) is None


def test_therapy_cross_check_rejects_contradicted_band():
    facts = {
        "current_pain": 6,
        "band_evidence": {
            "moderate_pain": {
                "preferred_profile": "MODERATE",
                "successful_sessions": 3,
                "total_sessions": 3,
            }
        },
    }
    assert cross_check_therapy_profile("STRONG", facts) is None
    assert cross_check_therapy_profile("MODERATE", facts) == "MODERATE"


def test_composer_selects_facts_per_topic():
    context = {
        "cycle_day": 5,
        "phase": "menstrual",
        "recent_pain_avg": 6,
        "recent_logs": [{"date": "2026-08-16", "pain": 6, "mood": None,
                         "discharge": None, "flow": None, "symptoms": ["cramps"]}],
        "frequent_symptoms": ["cramps"],
        "recent_pattern": {},
        "recent_feedback": [],
        "has_history": False,
        "sensitivity_index": 1.0,
        "current_pain": 6,
    }
    symptom = compose_ai_reply("symptom", context)
    assert symptom.enhance is True and symptom.followup_allowed is True
    assert symptom.facts["cycle_day"] == 5
    assert "cramps" in symptom.facts["recent_symptoms"]

    lookup = compose_ai_reply("log_lookup", context)
    assert lookup.enhance is False
    assert "2026-08-16" in (lookup.base_text or "")
    assert "pain 6" in (lookup.base_text or "")

    wellness = compose_ai_reply("wellness_general", context)
    assert wellness.enhance is True and wellness.followup_allowed is False


# --- API tests: enhance + validation + fallback ----------------------------

def _groq(payload: dict):
    from unittest.mock import AsyncMock, MagicMock
    from app.services.ai_provider import GroqAIProvider, set_ai_provider

    mock_client = MagicMock()
    mock_choice = MagicMock()
    mock_choice.message.content = json.dumps(payload)
    mock_response = MagicMock()
    mock_response.choices = [mock_choice]
    mock_client.chat.completions.create = AsyncMock(return_value=mock_response)
    provider = GroqAIProvider(api_key="test-mock-key", client=mock_client)
    set_ai_provider(provider)
    return mock_client


@pytest.mark.asyncio
async def test_model_numbers_outside_facts_cause_fallback(
    async_client: AsyncClient, auth_headers: dict
):
    _groq({
        "response": "Around day 99 your cramps will stop.",
        "followup": None,
        "therapy_profile": None,
    })
    res = await async_client.post(
        "/api/v1/care/interactions",
        headers=auth_headers,
        json={"intent": "symptom_insight", "user_message": "cramps today"},
    )
    assert res.status_code == 200
    data = res.json()
    assert data["is_ai_generated"] is False
    assert "99" not in data["response_text"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reply, accepted",
    [("Your recent pain rating is 7.", False), ("You're around cycle day 4.", True)],
)
async def test_model_can_only_use_facts_permitted_by_consent(
    async_client: AsyncClient, auth_headers: dict, monkeypatch, reply, accepted
):
    async def seeded_context(*args, **kwargs):
        return {
            "intent": "symptom_insight",
            "cycle_day": 4,
            "phase": "follicular",
            "recent_logs": [{"pain": 7}],
        }

    monkeypatch.setattr("app.services.care.build_care_context", seeded_context)
    consent = await async_client.put(
        "/api/v1/care/consent", headers=auth_headers,
        json={"consent_granted": True, "allowed_categories": ["cycles"]},
    )
    assert consent.status_code == 200
    provider_client = _groq({"response": reply, "followup": None, "therapy_profile": None})
    res = await async_client.post(
        "/api/v1/care/interactions", headers=auth_headers,
        json={"intent": "symptom_insight", "user_message": "How can I ease mild cramps?"},
    )
    assert res.status_code == 200
    payload = json.loads(provider_client.chat.completions.create.call_args.kwargs["messages"][1]["content"])
    assert payload["facts"] == {"cycle_day": 4, "phase": "follicular"}
    body = res.json()
    assert body["is_ai_generated"] is accepted
    if accepted:
        assert body["response_text"] == reply
    else:
        assert "pain rating" not in body["response_text"].lower()
        assert "around day 4" not in body["response_text"]
        assert "cramps" in body["response_text"].lower()


@pytest.mark.asyncio
async def test_contradicted_therapy_profile_becomes_null_keeping_text(
    async_client: AsyncClient, auth_headers: dict, db_session, monkeypatch
):
    import uuid
    from datetime import datetime, timezone
    from app.models.profile import Profile
    from app.models.cycle import Cycle
    from app.models.daily_log import DailyLog
    from app.models.therapy_session import TherapySession
    from tests.conftest import make_token

    uid = uuid.uuid4()
    headers = {"Authorization": f"Bearer {make_token(uid)}"}
    db_session.add(Profile(user_id=uid, name="T", sensitivity_index=1.0))
    db_session.add(Cycle(
        user_id=uid,
        period_start=date.today() - timedelta(days=5),
        period_end=date.today() - timedelta(days=2),
    ))
    for _ in range(3):
        db_session.add(TherapySession(
            user_id=uid, mode="standard", target_temperature_c=39.5,
            vibration_intensity=70, pain_before=6, pain_after=3,
            feedback="just_right", started_at=datetime.now(timezone.utc),
        ))
    db_session.add(DailyLog(user_id=uid, log_date=date.today() - timedelta(days=1), pain=6))
    await db_session.commit()

    monkeypatch.setattr("app.services.care.CARE_WEARABLE_VALIDATED", True)
    consent = await async_client.put(
        "/api/v1/care/consent", headers=headers,
        json={"consent_granted": True, "allowed_categories": ["daily_logs", "device_history"]},
    )
    assert consent.status_code == 200

    _groq({
        "response": "Strong heat may help.",
        "followup": None,
        "therapy_profile": "STRONG",
    })
    res = await async_client.post(
        "/api/v1/care/interactions",
        headers=headers,
        json={"intent": "pain_help", "user_message": "What setting helps my cramps?"},
    )
    assert res.status_code == 200
    data = res.json()
    assert data["is_ai_generated"] is True
    assert data["therapy_profile"] is None  # contradicted MODERATE evidence
    assert "Strong heat" in data["response_text"]


@pytest.mark.asyncio
async def test_valid_followup_appended_and_banned_dropped(
    async_client: AsyncClient, auth_headers: dict
):
    _groq({
        "response": "Rest and warmth can help.",
        "followup": "Is it sharper than usual?",
        "therapy_profile": None,
    })
    res = await async_client.post(
        "/api/v1/care/interactions",
        headers=auth_headers,
        json={"intent": "symptom_insight", "user_message": "cramps today"},
    )
    assert "Is it sharper than usual?" in res.json()["response_text"]

    _groq({
        "response": "Rest and warmth can help.",
        "followup": "Would you like to know more?",
        "therapy_profile": None,
    })
    res2 = await async_client.post(
        "/api/v1/care/interactions",
        headers=auth_headers,
        json={"intent": "symptom_insight", "user_message": "cramps today"},
    )
    assert "know more" not in res2.json()["response_text"]
    assert res2.json()["response_text"].count("?") == 0


@pytest.mark.asyncio
async def test_log_lookup_reads_back_exact_values(
    async_client: AsyncClient, auth_headers: dict
):
    log_day = date.today() - timedelta(days=2)
    log_res = await async_client.post(
        "/api/v1/logs",
        headers=auth_headers,
        json={
            "log_date": str(log_day),
            "pain": 5,
            "mood": ["tired"],
            "symptoms": [
                {"symptom_type": "headache", "severity": 4},
                {"symptom_type": "bloating", "severity": 3},
            ],
        },
    )
    assert log_res.status_code in (200, 201), log_res.text
    res = await async_client.post(
        "/api/v1/care/interactions",
        headers=auth_headers,
        json={"intent": "wellness_help", "user_message": "What did I log on that day?"},
    )
    assert res.status_code == 200
    data = res.json()
    assert data["is_ai_generated"] is False
    assert str(log_day) in data["response_text"]
    assert "pain 5" in data["response_text"]
    assert "tired" in data["response_text"]


# ---------------------------------------------------------------------------
# Real symptom rows end to end (seeded via API, never fabricated).
# ---------------------------------------------------------------------------

async def _seed_cramps_day(client, headers, day_offset: int, severity: int, pain=None):
    payload = {
        "log_date": str(date.today() - timedelta(days=day_offset)),
        "symptoms": [{"symptom_type": "cramps", "severity": severity}],
    }
    if pain is not None:
        payload["pain"] = pain
    res = await client.post("/api/v1/logs", headers=headers, json=payload)
    assert res.status_code in (200, 201), res.text
    return res.json()


@pytest.mark.asyncio
async def test_care_mentions_matching_cramps_without_overloading_reply(
    async_client: AsyncClient, auth_headers: dict
):
    await _seed_cramps_day(async_client, auth_headers, 1, 6, pain=6)
    consent = await async_client.put(
        "/api/v1/care/consent", headers=auth_headers,
        json={"consent_granted": True, "allowed_categories": ["daily_logs"]},
    )
    assert consent.status_code == 200
    res = await async_client.post(
        "/api/v1/care/interactions", headers=auth_headers,
        json={"intent": "symptom_insight", "user_message": "cramps today, why do I feel uncomfortable?"},
    )
    assert res.status_code == 200
    text = res.json()["response_text"]
    assert "cramps" in text
    assert "recent logs also mention cramps" in text
    assert "severity 6" not in text


@pytest.mark.asyncio
async def test_single_observation_makes_no_frequency_claim(
    async_client: AsyncClient, auth_headers: dict
):
    await _seed_cramps_day(async_client, auth_headers, 1, 4, pain=4)
    res = await async_client.post(
        "/api/v1/care/interactions", headers=auth_headers,
        json={"intent": "symptom_insight", "user_message": "cramps again"},
    )
    text = res.json()["response_text"].lower()
    assert "cramps" in text
    assert "often" not in text
    assert "you usually get" not in text


@pytest.mark.asyncio
async def test_repeated_rows_surface_in_frequent_symptoms(
    async_client: AsyncClient, auth_headers: dict, db_session
):
    from app.services.summary import get_current_cycle_summary
    from tests.conftest import TEST_USER_ID

    await async_client.post(
        "/api/v1/onboarding/complete", headers=auth_headers,
        json={
            "name": "Freq",
            "last_period_start": str(date.today() - timedelta(days=9)),
            "last_period_end": str(date.today() - timedelta(days=6)),
        },
    )
    await _seed_cramps_day(async_client, auth_headers, 5, 5, pain=5)
    await _seed_cramps_day(async_client, auth_headers, 3, 6, pain=6)
    await _seed_cramps_day(async_client, auth_headers, 1, 4, pain=4)
    summary = await get_current_cycle_summary(db_session, TEST_USER_ID)
    assert "cramps" in summary["frequent_symptoms"]


@pytest.mark.asyncio
async def test_null_pain_never_rendered(async_client: AsyncClient, auth_headers: dict):
    day = date.today() - timedelta(days=1)
    res = await async_client.post(
        "/api/v1/logs", headers=auth_headers,
        json={"log_date": str(day), "mood": ["calm"],
              "symptoms": [{"symptom_type": "headache", "severity": 2}]},
    )
    assert res.status_code in (200, 201)
    res = await async_client.post(
        "/api/v1/care/interactions", headers=auth_headers,
        json={"intent": "wellness_help", "user_message": "What did I log on that day?"},
    )
    text = res.json()["response_text"]
    assert "pain None" not in text
    assert "headache" in text


@pytest.mark.asyncio
async def test_care_quick_prompt_uses_only_shared_pattern_evidence(
    async_client: AsyncClient, auth_headers: dict, db_session
):
    from unittest.mock import MagicMock

    from app.models.cycle import Cycle
    from app.models.daily_log import DailyLog
    from app.models.profile import Profile
    from app.models.symptom_log import SymptomLog
    from tests.conftest import TEST_USER_ID

    db_session.add(Profile(user_id=TEST_USER_ID, name="Synthetic Care user", timezone="UTC"))
    today = date.today()
    logs = []
    for age in (62, 34, 6):
        start = today - timedelta(days=age)
        db_session.add(Cycle(
            user_id=TEST_USER_ID,
            period_start=start,
            period_end=start + timedelta(days=4),
        ))
        log = DailyLog(user_id=TEST_USER_ID, log_date=start + timedelta(days=1))
        log.symptoms = [SymptomLog(symptom_type="cramps", severity=3)]
        db_session.add(log)
        logs.append(log)
    await db_session.commit()

    categories = ["cycles", "daily_logs"]
    provider_client = _groq({})
    seen = []

    async def fake_completion(*, messages, **kwargs):
        payload = json.loads(messages[1]["content"])
        seen.append(payload)
        insights = payload["facts"].get("insights", [])
        timing = next((i for i in insights if i["insight_type"] == "cycle_day_pattern"), None)
        frequency = next((i for i in insights if i["insight_type"] == "frequent_symptom"), None)
        # Return an unsupported number when there is no pattern so that the
        # production validation path exercises the deterministic fallback.
        text = (timing or frequency or {}).get("explanation", "You logged cramps 99 times.")
        response = MagicMock()
        response.choices[0].message.content = json.dumps({"response": text})
        return response

    provider_client.chat.completions.create.side_effect = fake_completion

    async def save_consent(allowed):
        result = await async_client.put(
            "/api/v1/care/consent",
            headers=auth_headers,
            json={"consent_granted": bool(allowed), "allowed_categories": allowed},
        )
        assert result.status_code == 200

    async def quick_prompt(allowed):
        result = await async_client.post(
            "/api/v1/care/interactions",
            headers=auth_headers,
            json={
                "intent": "pattern_summary",
                "user_message": "What patterns do you notice?",
                "consent_granted": bool(allowed),
                "allowed_categories": allowed,
            },
        )
        assert result.status_code == 200
        return result.json(), seen[-1]

    await save_consent(categories)
    rich, rich_payload = await quick_prompt(categories)
    pattern = next(
        i for i in rich_payload["facts"]["insights"] if i["insight_type"] == "cycle_day_pattern"
    )
    assert pattern["supporting_counts"]["cycles_with_symptom"] == 3
    assert "days 1-2" in pattern["explanation"].lower()
    assert pattern in rich_payload["context"]["insights"]
    assert rich["is_ai_generated"] is True
    assert rich["response_text"] == pattern["explanation"]
    card = next(i for i in rich["insights"] if i["insight_type"] == "cycle_day_pattern")
    assert card["explanation"] == pattern["explanation"]
    assert card["insight_id"]
    assert card["caveat"]
    assert "insight_id" not in pattern
    assert "caveat" not in pattern

    # Send the same fail-closed request Flutter sends during pending revocation,
    # while the backend still has a stored grant.
    pending, pending_payload = await quick_prompt([])
    assert pending_payload["facts"] == {"consent_granted": False}
    assert pending_payload["context"] == {
        "intent": "pattern_summary", "topic": "pattern_summary", "consent_granted": False
    }
    assert pending["is_ai_generated"] is False
    assert "cramps" not in pending["response_text"].lower()
    assert pending["insights"] == []
    stored = await async_client.get("/api/v1/care/consent", headers=auth_headers)
    assert set(stored.json()["allowed_categories"]) == set(categories)

    await save_consent([])
    off, off_payload = await quick_prompt([])
    assert off_payload == pending_payload
    assert off["is_ai_generated"] is False
    assert off["insights"] == []
    assert off["response_text"] == pending["response_text"]

    await save_consent(["daily_logs"])
    logs_only, logs_payload = await quick_prompt(["daily_logs"])
    assert [i["insight_type"] for i in logs_payload["facts"]["insights"]] == ["frequent_symptom"]
    assert "cycle_day" not in logs_payload["facts"]
    assert "cycle_day_pattern" not in json.dumps(logs_payload)
    assert [i["insight_type"] for i in logs_only["insights"]] == ["frequent_symptom"]
    assert logs_only["insights"][0]["data_completeness"] == {}
    assert logs_only["insights"][0]["source_record_ids"] == []
    assert logs_only["is_ai_generated"] is True
    assert "You logged cramps" in logs_only["response_text"]

    # Keep the same account/cycles but retain only one symptom log.
    for log in logs[:2]:
        await db_session.delete(log)
    await db_session.commit()
    await save_consent(categories)
    sparse, sparse_payload = await quick_prompt(categories)
    assert "insights" not in sparse_payload["facts"]
    assert "insights" not in sparse_payload["context"]
    assert sparse_payload["facts"]["tracking_completeness"]["logged_days"] == 1
    assert sparse["is_ai_generated"] is False
    assert sparse["insights"] == []
    assert "isn't enough evidence" in sparse["response_text"]
    assert "1 logged day" in sparse["response_text"]
    assert "99" not in sparse["response_text"]

    # Declining sharing must not turn missing permission into a false log count.
    assert "shared" in off["response_text"]
    assert "0 logged days" not in off["response_text"]


@pytest.mark.asyncio
async def test_pattern_summary_uses_a_saved_preference_only_when_shared(
    async_client: AsyncClient, auth_headers: dict,
):
    from unittest.mock import MagicMock

    preference = {
        "category": "care_preference",
        "key": "format",
        "value": "Use bullet points",
    }
    saved = await async_client.post(
        "/api/v1/care/memories", headers=auth_headers, json=preference,
    )
    assert saved.status_code == 201

    groq = _groq({})
    completions = groq.chat.completions.create
    plain_reply = "I don't have enough tracking history to identify a pattern."

    async def fake_completion(*, messages, **kwargs):
        payload = json.loads(messages[1]["content"])
        uses_preference = preference in payload["facts"].get("memories", [])
        result = MagicMock()
        result.choices[0].message.content = json.dumps({
            "response": f"- {plain_reply}" if uses_preference else plain_reply,
        })
        return result

    completions.side_effect = fake_completion

    for categories in (["memories"], ["daily_logs"], []):
        sharing = "memories" in categories
        consent = {"consent_granted": bool(categories), "allowed_categories": categories}
        saved_consent = await async_client.put(
            "/api/v1/care/consent", headers=auth_headers, json=consent,
        )
        assert saved_consent.status_code == 200
        result = await async_client.post(
            "/api/v1/care/interactions",
            headers=auth_headers,
            json={
                "intent": "pattern_summary",
                "user_message": "What patterns do you notice?",
                **consent,
            },
        )
        assert result.status_code == 200
        body = result.json()
        messages = completions.await_args.kwargs["messages"]
        assert messages[0]["role"] == "system"
        assert "lead with the strongest relevant recorded observation" in messages[0]["content"]
        assert "what the shared records can support" in messages[0]["content"]
        payload = json.loads(messages[1]["content"])
        assert payload["topic"] == "pattern_summary"
        expected_memories = [preference] if sharing else []
        assert payload["facts"].get("memories", []) == expected_memories
        assert payload["context"].get("memories", []) == expected_memories
        assert body["is_ai_generated"] is True
        assert body["response_text"] == (f"- {plain_reply}" if sharing else plain_reply)

@pytest.mark.asyncio
@pytest.mark.parametrize("headache_logged", [False, True])
async def test_headache_fallback_uses_only_relevant_logs(headache_logged):
    from app.services.ai_provider import MockAIProvider

    symptoms = [{"type": "low_energy", "severity": 0}]
    if headache_logged:
        symptoms.append({"type": "headache", "severity": 0})
    reply = await MockAIProvider().generate_reply(
        {"topic": "symptom", "phase": "ovulation", "cycle_day": 15,
         "recent_logs": [{"symptoms": symptoms}]},
        "What if I am having headache",
    )
    assert reply.startswith("For a mild headache")
    assert ("recent logs also mention headaches" in reply) is headache_logged
    for unrelated in ("cramp", "severity 0", "low_energy", "ovulation"):
        assert unrelated not in reply


@pytest.mark.asyncio
async def test_fallback_does_not_infer_absent_records_or_add_unrelated_forecast():
    from app.services.ai_provider import MockAIProvider

    provider = MockAIProvider()
    reply = await provider.generate_reply({"topic": "symptom"}, "Help with symptoms")
    assert "What symptom" in reply
    reply = await provider.generate_reply({"topic": "mood"}, "I feel low")
    assert "No mood logged" not in reply
    reply = await provider.generate_reply(
        {"topic": "wellness_general", "predicted_next_period": "2026-12-06"},
        "What can Care help me with?",
    )
    assert "2026-12-06" not in reply


@pytest.mark.asyncio
@pytest.mark.parametrize("use_fake_groq", [False, True])
async def test_mixed_symptoms_are_addressed_with_sharing_off(
    async_client, auth_headers, use_fake_groq
):
    provider_client = None
    if use_fake_groq:
        provider_client = _groq({
            "response": "You mentioned headaches and bloating. Which is bothering you more?",
            "followup": None,
            "therapy_profile": None,
        })
    result = await async_client.post(
        "/api/v1/care/interactions",
        headers=auth_headers,
        json={
            "intent": "wellness_help",
            "user_message": "What if I am having headache and bloating?",
            "consent_granted": False,
        },
    )
    assert result.status_code == 200, result.text
    data = result.json()
    assert data["is_ai_generated"] is use_fake_groq
    text = data["response_text"].lower()
    assert "headache" in text and "bloating" in text
    if provider_client is not None:
        payload = json.loads(
            provider_client.chat.completions.create.await_args.kwargs["messages"][1]["content"]
        )
        assert payload["topic"] == "symptom"
        assert "recent_logs" not in payload["context"]
        assert "recent_symptoms" not in payload["facts"]
