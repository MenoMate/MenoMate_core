import uuid
from datetime import date, timedelta
from typing import List, Optional
from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy import delete, desc, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import get_current_user
from app.db.session import get_db
from app.models.cycle import Cycle
from app.models.profile import Profile
from app.models.prediction_ledger import PredictionLedger
from app.schemas.cycle import (
    CurrentCycleResponse,
    CycleCreate,
    CycleResponse,
    CycleUpdate,
)
from app.services.cycle_calculator import calculate_period_length
from app.services.prediction_ledger import resolve_for_new_start
from app.services.profile import get_or_create_profile
from app.services.summary import get_current_cycle_summary
from app.services.timezone import user_today, user_today_for

router = APIRouter(prefix="/cycles", tags=["Cycles"])


def _to_cycle_response(cycle: Cycle) -> CycleResponse:
    p_len = calculate_period_length(cycle)
    return CycleResponse(
        id=cycle.id,
        user_id=cycle.user_id,
        period_start=cycle.period_start,
        period_end=cycle.period_end,
        period_length_days=p_len,
        created_at=cycle.created_at,
        updated_at=cycle.updated_at,
    )


async def check_cycle_overlap(
    db: AsyncSession,
    user_id: uuid.UUID,
    period_start: date,
    period_end: Optional[date],
    exclude_cycle_id: Optional[int] = None,
    today: Optional[date] = None,
) -> None:
    stmt = select(Cycle).where(Cycle.user_id == user_id)
    if exclude_cycle_id is not None:
        stmt = stmt.where(Cycle.id != exclude_cycle_id)
    res = await db.execute(stmt)
    existing_cycles = res.scalars().all()

    # Open-ended ranges are bounded by the caller's user-local today;
    # callers must pass it (never fall back to server-local date here).
    if today is None:
        today = await user_today_for(db, user_id)
    effective_end = period_end or today
    for ec in existing_cycles:
        ec_effective_end = ec.period_end or today
        if period_start == ec.period_start:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"A period already exists starting on {period_start}.",
            )
        if max(period_start, ec.period_start) <= min(effective_end, ec_effective_end):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Specified period range ({period_start} to {period_end or 'ongoing'}) overlaps with existing period ({ec.period_start} to {ec.period_end or 'ongoing'}).",
            )


@router.get(
    "/current",
    response_model=CurrentCycleResponse,
    summary="Get active cycle status, current day, bleeding state, and next period prediction",
)
async def get_current_cycle(
    current_user_id: uuid.UUID = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> CurrentCycleResponse:
    today = await user_today_for(db, current_user_id)
    summary = await get_current_cycle_summary(db, current_user_id, today=today)
    # Persist the ledger snapshot flushed by the summary service.
    await db.commit()
    return CurrentCycleResponse(
        has_data=summary["has_data"],
        current_cycle_day=summary["current_cycle_day"],
        phase=summary["phase"],
        is_bleeding=summary["is_bleeding"],
        is_ongoing=summary.get("is_ongoing", False),
        active_cycle_id=summary.get("active_cycle_id"),
        latest_period_start=summary.get("latest_period_start"),
        latest_period_end=summary.get("latest_period_end"),
        predicted_cycle_length=summary.get("predicted_cycle_length"),
        predicted_next_period=summary["predicted_next_period"],
        days_until_next_period=summary["days_until_next_period"],
        prediction_status=summary.get("prediction_status"),
        prediction_confidence=summary["prediction_confidence"],
        prediction_source=summary.get("prediction_source"),
        average_cycle_length=summary["average_cycle_length"],
        average_period_length=summary["average_period_length"],
    )


@router.post(
    "/current/end",
    response_model=CycleResponse,
    summary="End the active ongoing menstrual period for the current user",
)
async def end_current_cycle(
    payload: Optional[CycleUpdate] = None,
    current_user_id: uuid.UUID = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> CycleResponse:
    # Retrospective "ended today" uses the USER's local today.
    today = await user_today_for(db, current_user_id)
    end_date = payload.period_end if (payload and payload.period_end) else today

    # 1. Look for ongoing period with period_end IS NULL
    stmt = (
        select(Cycle)
        .where(Cycle.user_id == current_user_id, Cycle.period_end.is_(None))
        .order_by(desc(Cycle.period_start))
    )
    res = await db.execute(stmt)
    cycle = res.scalar_one_or_none()

    # 2. If none with null period_end, look for active period where period_end >= today
    if not cycle:
        stmt2 = (
            select(Cycle)
            .where(
                Cycle.user_id == current_user_id,
                Cycle.period_start <= today,
                Cycle.period_end >= today,
            )
            .order_by(desc(Cycle.period_start))
        )
        res2 = await db.execute(stmt2)
        cycle = res2.scalar_one_or_none()

    if not cycle:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No active ongoing period found to end.",
        )

    if end_date < cycle.period_start:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="period_end cannot be prior to period_start",
        )

    if end_date > today:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="period_end cannot be in the future",
        )

    if (end_date - cycle.period_start).days > 30:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="period duration cannot exceed 30 days",
        )

    await check_cycle_overlap(
        db=db,
        user_id=current_user_id,
        period_start=cycle.period_start,
        period_end=end_date,
        exclude_cycle_id=cycle.id,
        today=today,
    )

    cycle.period_end = end_date
    await db.commit()
    await db.refresh(cycle)
    return _to_cycle_response(cycle)


