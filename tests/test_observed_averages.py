from datetime import datetime, timezone

import pytest

import app.services.timezone as tzmod


@pytest.mark.asyncio
async def test_observed_averages_and_configured_prediction_have_separate_bases(
    async_client, auth_headers, monkeypatch,
):
    instant = datetime(2026, 10, 10, 10, tzinfo=timezone.utc)
    monkeypatch.setattr(tzmod, "_utcnow", lambda: instant)
    profile = await async_client.patch(
        "/api/v1/profile", headers=auth_headers,
        json={"timezone": "Asia/Kolkata", "usual_cycle_days": 31, "usual_period_days": 9},
    )
    assert profile.status_code == 200, profile.text

    async def current():
        response = await async_client.get("/api/v1/cycles/current", headers=auth_headers)
        assert response.status_code == 200, response.text
        return response.json()

    empty = await current()
    assert empty["average_cycle_length"] is None
    assert empty["average_period_length"] is None
    first = await async_client.post(
        "/api/v1/cycles", headers=auth_headers, json={"period_start": "2026-09-01"},
    )
    assert first.status_code == 201, first.text
    sparse = await current()
    assert sparse["average_cycle_length"] is None
    assert sparse["average_period_length"] is None
    assert sparse["predicted_cycle_length"] == 31
    assert sparse["prediction_source"] == "usual_cycle"

    end = await async_client.post(
        "/api/v1/cycles/current/end", headers=auth_headers, json={"period_end": "2026-09-04"},
    )
    assert end.status_code == 200, end.text
    completed = await current()
    assert completed["average_cycle_length"] is None
    assert completed["average_period_length"] == 4

    second = await async_client.post(
        "/api/v1/cycles", headers=auth_headers, json={"period_start": "2026-10-01"},
    )
    assert second.status_code == 201, second.text
    observed = await current()
    assert observed["average_cycle_length"] == 30
    assert observed["average_period_length"] == 4
    assert observed["predicted_cycle_length"] == 30
    assert observed["prediction_source"] == "history"

    history = await async_client.get("/api/v1/summary/history", headers=auth_headers)
    assert history.status_code == 200, history.text
    assert history.json()["average_cycle_length"] == 30
    assert history.json()["average_period_length"] == 4
