"""Validate and resolve explicit forecasts using stored, dated provider closes."""
import logging
import operator
from collections import defaultdict
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from . import market_data

logger = logging.getLogger(__name__)
ONE_DAY = timedelta(days=1)
MINIMUM_DISTANCE = Decimal("0.0025")
THRESHOLD_DIRECTIONS = {"above": operator.gt, "below": operator.lt}
RULES = {"any_close_in_window", "close_on_check_by", "close_on_window_end"}


def _market(instrument: str) -> str:
    if instrument.startswith("Nifty ") or instrument in market_data.INDIAN_EQUITIES:
        return "India"
    if instrument in market_data.US_EQUITIES:
        return "US"
    return instrument


def _latest_close(instrument: str, quotes: dict, today: date) -> tuple:
    closes = market_data.daily_closes(instrument, quotes.get(instrument))
    day = max((day for day in closes if day <= today), default=None)
    return day, closes.get(day)


def validate_prediction(item: dict, today: date, quotes: dict) -> dict:
    """Return the fields to persist, or raise ValueError with the rejection reason."""
    if not isinstance(item, dict) or not isinstance(item.get("claim"), str):
        raise ValueError("invalid claim")
    claim = item["claim"].strip()
    instrument, direction, rule = (item.get(key) for key in ("instrument", "direction", "rule"))
    if not 12 <= len(claim) <= 300 or not isinstance(instrument, str) or instrument not in market_data.TICKERS:
        raise ValueError("invalid claim or instrument")
    if direction not in ("above", "below", "underperform") or not isinstance(rule, str) or rule not in RULES:
        raise ValueError("invalid direction or rule")
    try:
        check_by = date.fromisoformat(item.get("check_by", ""))
    except (TypeError, ValueError) as error:
        raise ValueError("invalid check_by date") from error
    days = (check_by - today).days
    if not 1 <= days <= 21:
        raise ValueError("check_by must be 1 to 21 days after issuance")
    sessions = item.get("window_sessions")
    if sessions is not None and (type(sessions) is not int or not 1 <= sessions <= days):
        raise ValueError("invalid window_sessions")
    if (rule == "close_on_window_end" and sessions is None) or (rule == "close_on_check_by" and sessions is not None):
        raise ValueError("window_sessions conflicts with rule")

    base_day, base_close = _latest_close(instrument, quotes, today)
    if base_day is None or (instrument in market_data.missing_core_closes(quotes)):
        raise ValueError("missing baseline close")
    level, benchmark = item.get("level"), item.get("vs_instrument")
    benchmark_base = None
    if direction == "underperform":
        if (not isinstance(benchmark, str) or benchmark not in market_data.TICKERS or benchmark == instrument
                or _market(instrument) != _market(benchmark) or level is not None or rule == "any_close_in_window"):
            raise ValueError("invalid relative prediction")
        benchmark_day, benchmark_base = _latest_close(benchmark, quotes, today)
        if benchmark_day != base_day:
            raise ValueError("missing same-session benchmark baseline")
    else:
        if not market_data.valid_level(level) or benchmark is not None:
            raise ValueError("invalid threshold or benchmark")
        if not THRESHOLD_DIRECTIONS[direction](level, base_close):
            raise ValueError("threshold is already met or equals the latest close")
        distance = abs(Decimal(str(level)) - Decimal(str(base_close))) / Decimal(str(base_close))
        if distance < MINIMUM_DISTANCE:
            raise ValueError("threshold is less than 0.25% from the latest close")
    return {"claim": claim, "check_by": check_by.isoformat(), "issued_on": today.isoformat(),
            "instrument": instrument, "direction": direction, "level": level, "vs_instrument": benchmark,
            "rule": rule, "window_sessions": sessions, "base_day": base_day.isoformat(),
            "base_close": base_close, "vs_base_close": benchmark_base}


def _saved_market_data(observations: list) -> tuple:
    closes = defaultdict(dict)
    observed_sessions = defaultdict(set)
    skipped_dates = defaultdict(set)
    for row in observations:
        for name, quote in (row["observation"].get("quotes") or {}).items():
            if not isinstance(quote, dict):
                continue
            dated_closes = market_data.daily_closes(name, quote)
            closes[name].update(dated_closes)
            market = _market(name)
            observed_sessions[market].update(dated_closes)
            # A provider's adjacent bar dates give evidence about holidays. A dated close
            # from any other instrument in that market still establishes a session.
            previous = market_data.session_date(quote.get("previous_quote_time"))
            latest = market_data.session_date(quote.get("quote_time"))
            if previous in dated_closes and latest:
                day = previous + ONE_DAY
                while day < latest:
                    skipped_dates[market].add(day)
                    day += ONE_DAY
    return closes, observed_sessions, skipped_dates