@router.get(
    "",
    response_model=List[CycleResponse],
    summary="List all logged menstrual periods for user",
)
async def list_cycles(
    current_user_id: uuid.UUID = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> List[CycleResponse]:
    stmt = (
        select(Cycle)
        .where(Cycle.user_id == current_user_id)
        .order_by(desc(Cycle.period_start))
    )
    res = await db.execute(stmt)
    cycles = res.scalars().all()
    return [_to_cycle_response(c) for c in cycles]


@router.post(
    "",
    response_model=CycleResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Log a new menstrual period occurrence",
)
async def create_cycle(
    payload: CycleCreate,
    current_user_id: uuid.UUID = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> CycleResponse:
    # Ensure profile exists
    profile = await get_or_create_profile(db, current_user_id)
    today = user_today(profile.timezone)

    # User-local bounds. period_start keeps the intentional +1 day
    # display-only tolerance (existing tested behavior), anchored to the
    # USER's local today instead of the server date. period_end is strict:
    # never beyond the user's local today (spec: no future dates).
    # (The schema validator keeps a coarse server-relative guard for
    # clock variance; these are the precise checks.)
    if payload.period_start > today + timedelta(days=1):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="period_start cannot be in the future",
        )
    if payload.period_end is not None and payload.period_end > today:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="period_end cannot be in the future",
        )

    # Check if user already has an active ongoing period with period_end IS NULL
    stmt_ongoing = select(Cycle).where(
        Cycle.user_id == current_user_id,
        Cycle.period_end.is_(None),
    )
    res_ongoing = await db.execute(stmt_ongoing)
    ongoing_cycle = res_ongoing.scalar_one_or_none()
    if ongoing_cycle:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"An active period starting on {ongoing_cycle.period_start} is already in progress. Please mark it as ended before logging a new period.",
        )

    # If a period already exists with this exact start date, reopen or update it
    stmt_same = select(Cycle).where(
        Cycle.user_id == current_user_id,
        Cycle.period_start == payload.period_start,
    )
    res_same = await db.execute(stmt_same)
    existing_same = res_same.scalar_one_or_none()
    if existing_same:
        existing_same.period_end = payload.period_end
        await db.commit()
        await db.refresh(existing_same)
        return _to_cycle_response(existing_same)

    # If previous period ended on this same start date (e.g. earlier today),
    # adjust previous cycle's end date to yesterday to prevent boundary day collision
    stmt_prev = select(Cycle).where(
        Cycle.user_id == current_user_id,
        Cycle.period_start < payload.period_start,
        Cycle.period_end == payload.period_start,
    )
    res_prev = await db.execute(stmt_prev)
    prev_cycle = res_prev.scalar_one_or_none()
    if prev_cycle:
        prev_cycle.period_end = payload.period_start - timedelta(days=1)
        await db.flush()

    # Overlapping period check
    await check_cycle_overlap(
        db=db,
        user_id=current_user_id,
        period_start=payload.period_start,
        period_end=payload.period_end,
        today=today,
    )

    cycle = Cycle(
        user_id=current_user_id,
        period_start=payload.period_start,
        period_end=payload.period_end,
    )
    db.add(cycle)
    try:
        await db.commit()
        await db.refresh(cycle)
    except IntegrityError:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A period starting on this date already exists for this user.",
        )
    # A newly logged start resolves the open ledger prediction anchored
    # before it (observational only; never affects the logged cycle).
    await resolve_for_new_start(db, current_user_id, cycle.period_start)
    await db.commit()
    return _to_cycle_response(cycle)


