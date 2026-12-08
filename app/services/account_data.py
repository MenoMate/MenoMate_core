import uuid

import httpx
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models import (
    CareConsent,
    CareMemory,
    Cycle,
    DailyLog,
    Device,
    FertilityObservation,
    HealthCondition,
    HealthContext,
    Medication,
    PredictionLedger,
    PregnancyContext,
    Profile,
    ReproductiveAgingContext,
    SymptomLog,
    TherapySession,
)

# Application records owned by a user. Auth credentials and system tables
# are outside this archive. Dormant features may still have saved records.
USER_TABLES = (
    Profile.__table__,
    Cycle.__table__,
    DailyLog.__table__,
    HealthContext.__table__,
    HealthCondition.__table__,
    Medication.__table__,
    CareConsent.__table__,
    CareMemory.__table__,
    Device.__table__,
    TherapySession.__table__,
    PredictionLedger.__table__,
    FertilityObservation.__table__,
    PregnancyContext.__table__,
    ReproductiveAgingContext.__table__,
)


async def export_account_records(db: AsyncSession, user_id: uuid.UUID) -> dict:
    if db.get_bind().dialect.name == "postgresql":
        # Each table and its children reflect one snapshot, even if a device
        # syncs a change while the archive is being assembled.
        await db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))

    records = {}
    for table in USER_TABLES:
        rows = await db.execute(
            select(table).where(table.c.user_id == user_id).order_by(*table.primary_key.columns)
        )
        records[table.name] = [dict(row) for row in rows.mappings()]

    children = SymptomLog.__table__
    dates = DailyLog.__table__
    symptoms = await db.execute(
        select(children)
        .join(dates, children.c.daily_log_id == dates.c.id)
        .where(dates.c.user_id == user_id)
        .order_by(children.c.id)
    )
    records[children.name] = [dict(row) for row in symptoms.mappings()]
    return records


class AccountDeletionUnavailable(Exception):
    pass


async def ensure_auth_cascade(db: AsyncSession) -> None:
    if db.get_bind().dialect.name != "postgresql":
        raise AccountDeletionUnavailable
    # A legacy database with no auth FK must fail before the remote account
    # is deleted. PostgreSQL can then cascade the confirmed deletion atomically.
    cascade = await db.scalar(text('''
        SELECT EXISTS (
            SELECT 1 FROM pg_constraint
            WHERE contype = 'f' AND confdeltype = 'c'
            AND conrelid = to_regclass('public.profiles')
            AND confrelid = to_regclass('auth.users')
            AND conkey = ARRAY[
                (SELECT attnum FROM pg_attribute
                 WHERE attrelid = to_regclass('public.profiles') AND attname = 'user_id')
            ]
            AND confkey = ARRAY[
                (SELECT attnum FROM pg_attribute
                 WHERE attrelid = to_regclass('auth.users') AND attname = 'id')
            ]
        )
    '''))
    await db.rollback()
    if not cascade:
        raise AccountDeletionUnavailable


async def delete_auth_user(user_id: uuid.UUID) -> None:
    # Production profiles reference auth.users with ON DELETE CASCADE. A
    # successful hard delete removes login and owned records together, and
    # the FK prevents a previously issued access token from
    # recreating an application profile after deletion.
    secret = settings.SUPABASE_SERVICE_ROLE_KEY
    url = settings.SUPABASE_URL.rstrip("/")
    if secret is None or not secret.get_secret_value().strip() or not url.startswith("https://"):
        raise AccountDeletionUnavailable

    key = secret.get_secret_value().strip()
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            response = await client.request(
                "DELETE",
                f"{url}/auth/v1/admin/users/{user_id}",
                headers={"apikey": key, "Authorization": f"Bearer {key}"},
                json={"should_soft_delete": False},
            )
    except httpx.HTTPError:
        raise AccountDeletionUnavailable from None

    if response.is_success:
        return
    if response.status_code == 404:
        # A previous operation may have succeeded before the client received
        # its response. Accept only the explicit Auth error, never a proxy 404.
        try:
            body = response.json()
        except ValueError:
            body = None
        if isinstance(body, dict) and (body.get("error_code") or body.get("code")) == "user_not_found":
            return
    raise AccountDeletionUnavailable
