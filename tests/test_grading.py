from datetime import date, datetime, timezone
import pytest

from bot import market_data, memory, report, run
from bot.grade import run_grading
from bot.store import LocalStore, SupabaseStore


def quote(day, level, *, prior_day=None, prior_level=None, retrieved=None):
    return {"quote_time": day, "last": level, "previous_quote_time": prior_day, "prev": prior_level,
            "retrieved_at": retrieved or f"{day}T13:00:00+00:00", "chg_pct": 0}


def issue(store, quotes, **fields):
    prediction = {"claim": "Nifty IT will close below 32,900 during the grading window",
                  "instrument": "Nifty IT", "direction": "below", "level": 32900,
                  "check_by": "2026-12-04", "rule": "any_close_in_window", **fields}
    return memory.apply_learning(store, {"predictions": [prediction]}, date(2026, 11, 27), quotes=quotes)


@pytest.mark.parametrize(("rule", "status"), [("any_close_in_window", "right"), ("close_on_check_by", "wrong")])
def test_prediction_13_crosses_threshold_then_reverses(tmp_path, rule, status):
    store = LocalStore(str(tmp_path / "store.json"))
    # Use an unsatisfied baseline to exercise both rules independently of the issuance filter.
    issue(store, {"Nifty IT": quote("2026-11-27", 33400)}, rule=rule)
    closes = [("2026-11-30", 33443.70), ("2026-12-01", 33293.75), ("2026-12-02", 32547.25),
              ("2026-12-03", 32296.95), ("2026-12-04", 32923.90)]
    for day, level in closes:
        store.add_observation({"day": day, "quotes": {"Nifty IT": quote(day, level)}})

    assert run_grading(store, datetime(2026, 12, 3, 13, 55, tzinfo=timezone.utc)) == {
        "right": 0, "wrong": 0, "unclear": 0}
    after_close = datetime(2026, 12, 4, 13, 55, tzinfo=timezone.utc)
    assert run_grading(store, after_close, dry_run=True)[status] == 1
    assert len(store.open_predictions()) == 1
    assert run_grading(store, after_close)[status] == 1
    assert store.prediction_scorecard()[status] == 1
    assert all(count == 0 for count in run_grading(store, after_close).values())


@pytest.mark.parametrize(("instrument", "last", "target", "expected"), [
    ("USD/INR", 92.90, 83.50, 0),
    ("USD/INR", 92.90, 93.50, 1),
    ("Nifty 50", 25349.65, 25400, 0),
    ("Nifty 50", 25884.50, 25900, 0),
    ("Nifty 50", 100, 100, 0),
    ("Nifty 50", 100, 100.25, 1),
])
def test_issue_rejects_met_and_too_close_thresholds(tmp_path, instrument, last, target, expected):
    store = LocalStore(str(tmp_path / "store.json"))
    quotes = {instrument: quote("2026-11-26", last, retrieved="2026-11-27T13:00:00+00:00")}
    stats = issue(store, quotes, instrument=instrument, direction="above", level=target)
    assert stats["predictions"] == expected
    assert stats["predictions_rejected"] == 1 - expected


def test_missing_close_and_historical_claim_are_unclear(tmp_path):
    store = LocalStore(str(tmp_path / "store.json"))
    issue(store, {"Nifty 50": quote("2026-11-27", 25500)}, instrument="Nifty 50", level=25000,
          claim="Nifty 50 will close below 25,000 on 3 December",
          check_by="2026-12-03", rule="close_on_check_by")
    historical = store.add_prediction("Historical text-only claim", "2026-12-03")
    store.add_observation({"day": "2026-12-03", "quotes": {"Nifty 50": None, "Sensex": quote("2026-12-03", 83000)}})
    assert run_grading(store, datetime(2026, 12, 3, 13, 55, tzinfo=timezone.utc))["unclear"] == 2
    graded, legacy = store.data["predictions"]
    assert "Nifty 50 close missing for 2026-12-03" in graded["outcome_note"]
    assert legacy["claim"] == historical["claim"] and "No grading rule" in legacy["outcome_note"]