async def _repair_ledger_after_start_correction(db, user_id, old_start):
    # A removed start cannot anchor a valid forecast. Retarget forecasts
    # that used it as the observed outcome to the next remaining start.
    await db.flush()
    scope = PredictionLedger.user_id == user_id
    await db.execute(delete(PredictionLedger).where(scope, PredictionLedger.basis_start == old_start))
    affected = await db.scalars(
        select(PredictionLedger).where(scope, PredictionLedger.resolved_actual_start == old_start)
    )
    entries = affected.all()
    if not entries:
        return
    starts = (await db.scalars(
        select(Cycle.period_start).where(Cycle.user_id == user_id).order_by(Cycle.period_start)
    )).all()
    for entry in entries:
        actual = next((start for start in starts if start > entry.basis_start), None)
        entry.resolved_actual_start = actual
        entry.error_days = (
            (actual - entry.predicted_next_period).days
            if actual is not None and entry.predicted_next_period is not None else None
        )


@router.delete("/{cycle_id}", status_code=204, summary="Remove a recorded period")
async def delete_cycle(
    cycle_id: int,
    current_user_id: uuid.UUID = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    cycle = await db.scalar(
        select(Cycle).where(Cycle.id == cycle_id, Cycle.user_id == current_user_id)
    )
    if cycle is None:
        raise HTTPException(status_code=404, detail="Cycle period not found")
    old_start = cycle.period_start
    await db.delete(cycle)
    await _repair_ledger_after_start_correction(db, current_user_id, old_start)
    await db.commit()
    return Response(status_code=204)


@router.patch(
    "/{cycle_id}",
    response_model=CycleResponse,
    summary="Update or close an ongoing period occurrence",
    description="Updates a period record. Pass period_end=null explicitly in JSON to reopen an ongoing bleeding period.",
)
async def update_cycle(
    cycle_id: int,
    payload: CycleUpdate,
    current_user_id: uuid.UUID = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> CycleResponse:
    stmt = select(Cycle).where(
        Cycle.id == cycle_id,
        Cycle.user_id == current_user_id,
    )
    res = await db.execute(stmt)
    cycle = res.scalar_one_or_none()

    if not cycle:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Cycle period not found")

    old_start = cycle.period_start
    fields_set = payload.model_fields_set
    if "period_start" in fields_set and payload.period_start is None:
        raise HTTPException(status_code=422, detail="period_start is required")

    new_start = payload.period_start if "period_start" in fields_set else cycle.period_start
    new_end = payload.period_end if "period_end" in fields_set else cycle.period_end

    if new_end and new_end < new_start:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="period_end cannot be prior to period_start",
        )
    if new_end and (new_end - new_start).days > 30:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="period duration cannot exceed 30 days",
        )

    # Exact user-local bounds for explicitly supplied dates (start keeps
    # the intentional +1 day display-only tolerance, anchored to the
    # user's local today; end is strict), and user-local open-ended
    # overlap bounds in all cases.
    profile = await get_or_create_profile(db, current_user_id)
    today = user_today(profile.timezone)

    if "period_start" in fields_set and new_start > today + timedelta(days=1):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="period_start cannot be in the future",
        )
    if "period_end" in fields_set and new_end and new_end > today:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="period_end cannot be in the future",
        )

    # Check overlap with other periods for this user
    await check_cycle_overlap(
        db=db,
        user_id=current_user_id,
        period_start=new_start,
        period_end=new_end,
        exclude_cycle_id=cycle_id,
        today=today,
    )

    if "period_start" in fields_set:
        cycle.period_start = payload.period_start
    if "period_end" in fields_set:
        cycle.period_end = payload.period_end

    try:
        if cycle.period_start != old_start:
            await _repair_ledger_after_start_correction(db, current_user_id, old_start)
        await db.commit()
        await db.refresh(cycle)
    except IntegrityError:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A period starting on this date already exists for this user.",
        )
    return _to_cycle_response(cycle)
