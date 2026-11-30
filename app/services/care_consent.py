"""Select saved records permitted in Care provider prompts and reply cards."""

from app.services.care_topics import (
    CYCLE_STATUS, MOOD, PATTERN_SUMMARY, PREDICTION, SYMPTOM, THERAPY,
    WELLNESS_GENERAL,
)

_CYCLES = frozenset({"cycles"})
_LOGS = frozenset({"daily_logs"})
_DEVICES = frozenset({"device_history"})
_MEMORIES = frozenset({"memories"})
_CYCLE_LOGS = _CYCLES | _LOGS
_LOG_DEVICES = _LOGS | _DEVICES

_PHASE = ("cycle_day", "phase")
_FORECAST = (*_PHASE, "is_bleeding", "predicted_next_period", "prediction_confidence")
_PAIN = ("today_pain", "recent_pain_avg")
_SYMPTOMS = ("frequent_symptoms", "recent_symptoms", "symptom_severities", "logs_count")
_TOPIC_FIELDS = {
    CYCLE_STATUS: {_CYCLES: _FORECAST},
    PREDICTION: {
        _CYCLES: (*_FORECAST, "days_until_next_period", "prediction_source",
                  "recent_cycle_lengths", "usual_cycle_length"),
    },
    WELLNESS_GENERAL: {_CYCLES: _FORECAST, _LOGS: ("recent_pain_avg",)},
    SYMPTOM: {_CYCLES: _PHASE, _LOGS: (*_PAIN, *_SYMPTOMS, "recent_logs")},
    MOOD: {_CYCLES: _PHASE, _LOGS: (*_PAIN, "recent_mood", "recent_logs")},
    PATTERN_SUMMARY: {
        _CYCLES: (*_FORECAST, "recent_cycle_lengths", "usual_cycle_length",
                  "completed_cycle_count", "incomplete_cycle_count"),
        _LOGS: ("frequent_symptoms", "recent_pain_avg"),
        _CYCLE_LOGS: ("pain_trend", "tracking_completeness"),
        _DEVICES: ("recent_therapy_sessions", "device_preference_summary"),
        _MEMORIES: ("memories",),
    },
    THERAPY: {
        _CYCLES: _PHASE,
        _LOGS: ("current_pain", "recent_pain_avg"),
        _DEVICES: ("has_history", "recent_therapy_sessions"),
        _LOG_DEVICES: ("recommendation", "band_evidence", "recent_pattern"),
    },
}

_PAIN_TREND = ("recent_avg_pain", "previous_avg_pain", "delta", "direction",
               "recent_count", "previous_count")
_BAND_FIELDS = ("preferred_profile", "successful_sessions", "total_sessions")
_BANDS = ("mild_pain", "moderate_pain", "severe_pain")
_INSIGHT_FIELDS = {
    "frequent_symptom": (_LOGS, ("occurrences", "logged_days", "avg_severity")),
    "cycle_day_pattern": (_CYCLE_LOGS, ("cycles_with_symptom", "tracked_cycles", "observed_cycles")),
    "pain_trend": (_CYCLE_LOGS, _PAIN_TREND),
    "mood_pain_cooccurrence": (_LOGS, ("mood", "cooccurring_days", "avg_pain")),
    "device_preference": (_DEVICES, ("total_sessions", "confirmed_completed", "mode_selections")),
    "session_feedback_pattern": (_DEVICES, ("helpful_sessions", "sessions_with_feedback")),
}


def _scalar(value):
    return isinstance(value, (str, int, float, bool)) or value is None


def _scalars(value, keys):
    if not isinstance(value, dict):
        return {}
    return {key: value[key] for key in keys if key in value and _scalar(value[key])}


def _items(value):
    return value if isinstance(value, list) else []


def _records(value, fields):
    return [_scalars(item, fields) for item in _items(value) if isinstance(item, dict)]


def _logs(value, *, include_details):
    logs = []
    for item in _items(value):
        if not isinstance(item, dict):
            continue
        fields = ("date", "pain", "mood", "discharge", "flow") if include_details else ("mood", "pain")
        log = _scalars(item, fields)
        log["moods"] = [mood for mood in _items(item.get("moods")) if isinstance(mood, str)]
        if include_details:
            log["symptoms"] = _records(item.get("symptoms"), ("type", "severity"))
        logs.append(log)
    return logs


def project_care_insights(value, allowed, *, include_card_details=False):
    allowed = frozenset(allowed)
    fields = ("insight_type", "title", "explanation", "time_period", "confidence")
    if include_card_details:
        fields += ("insight_id", "caveat")
    insights = []
    for item in _items(value):
        if not isinstance(item, dict) or not isinstance(item.get("insight_type"), str):
            continue
        rule = _INSIGHT_FIELDS.get(item["insight_type"])
        if rule is None or not rule[0] <= allowed:
            continue
        # Generated descriptions are scoped by insight type. The shared
        # completeness object and source record identifiers stay internal.
        insight = _scalars(item, fields)
        insight["supporting_counts"] = _scalars(item.get("supporting_counts"), rule[1])
        insights.append(insight)
    return insights


def _project(values, topic, allowed):
    result = {}
    for required, fields in _TOPIC_FIELDS.get(topic, {}).items():
        if not required <= allowed:
            continue
        for key in fields:
            if key not in values:
                continue
            value = values[key]
            if key == "recent_logs":
                result[key] = _logs(value, include_details=topic == SYMPTOM)
            elif key in ("recent_pattern", "band_evidence") and isinstance(value, dict):
                result[key] = {band: _scalars(value[band], _BAND_FIELDS)
                               for band in _BANDS if band in value}
            elif key == "recommendation":
                result[key] = _scalars(value, ("profile", "pain_score")) or None
            elif key == "recent_therapy_sessions":
                result[key] = _records(value, ("profile", "pain_before", "pain_after"))
            elif key == "device_preference_summary":
                result[key] = _scalars(value, ("total_sessions", "confirmed_completed_sessions"))
            elif key == "memories":
                result[key] = _records(value, ("category", "key", "value"))
            elif key == "tracking_completeness":
                result[key] = _scalars(value, ("logged_days", "window_days", "coverage_ratio",
                                               "complete_cycles", "incomplete_cycles", "pain_logged_days"))
            elif key == "pain_trend":
                result[key] = _scalars(value, _PAIN_TREND) or None
            elif key == "symptom_severities":
                result[key] = _scalars(value, ("cramps", "headache", "back_pain", "nausea",
                                               "bloating", "low_energy", "breast_tenderness",
                                               "acne", "sleep_difficulty", "appetite_change", "dizziness"))
            elif key in ("recent_cycle_lengths", "frequent_symptoms", "recent_symptoms"):
                result[key] = [item for item in _items(value) if _scalar(item)]
            elif _scalar(value):
                result[key] = value
    if topic == PATTERN_SUMMARY and "insights" in values:
        insights = project_care_insights(values["insights"], allowed)
        if insights:
            result["insights"] = insights
    return result


def apply_care_consent_filter(context, facts, *, consent_granted, allowed_categories=None):
    topic = context.get("topic")
    metadata = _scalars(context, ("intent", "topic"))
    if not consent_granted:
        return {**metadata, "consent_granted": False}, {"consent_granted": False}
    allowed = frozenset(allowed_categories or ())
    return {**metadata, **_project(context, topic, allowed)}, _project(facts, topic, allowed)