def _sessions(start: date, end: date, observed: set, skipped: set) -> list[date]:
    dates = (start + timedelta(days=offset) for offset in range(1, (end - start).days + 1))
    return [day for day in dates if day in observed or (day.weekday() < 5 and day not in skipped)]


def _closed_through(now: datetime, market: str) -> date:
    if market == "India":
        local = now.astimezone(ZoneInfo(market_data.INDIA_ZONE))
        return local.date() if local.time() >= time(16) else local.date() - ONE_DAY
    if market == "US":
        local = now.astimezone(ZoneInfo("America/New_York"))
        return local.date() if local.time() >= time(16) else local.date() - ONE_DAY
    return now.astimezone(ZoneInfo("UTC")).date() - ONE_DAY


def _outcome(prediction: dict, now: datetime, closes: dict, observed: dict, skipped: dict) -> tuple | None:
    deadline = date.fromisoformat(prediction["check_by"])
    instrument, issued, rule = (prediction.get(key) for key in ("instrument", "issued_on", "rule"))
    if not (instrument and issued and rule in RULES):
        if deadline <= _closed_through(now, "India"):
            return "unclear", "No grading rule was recorded when this prediction was issued."
        return None
    market = _market(instrument)
    cutoff = _closed_through(now, market)
    sessions = _sessions(date.fromisoformat(issued), min(deadline, cutoff), observed[market], skipped[market])
    count = prediction.get("window_sessions")
    if count is not None:
        if len(sessions) < count:
            if cutoff >= deadline:
                return "unclear", f"Fewer than {count} grading sessions by {deadline}."
            return None
        sessions = sessions[:count]
        if sessions[-1] not in observed[market] and cutoff < deadline:
            # A weekday with no stored bars may be a holiday. Wait for a later snapshot.
            return None
        if rule == "close_on_window_end" and any(day not in observed[market] for day in sessions):
            return "unclear", "Stored bars could not establish the Nth trading session."
    elif cutoff < deadline:
        return None

    if rule == "close_on_check_by":
        sessions = [deadline]
    elif rule == "close_on_window_end":
        sessions = sessions[-1:]
    if not sessions:
        return "unclear", "No grading sessions in the recorded window."

    direction = prediction["direction"]
    if direction == "underperform":
        day = sessions[-1]
        benchmark = prediction["vs_instrument"]
        close, benchmark_close = closes[instrument].get(day), closes[benchmark].get(day)
        if close is None or benchmark_close is None:
            missing = instrument if close is None else benchmark
            return "unclear", f"{missing} close missing for {day}."
        change = Decimal(str(close)) / Decimal(str(prediction["base_close"])) - 1
        benchmark_change = Decimal(str(benchmark_close)) / Decimal(str(prediction["vs_base_close"])) - 1
        status = "right" if change < benchmark_change else "wrong"
        return status, (f"{day}: {instrument} {change:+.2%} vs {benchmark} {benchmark_change:+.2%} "
                        f"from the {prediction['base_day']} baseline.")

    level = prediction["level"]
    compare = THRESHOLD_DIRECTIONS[direction]
    missing = []
    for day in sessions:
        close = closes[instrument].get(day)
        if close is None:
            missing.append(day.isoformat())
        elif compare(close, level):
            return "right", f"{instrument} closed at {close:g} on {day}, {direction} {level:g}."
    if missing:
        return "unclear", f"{instrument} close missing for {', '.join(missing)}."
    if len(sessions) == 1:
        day = sessions[0]
        return "wrong", f"{instrument} closed at {closes[instrument][day]:g} on {day}. Target: {direction} {level:g}."
    return "wrong", f"No {instrument} close {direction} {level:g} from {sessions[0]} through {sessions[-1]}."


def run_grading(store, now: datetime, *, dry_run: bool = False) -> dict:
    if not store.prediction_schema_ready():
        return {"skipped": "Apply the Supabase schema migration to enable prediction grading."}
    predictions = store.open_predictions()
    issued = [date.fromisoformat(row["issued_on"]) for row in predictions if row.get("issued_on")]
    today = now.astimezone(ZoneInfo(market_data.INDIA_ZONE)).date()
    rows = store.observations_between(min(issued).isoformat(), today.isoformat()) if issued else []
    closes, observed, skipped = _saved_market_data(rows)
    stats = {"right": 0, "wrong": 0, "unclear": 0}
    for prediction in predictions:
        outcome = _outcome(prediction, now, closes, observed, skipped)
        if outcome is not None:
            status, note = outcome
            if dry_run or store.resolve_prediction(prediction["id"], status, note):
                logger.info("Prediction %s: %s. %s", prediction["id"], status, note)
                stats[status] += 1
    return stats
