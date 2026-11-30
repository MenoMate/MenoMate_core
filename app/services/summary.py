import uuid
from collections import Counter
from datetime import date, timedelta
from typing import Any, Dict, List, Optional
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.cycle import Cycle
from app.models.daily_log import DailyLog
from app.models.profile import Profile
from app.models.symptom_log import SymptomLog
from app.services.cycle_calculator import (
    calculate_cycle_lengths,
    calculate_period_length,
    estimate_phase,
    predict_next_cycle,
)
from app.services.prediction_ledger import maybe_record_served_prediction
from app.services.timezone import user_today, user_today_for


def _observed_period_lengths(periods: List[Cycle], today: date) -> List[int]:
    return [
        length
        for period in periods
        if period.period_end is not None and period.period_start <= period.period_end <= today
        if (length := calculate_period_length(period)) is not None
    ]


async def get_current_cycle_summary(
    db: AsyncSession,
    user_id: uuid.UUID,
    today: Optional[date] = None,
) -> Dict[str, Any]:
    # 1. Fetch user profile first: the stored IANA timezone defines the
    # authoritative user-local "today" when the caller passes none.
    profile_stmt = select(Profile).where(Profile.user_id == user_id)
    profile_res = await db.execute(profile_stmt)
    profile = profile_res.scalar_one_or_none()
    if today is None:
        today = user_today(profile.timezone if profile else None)
    usual_cycle = profile.usual_cycle_days if profile else None
    usual_period = profile.usual_period_days if profile else 5

    # 2. Fetch all user periods ordered by start date ascending
    cycles_stmt = select(Cycle).where(Cycle.user_id == user_id).order_by(Cycle.period_start.asc())
    cycles_res = await db.execute(cycles_stmt)
    all_periods: List[Cycle] = list(cycles_res.scalars().all())

    # 3. Calculate completed cycle lengths & prediction
    # Rule B: only observed periods (period_start <= today) train prediction.
    cycle_lengths = calculate_cycle_lengths(all_periods, today=today)
    prediction = predict_next_cycle(
        completed_cycle_lengths=cycle_lengths,
        usual_cycle_days=usual_cycle,
    )
    predicted_length = prediction.predicted_cycle_length
    confidence = prediction.confidence
    source = prediction.source

    # 4. Determine latest period and current state
    if not all_periods:
        return {
            "has_data": False,
            "current_cycle_day": None,
            "phase": "unknown",
            "is_bleeding": False,
            "is_ongoing": False,
            "active_cycle_id": None,
            "latest_period_start": None,
            "latest_period_end": None,
            "predicted_cycle_length": None,
            "predicted_next_period": None,
            "days_until_next_period": None,
            "prediction_status": None,
            "prediction_confidence": "insufficient_data",
            "prediction_source": "insufficient_data",
            "average_cycle_length": None,
            "average_period_length": None,
            "today_log": None,
            "recent_pain_avg": None,
            "frequent_symptoms": [],
        }

    started_periods = [p for p in all_periods if p.period_start <= today]
    future_periods = [p for p in all_periods if p.period_start > today]

    period_durations = _observed_period_lengths(started_periods, today)
    avg_period_len = round(sum(period_durations) / len(period_durations)) if period_durations else None
    phase_period_len = avg_period_len if avg_period_len is not None else (usual_period or 5)

    # Check for active ongoing cycle (period_end is None and started <= today)
    ongoing_period = next((p for p in reversed(all_periods) if p.period_end is None and p.period_start <= today), None)
    is_ongoing = ongoing_period is not None
    active_cycle_id = ongoing_period.id if ongoing_period else None

    if ongoing_period:
        active_period = ongoing_period
        is_bleeding = True
        current_cycle_day = (today - active_period.period_start).days + 1
        latest_period_start = active_period.period_start
        latest_period_end = None
    elif started_periods:
        active_period = started_periods[-1]
        is_bleeding = False  # Completed/ended period
        current_cycle_day = (today - active_period.period_start).days + 1
        latest_period_start = active_period.period_start
        latest_period_end = active_period.period_end
    else:
        active_period = None
        is_bleeding = False
        current_cycle_day = None
        latest_period_start = None
        latest_period_end = None

    if active_period:
        if future_periods:
            predicted_next_period = future_periods[0].period_start
            days_until_next_period = (predicted_next_period - today).days
            confidence = "high"
            source = "user_logged"
            # Future user-logged date is display-only; it is upcoming by definition.
            prediction_status = "upcoming" if days_until_next_period != 0 else "today"
        elif predicted_length is not None:
            predicted_next_period = active_period.period_start + timedelta(days=predicted_length)
            raw_days = (predicted_next_period - today).days
            # Rule F: never expose negative countdown.
            # Clamp to 0 and use neutral awaiting_next_start status.
            if raw_days > 0:
                days_until_next_period = raw_days
                prediction_status = "upcoming"
            elif raw_days == 0:
                days_until_next_period = 0
                prediction_status = "today"
            else:
                days_until_next_period = 0
                prediction_status = "awaiting_next_start"
        else:
            predicted_next_period = None
            days_until_next_period = None
            prediction_status = None

        phase = estimate_phase(
            cycle_day=current_cycle_day,
            cycle_length=predicted_length,
            is_bleeding=is_bleeding,
            period_length=phase_period_len,
        )
    else:
        # Only future periods exist (e.g., period start logged for tomorrow)
        first_future = future_periods[0]
        is_bleeding = False
        current_cycle_day = None
        phase = "unknown"
        latest_period_start = first_future.period_start
        latest_period_end = first_future.period_end
        predicted_next_period = first_future.period_start
        days_until_next_period = (predicted_next_period - today).days
        prediction_status = "upcoming" if days_until_next_period != 0 else "today"
        confidence = "high"
        source = "user_logged"

    avg_cycle_len = round(sum(cycle_lengths) / len(cycle_lengths)) if cycle_lengths else None

    # Phase 3 instrumentation (observational only): snapshot the served model
    # prediction into the ledger. Never alters the computed summary. The
    # serving route commits; non-model sources and empty states record nothing.
    if active_period is not None:
        await maybe_record_served_prediction(
            db,
            user_id,
            predicted_at=today,
            predicted_cycle_length=predicted_length,
            predicted_next_period=predicted_next_period,
            confidence=confidence,
            source=source,
            basis_start=active_period.period_start,
            basis_intervals=len(cycle_lengths),
            variability=prediction.variability_std_dev,
            basis_usual=usual_cycle,
        )

    # 5. Fetch today's daily log
    today_log_stmt = (
        select(DailyLog)
        .where(DailyLog.user_id == user_id, DailyLog.log_date == today)
        .options(selectinload(DailyLog.symptoms))
    )
    today_log_res = await db.execute(today_log_stmt)
    today_log = today_log_res.scalar_one_or_none()

    # 6. Fetch recent logs (past 14 days) for pain average and frequent symptoms
    recent_cutoff = today - timedelta(days=14)
    recent_logs_stmt = (
        select(DailyLog)
        .where(DailyLog.user_id == user_id, DailyLog.log_date >= recent_cutoff)
        .options(selectinload(DailyLog.symptoms))
    )
    recent_logs_res = await db.execute(recent_logs_stmt)
    recent_logs: List[DailyLog] = list(recent_logs_res.scalars().all())

    recent_pain_avg = None
    if recent_logs:
        # Unset (None) pain is not an observation: mood-only days must not
        # drag the average down. Explicit 0 stays a valid observation.
        pains = [log.pain for log in recent_logs if log.pain is not None]
        if pains:
            recent_pain_avg = round(sum(pains) / len(pains), 1)

    symptom_counter: Counter = Counter()
    for log in recent_logs:
        for s in log.symptoms:
            symptom_counter[s.symptom_type] += 1
    frequent_symptoms = [item[0] for item in symptom_counter.most_common(5)]

    return {
        "has_data": True,
        "current_cycle_day": current_cycle_day,
        "phase": phase,
        "is_bleeding": is_bleeding,
        "is_ongoing": is_ongoing,
        "active_cycle_id": active_cycle_id,
        "latest_period_start": latest_period_start,
        "latest_period_end": latest_period_end,
        "predicted_cycle_length": predicted_length,
        "predicted_next_period": predicted_next_period,
        "days_until_next_period": days_until_next_period,
        "prediction_status": prediction_status,
        "prediction_confidence": confidence,
        "prediction_source": source,
        "average_cycle_length": avg_cycle_len,
        "average_period_length": avg_period_len,
        "today_log": today_log,
        "recent_pain_avg": recent_pain_avg,
        "frequent_symptoms": frequent_symptoms,
    }


