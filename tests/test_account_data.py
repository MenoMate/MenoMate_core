from datetime import date

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import select

from app.core.config import settings
from app.models import DailyLog, Profile, SymptomLog
from tests.conftest import ANOTHER_USER_ID, TEST_USER_ID


@pytest.mark.asyncio
async def test_account_export_is_scoped_and_includes_children(async_client, auth_headers, db_session):
    for user, label in [(TEST_USER_ID, "Mine"), (ANOTHER_USER_ID, "Other")]:
        db_session.add(Profile(user_id=user, name=label))
        await db_session.flush()
        await db_session.execute(
            DailyLog.__table__.insert().values(
                user_id=user, log_date=date(2000, 2, 3),
                notes=f"{label} daily note", daily_impact="major",
            )
        )
        log_id = await db_session.scalar(select(DailyLog.id).where(DailyLog.user_id == user))
        db_session.add(SymptomLog(daily_log_id=log_id, symptom_type="cramps", severity=3))
    await db_session.commit()

    assert (await async_client.get("/api/v1/account/export")).status_code == 401
    res = await async_client.get("/api/v1/account/export", headers=auth_headers)
    assert res.status_code == 200
    assert res.headers["cache-control"] == "no-store"
    records = res.json()["records"]
    assert [row["name"] for row in records["profiles"]] == ["Mine"]
    assert [row["notes"] for row in records["daily_logs"]] == ["Mine daily note"]
    assert records["daily_logs"][0]["daily_impact"] == "major"
    assert [row["daily_log_id"] for row in records["symptom_logs"]] == [records["daily_logs"][0]["id"]]
    assert "care_consents" in records


@pytest.fixture
def verified_cascade(monkeypatch):
    async def verify(_):
        # Production uses PostgreSQL and a validated Auth FK. This fixture
        # stands in for it when exercising the Auth transport with SQLite.
        return

    monkeypatch.setattr("app.api.v1.account.ensure_auth_cascade", verify)


@pytest.mark.asyncio
async def test_delete_account_targets_only_the_authenticated_user(
    async_client, auth_headers, monkeypatch, verified_cascade
):
    assert (await async_client.delete("/api/v1/account")).status_code == 401
    monkeypatch.setattr(settings, "SUPABASE_SERVICE_ROLE_KEY", None)
    assert (await async_client.delete("/api/v1/account", headers=auth_headers)).status_code == 503

    requests = []

    def fake_admin(request):
        requests.append(request)
        return httpx.Response(200, json={})

    original_client = httpx.AsyncClient
    monkeypatch.setattr(
        "app.services.account_data.httpx.AsyncClient",
        lambda **kwargs: original_client(transport=httpx.MockTransport(fake_admin), **kwargs),
    )
    monkeypatch.setattr(settings, "SUPABASE_SERVICE_ROLE_KEY", SecretStr("synthetic-test-key"))
    res = await async_client.request(
        "DELETE", "/api/v1/account", headers=auth_headers,
        json={"user_id": str(ANOTHER_USER_ID)},
    )
    assert res.status_code == 204
    assert len(requests) == 1
    request = requests[0]
    assert request.url.path == f"/auth/v1/admin/users/{TEST_USER_ID}"
    assert request.headers["apikey"] == "synthetic-test-key"
    assert b'"should_soft_delete":false' in request.content


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "upstream_status, upstream_body, expected",
    [(404, {"error_code": "user_not_found"}, 204), (404, {}, 503), (500, {}, 503)],
)
async def test_delete_does_not_claim_success_for_unknown_failures(
    async_client, auth_headers, monkeypatch, upstream_status, upstream_body, expected, verified_cascade
):
    original_client = httpx.AsyncClient
    monkeypatch.setattr(
        "app.services.account_data.httpx.AsyncClient",
        lambda **kwargs: original_client(
            transport=httpx.MockTransport(
                lambda _: httpx.Response(upstream_status, json=upstream_body)
            ),
            **kwargs,
        ),
    )
    monkeypatch.setattr(settings, "SUPABASE_SERVICE_ROLE_KEY", SecretStr("synthetic-test-key"))
    assert (await async_client.delete("/api/v1/account", headers=auth_headers)).status_code == expected


@pytest.mark.asyncio
async def test_delete_refuses_databases_without_auth_cascade(async_client, auth_headers, monkeypatch):
    async def must_not_delete(_):
        pytest.fail("Must not delete Auth if local cascade cannot be verified")

    monkeypatch.setattr("app.api.v1.account.delete_auth_user", must_not_delete)
    res = await async_client.delete("/api/v1/account", headers=auth_headers)
    assert res.status_code == 503