def test_session_count_skips_holiday_and_uses_relative_return(tmp_path):
    store = LocalStore(str(tmp_path / "store.json"))
    issue(store, {"Nifty IT": quote("2026-11-27", 100), "Nifty 50": quote("2026-11-27", 1000)},
          claim="Nifty IT will underperform the Nifty 50 over two sessions",
          direction="underperform", vs_instrument="Nifty 50", level=None,
          rule="close_on_window_end", window_sessions=2)
    store.add_observation({"day": "2026-12-01", "quotes": {
        "Nifty IT": quote("2026-12-01", 104, prior_day="2026-11-27", prior_level=100),
        "Nifty 50": quote("2026-12-01", 1010, prior_day="2026-11-27", prior_level=1000),
    }})
    store.add_observation({"day": "2026-12-02", "quotes": {
        "Nifty IT": quote("2026-12-02", 102), "Nifty 50": quote("2026-12-02", 1030),
    }})
    assert run_grading(store, datetime(2026, 12, 1, 13, 55, tzinfo=timezone.utc))["right"] == 0
    assert run_grading(store, datetime(2026, 12, 2, 13, 55, tzinfo=timezone.utc))["right"] == 1


def test_provisional_close_excluded_and_later_previous_close_recovers_it():
    provisional = quote("2026-12-03", 25500, prior_day="2026-12-02", prior_level=25670,
                        retrieved="2026-12-03T04:45:00+00:00")
    assert market_data.daily_closes("Nifty 50", provisional) == {date(2026, 12, 2): 25670}
    next_day = quote("2026-12-04", 25698.90, prior_day="2026-12-03", prior_level=25648)
    assert market_data.daily_closes("Nifty 50", next_day)[date(2026, 12, 3)] == 25648


@pytest.mark.parametrize("retry_returns_quote", [True, False])
def test_retry_missing_core_once_and_report_unavailable(monkeypatch, retry_returns_quote):
    calls = []
    all_available = {"Sensex": quote("2026-12-03", 83569), "Nifty Bank": quote("2026-12-03", 63275)}

    def download(tickers):
        calls.append(tuple(tickers))
        if len(calls) == 1:
            return {**all_available, "Nifty 50": None}
        return {"Nifty 50": quote("2026-12-03", 25648)} if retry_returns_quote else {}

    monkeypatch.setattr(market_data, "_download_daily_quotes", download)
    quotes = market_data.fetch_quotes()
    assert calls == [tuple(market_data.TICKERS), ("Nifty 50",)]
    rendered = report.render_report("Evening wrap", quotes, {}, [], {})
    assert ("Nifty 50 close unavailable from the feed." in rendered) is not retry_returns_quote


def test_watch_accepts_only_selected_candidate():
    quotes = {"Nifty 50": quote("2026-12-03", 25000), "Nifty Bank": quote("2026-12-03", 63000)}
    candidates = market_data.watch_candidates(quotes)
    result = {"watch_instrument": "Nifty 50", "watch_level_id": "upper",
              "watch": "Watch for Nifty 50 to close above 25,125.00."}
    assert "upper=25,125.00" in market_data.format_snapshot(quotes, [], candidates=candidates)
    assert result["watch"] in report.render_report("Evening wrap", quotes, result, [], {}, candidates=candidates)
    result["watch"] = result["watch"].replace("25,125.00", "25,200.00")
    rendered = report.render_report("Evening wrap", quotes, result, [], {}, candidates=candidates)
    assert "Compare Nifty Bank with the Nifty 50" in rendered and "25,200.00" not in rendered


def test_missing_production_schema_skips_grading_and_prediction_writes(monkeypatch):
    from types import SimpleNamespace

    store = SupabaseStore("https://example.supabase.co", "sb_secret_test")
    calls = []

    def request(method, url, **kwargs):
        calls.append((method, url, kwargs["params"]))
        if url.endswith("/notes"):
            return SimpleNamespace(status_code=200, text="[]", json=lambda: [])
        return SimpleNamespace(status_code=400, json=lambda: {"code": "42703"})

    monkeypatch.setattr("bot.store.requests.request", request)
    assert "skipped" in run_grading(store, datetime(2026, 12, 4, 13, 55, tzinfo=timezone.utc))
    assert issue(store, {"Nifty IT": quote("2026-11-27", 33400)})["predictions"] == 0
    assert [method for method, _, _ in calls] == ["GET", "GET", "GET"]


def test_grade_cli_does_not_need_llm_or_telegram(monkeypatch, tmp_path, capsys):
    for key in ("GROQ_API_KEY", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "SUPABASE_URL", "SUPABASE_SERVICE_KEY"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("APP_ENV", "test")
    monkeypatch.setenv("LOCAL_STORE_PATH", str(tmp_path / "store.json"))
    monkeypatch.setattr(run, "GroqLLM", lambda cfg: pytest.fail("Grade must run without an LLM"))
    assert run.main(["grade"]) == 0
    assert "Grading:" in capsys.readouterr().out