async def get_history_summary(
    db: AsyncSession,
    user_id: uuid.UUID,
    today: Optional[date] = None,
) -> Dict[str, Any]:
    if today is None:
        today = await user_today_for(db, user_id)
    # Fetch all periods sorted ascending
    stmt = select(Cycle).where(Cycle.user_id == user_id).order_by(Cycle.period_start.asc())
    res = await db.execute(stmt)
    periods: List[Cycle] = list(res.scalars().all())

    # Build historical period list with cycle length and period length
    # Display includes all logged periods (including future display-only),
    # but prediction training / averages use observed periods only (Rule B).
    history_entries = []
    cycle_lengths = calculate_cycle_lengths(periods, today=today)
    
    for i, p in enumerate(periods):
        p_len = calculate_period_length(p)
        c_len = None
        if i < len(periods) - 1:
            c_len = (periods[i + 1].period_start - p.period_start).days
        history_entries.append({
            "id": p.id,
            "period_start": p.period_start,
            "period_end": p.period_end,
            "period_length_days": p_len,
            "cycle_length_days": c_len,
        })

    # Historical periods ordered newest first for presentation
    history_entries.reverse()

    # All-time symptom frequency
    symptoms_stmt = (
        select(SymptomLog.symptom_type)
        .join(DailyLog, SymptomLog.daily_log_id == DailyLog.id)
        .where(DailyLog.user_id == user_id)
    )
    symp_res = await db.execute(symptoms_stmt)
    all_symp_types = symp_res.scalars().all()
    symptom_counts = dict(Counter(all_symp_types).most_common())

    avg_cycle = round(sum(cycle_lengths) / len(cycle_lengths), 1) if cycle_lengths else None
    period_lens = _observed_period_lengths(periods, today)
    avg_period = round(sum(period_lens) / len(period_lens), 1) if period_lens else None

    # Variability std dev
    pred = predict_next_cycle(cycle_lengths)
    variability = pred.variability_std_dev

    return {
        "total_periods_logged": len(periods),
        "average_cycle_length": avg_cycle,
        "average_period_length": avg_period,
        "cycle_variability_std_dev": variability,
        "history": history_entries,
        "symptom_frequencies": symptom_counts,
    }
