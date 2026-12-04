"""Gathers today's market picture: index/FX/commodity levels (yfinance) + headlines (free RSS feeds).
Every source is wrapped so one failure never kills the digest - the bot just says what it could not see."""
import re
import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time, timedelta, timezone
from email.utils import parsedate_to_datetime
import xml.etree.ElementTree as ET
from html import unescape
from math import isfinite
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import requests

logger = logging.getLogger(__name__)

US_EQUITIES = {"S&P 500", "Nasdaq"}
INDIAN_EQUITIES = {"Sensex", "India VIX"}
NON_EQUITY_BARS = {"USD/INR", "Brent crude", "Gold (USD)", "US 10Y yield", "Dollar index"}
OPENING_INDICES = ("Nifty 50", "Sensex", "Nifty Bank", "Nifty IT", "Nifty Metal")
CORE_INDICES = ("Nifty 50", "Sensex", "Nifty Bank")
INDIA_ZONE = "Asia/Kolkata"
INDIA_OPEN = time(9, 15)
BAR_INTERVAL = timedelta(minutes=5)
COMPLETED_EQUITY_BARS = {"prior session", "after regular session; provider close"}

# Yahoo Finance symbols. (name -> symbol)
TICKERS = {
    "Nifty 50": "^NSEI",
    "Sensex": "^BSESN",
    "Nifty Bank": "^NSEBANK",
    "Nifty Midcap 150": "NIFTYMIDCAP150.NS",
    "Nifty Smallcap 250": "NIFTYSMLCAP250.NS",
    "Nifty IT": "^CNXIT",
    "Nifty Pharma": "^CNXPHARMA",
    "Nifty Auto": "^CNXAUTO",
    "Nifty Metal": "^CNXMETAL",
    "Nifty Realty": "^CNXREALTY",
    "Nifty FMCG": "^CNXFMCG",
    "Nifty Energy": "^CNXENERGY",
    "Nifty PSU Bank": "^CNXPSUBANK",
    "Nifty Infrastructure": "^CNXINFRA",
    "India VIX": "^INDIAVIX",
    "USD/INR": "INR=X",
    "Brent crude": "BZ=F",
    "Gold (USD)": "GC=F",
    "US 10Y yield": "^TNX",
    "Dollar index": "DX-Y.NYB",
    "S&P 500": "^GSPC",
    "Nasdaq": "^IXIC",
    "Nikkei 225": "^N225",
    "Hang Seng": "^HSI",
}

# Free RSS feeds. If one changes or dies, it is skipped; add your own in FEEDS.
FEEDS = {
    "Economic Times Markets": "https://economictimes.indiatimes.com/markets/rssfeeds/1977021501.cms",
    "Moneycontrol": "https://www.moneycontrol.com/rss/marketreports.xml",
    "Livemint Markets": "https://www.livemint.com/rss/markets",
    "Business Standard Markets": "https://www.business-standard.com/rss/markets-106.rss",
    "Google News: Indian market": "https://news.google.com/rss/search?q=Sensex+Nifty+market+close+when:2d&hl=en-IN&gl=IN&ceid=IN:en",
    "Google News: RBI/economy": "https://news.google.com/rss/search?q=RBI+rupee+India+economy&hl=en-IN&gl=IN&ceid=IN:en",
}


def _ticker_frame(raw, symbol: str):
    if raw.columns.nlevels == 1:
        return raw
    if symbol in raw.columns.get_level_values(0):
        return raw[symbol]
    return raw.xs(symbol, axis=1, level=1)


def fetch_quotes() -> dict:
    """Fetch daily quotes in a batch and retry each missing core index on its own."""
    quotes = _download_daily_quotes(TICKERS)
    for name in missing_core_closes(quotes):
        retry = _download_daily_quotes({name: TICKERS[name]}).get(name)
        if retry:
            first_day = max(daily_closes(name, quotes.get(name)), default=date.min)
            retry_day = max(daily_closes(name, retry), default=date.min)
            if not quotes.get(name) or retry_day >= first_day:
                quotes[name] = retry
    return quotes


def missing_core_closes(quotes: dict) -> list[str]:
    days = {name: max(daily_closes(name, quotes.get(name)), default=None) for name in CORE_INDICES}
    latest = max((day for day in days.values() if day), default=None)
    return [name for name, day in days.items() if day is None or day < latest]


def _download_daily_quotes(tickers: dict) -> dict:
    try:
        import yfinance as yf
        raw = yf.download(list(tickers.values()), period="10d", interval="1d", group_by="ticker",
                          auto_adjust=False, progress=False, threads=True)
    except Exception:
        logger.warning("Daily price download unavailable for %s", ", ".join(tickers))
        return {}
    out = {}
    retrieved = datetime.now(timezone.utc).isoformat()
    if len(tickers) > 1 and raw.columns.nlevels == 1:
        return {}
    for name, symbol in tickers.items():
        try:
            closes = _ticker_frame(raw, symbol)["Close"].dropna().sort_index()
            if len(closes) < 2:
                continue
            last, prev = float(closes.iloc[-1]), float(closes.iloc[-2])
            if not all(isfinite(level) and level > 0 for level in (last, prev)):
                continue
            out[name] = {"last": round(last, 2), "prev": round(prev, 2),
                         "chg_pct": round((last - prev) / prev * 100, 2),
                         "quote_time": str(closes.index[-1]), "previous_quote_time": str(closes.index[-2]),
                         "retrieved_at": retrieved,
                         "source": "Yahoo Finance (unofficial)", "period": "daily bar"}
            if name == "US 10Y yield":
                out[name]["change_bps"] = round((last - prev) * 100, 1)
        except (AttributeError, KeyError, TypeError, ValueError):
            continue
    return out


def _prior_close(daily: dict, session_day: str) -> tuple:
    """Compare with the latest completed daily session, even if today's daily bar is provisional."""
    daily_day = daily.get("quote_time", "")[:10]
    if daily_day and daily_day < session_day:
        return daily["last"], daily_day
    prior_day = daily.get("previous_quote_time", "")[:10]
    if daily_day == session_day and prior_day and prior_day < session_day:
        return daily["prev"], prior_day
    return None, None


def _opening_quote(bars, daily: dict, now: datetime) -> dict | None:
    if bars.empty or bars.index.tz is None:
        return None
    local = bars.tz_convert(INDIA_ZONE).sort_index()
    session_open = datetime.combine(now.date(), INDIA_OPEN, now.tzinfo)
    completed = local.loc[(local.index >= session_open) & (local.index + BAR_INTERVAL <= now)]
    closes = completed["Close"].dropna()
    if closes.empty:
        return None
    bar_end = closes.index[-1] + BAR_INTERVAL
    if now - bar_end > timedelta(minutes=30):
        return None
    last = float(closes.iloc[-1])
    if not isfinite(last) or last <= 0:
        return None
    previous, previous_day = _prior_close(daily, now.date().isoformat())
    output = {"last": round(last, 2), "as_of": bar_end.isoformat(), "source": "Yahoo Finance (unofficial)",
              "previous_session": previous_day, "chg_pct": round((last - previous) / previous * 100, 2)
              if previous else None}
    if completed.index[0] == session_open:
        opening = float(completed["Open"].iloc[0])
        if isfinite(opening) and opening > 0:
            output["session_open"] = round(opening, 2)
            output["since_open_pct"] = round((last - opening) / opening * 100, 2)
    return output


def fetch_opening_quotes(daily_quotes: dict, now: datetime) -> dict:
    """Fetch same-session five-minute bars. Skip stale, incomplete or untimestamped quotes."""
    local = now.astimezone(ZoneInfo(INDIA_ZONE))
    if not time(9, 20) <= local.time() < time(15, 30):
        return {}
    try:
        import yfinance as yf

        raw = yf.download([TICKERS[name] for name in OPENING_INDICES], period="5d", interval="5m",
                          group_by="ticker", auto_adjust=False, progress=False, threads=True,
                          ignore_tz=False, timeout=10)
    except Exception:
        logger.warning("Opening price feed unavailable")
        return {}
    opening_quotes = {}
    for name in OPENING_INDICES:
        try:
            quote = _opening_quote(_ticker_frame(raw, TICKERS[name]), daily_quotes.get(name, {}), local)
        except (AttributeError, KeyError, TypeError, ValueError):
            continue
        if quote:
            opening_quotes[name] = quote
    return opening_quotes


def opening_move(name: str, quote: dict, *, include_open=False) -> str:
    as_of = datetime.fromisoformat(quote["as_of"]).astimezone(ZoneInfo(INDIA_ZONE))
    line = f"{name} {quote['last']:,.2f}"
    if quote["chg_pct"] is not None:
        line += f" ({quote['chg_pct']:+.2f}% vs previous close)"
    if include_open and "since_open_pct" in quote:
        line += f"; {quote['since_open_pct']:+.2f}% since open"
    return f"{line} · {as_of:%H:%M} IST"


def _clean(text: str) -> str:
    text = re.sub(r"<[^>]+>", " ", unescape(text or ""))
    return re.sub(r"\s+", " ", text).strip()


def _read_feed(source: str, url: str) -> list:
    try:
        response = requests.get(url, timeout=12, headers={"User-Agent": "Mozilla/5.0 (munim-bot)"})
        response.raise_for_status()
        root = ET.fromstring(response.content)
    except (requests.RequestException, ET.ParseError):
        logger.warning("RSS unavailable: %s", source)
        return []
    retrieved = datetime.now(timezone.utc).isoformat()
    articles = []
    for item in root.iter("item"):
        title = _clean(item.findtext("title"))
        if title:
            publisher = _clean(item.findtext("source")) or source
            articles.append({
                "source": publisher[:100],
                "title": title.removesuffix(f" - {publisher}")[:200],
                "summary": _clean(item.findtext("description"))[:160],
                "published_at": item.findtext("pubDate") or item.findtext("{http://purl.org/dc/elements/1.1/}date") or "",
                "url": (item.findtext("link") or "").strip(),
                "retrieved_at": retrieved,
            })
    return articles


def _publication_time(article: dict) -> datetime:
    value = article["published_at"]
    try:
        try:
            published = parsedate_to_datetime(value)
        except ValueError:
            published = datetime.fromisoformat(value)
        if published.tzinfo is not None:
            return published
    except (ValueError, OverflowError):
        pass
    return datetime.min.replace(tzinfo=timezone.utc)


def fetch_headlines(per_feed: int = 8) -> list:
    """Rank recent items before cutting off feeds, then deduplicate across publishers."""
    with ThreadPoolExecutor(max_workers=len(FEEDS)) as executor:
        feeds = list(executor.map(_read_feed, FEEDS, FEEDS.values()))
    seen, candidates = set(), []
    for articles in feeds:
        candidates.extend(sorted(articles, key=_publication_time, reverse=True)[:per_feed])
    out = []
    for article in sorted(candidates, key=_publication_time, reverse=True):
        key = re.sub(r"\W+", "", article["title"].lower())[:70]
        if key not in seen:
            seen.add(key)
            out.append(article)
    return out


def cited_articles(headlines: list, source_ids: list) -> dict:
    """Resolve model-selected references to links from the original feed items."""
    articles, seen = {}, set()
    for source_id in source_ids:
        if type(source_id) is not int or not 1 <= source_id <= len(headlines):
            continue
        article = headlines[source_id - 1]
        url = article.get("url", "")
        try:
            parsed = urlsplit(url)
        except ValueError:
            continue
        if parsed.scheme in {"http", "https"} and parsed.hostname and len(url) <= 1500 and url not in seen:
            articles[source_id] = article
            seen.add(url)
    return articles


def bar_status(name: str, quote: dict) -> str:
    if name in US_EQUITIES:
        zone, opening, cutoff = "America/New_York", time(9, 30), time(16)
    elif name.startswith("Nifty ") or name in INDIAN_EQUITIES:
        # Leave time for closing auctions and provider updates after continuous trading.
        zone, opening, cutoff = "Asia/Kolkata", time(9, 15), time(16)
    else:
        return "provider daily bar; close unverified"
    try:
        session = date.fromisoformat(quote["quote_time"][:10])
        retrieved = datetime.fromisoformat(quote["retrieved_at"])
        if retrieved.tzinfo is None:
            return "daily bar; close unverified"
        local = retrieved.astimezone(ZoneInfo(zone))
    except (KeyError, TypeError, ValueError):
        return "daily bar; close unverified"
    if session < local.date():
        return "prior session"
    if session > local.date() or local.time() < opening:
        return "provisional pre-open bar; omit from close analysis"
    if local.time() < cutoff:
        return "provisional intraday bar"
    return "after regular session; provider close"


def session_date(timestamp) -> date | None:
    try:
        return date.fromisoformat(timestamp[:10])
    except (TypeError, ValueError):
        return None


def daily_closes(name: str, quote: dict | None) -> dict[date, float]:
    """Use dated provider closes. A same-day provisional bar can only supply its prior close."""
    if not isinstance(quote, dict):
        return {}
    day = session_date(quote.get("quote_time"))
    previous_day = session_date(quote.get("previous_quote_time"))
    last, previous = quote.get("last"), quote.get("prev")
    closes = {}
    if previous_day and day and previous_day < day and valid_level(previous):
        closes[previous_day] = previous
    completed = bar_status(name, quote) in COMPLETED_EQUITY_BARS
    if name not in US_EQUITIES and not (name.startswith("Nifty ") or name in INDIAN_EQUITIES):
        # For instruments without a configured session cutoff, wait for a later-dated retrieval.
        retrieved_day = session_date(quote.get("retrieved_at"))
        completed = bool(day and retrieved_day and day < retrieved_day)
    if day and completed and valid_level(last):
        closes[day] = last
    return closes


def valid_level(value) -> bool:
    return type(value) in (int, float) and 0 < value < float("inf")


def watch_candidates(quotes: dict) -> dict:
    candidates = {}
    for name, quote in quotes.items():
        closes = daily_closes(name, quote)
        if not closes:
            continue
        day = max(closes)
        close = closes[day]
        levels = {"lower": round(close * 0.995, 2), "upper": round(close * 1.005, 2)}
        candidates[name] = {"day": day, "close": close,
                            "levels": {side: level for side, level in levels.items() if level > 0 and level != close}}
    return candidates


def quote_move(name: str, quote: dict) -> str:
    last, change = quote["last"], quote["chg_pct"]
    if name == "US 10Y yield":
        bps = quote.get("change_bps")
        return f"{last:.2f}%" if bps is None else f"{last:.2f}% ({bps:+g} bps)"
    if name == "USD/INR":
        direction = "USD/INR lower, implying a stronger rupee on this feed" if change < 0 else (
            "USD/INR higher, implying a weaker rupee on this feed" if change > 0 else "unchanged")
        return f"₹{last:.2f} per USD ({change:+.2f}%; {direction})"
    return f"{last:,.2f} ({change:+.2f}%)"


def format_snapshot(quotes: dict, headlines: list, max_headlines: int = 18, *, for_digest: bool = False,
                    opening_quotes: dict | None = None, candidates: dict | None = None) -> str:
    lines = []
    if opening_quotes is not None:
        if opening_quotes:
            lines.append("INDIAN INTRADAY MOVES (timestamped five-minute bars, may be delayed; not session closes):")
            lines.extend(f"- {opening_move(name, q, include_open=True)}" for name, q in opening_quotes.items())
        else:
            lines.append("INDIAN INTRADAY MOVES: no current session bars available.")
        lines.append("")
    lines.append("MARKET LEVELS (daily bars vs previous bar; today's bar may be provisional):")
    if quotes:
        for name, q in quotes.items():
            if not isinstance(q, dict) or not valid_level(q.get("last")):
                continue
            status = bar_status(name, q)
            if for_digest and name in NON_EQUITY_BARS:
                # These bars lack a verified fixing/settlement time. Keep them in the raw
                # snapshot without giving the model a mismatched baseline to build on.
                lines.append(f"- {name}: no verified comparable close; use a dated report if supplied.")
                continue
            if for_digest and status.startswith("provisional"):
                lines.append(f"- {name}: {status}; no completed close from this bar.")
                continue
            lines.append(f"- {name}: {quote_move(name, q)}; session={q.get('quote_time', 'unknown')[:10]}; {status}")
        quote = next((q for q in quotes.values() if isinstance(q, dict) and valid_level(q.get("last"))), {})
        lines.append(f"Source: {quote.get('source', 'unknown')}; retrieved={quote.get('retrieved_at', 'unknown')}")
    else:
        lines.append("- (price data unavailable this run - say so, do not invent levels)")
    sector_names = ["Nifty IT", "Nifty Pharma", "Nifty Auto", "Nifty Metal", "Nifty Realty",
                    "Nifty FMCG", "Nifty Energy", "Nifty PSU Bank", "Nifty Infrastructure"]
    available_sectors = [
        (name, quotes[name]["chg_pct"]) for name in sector_names
        if quotes.get(name) and not (for_digest and bar_status(name, quotes[name]).startswith("provisional"))
    ]
    if available_sectors:
        ranked = sorted(available_sectors, key=lambda item: item[1], reverse=True)
        lines.append("SECTOR RELATIVE PERFORMANCE (daily bars; available sectors only):")
        lines.extend(f"- {name}: {change:+.2f}%" for name, change in ranked)
    else:
        lines.append("SECTOR RELATIVE PERFORMANCE: unavailable this run.")
    lines.append("MARKET BREADTH: unavailable from the configured data sources; do not infer advance/decline breadth from index returns.")
    if candidates is not None:
        missing = missing_core_closes(quotes)
        if missing:
            lines.append("CORE CLOSES UNAVAILABLE FROM THE FEED: " + ", ".join(missing))
        lines.append("WATCH CANDIDATES (instrument; last completed provider close; candidate ID and level):")
        for name, candidate in candidates.items():
            levels = ", ".join(f"{side}={level:,.2f}" for side, level in candidate["levels"].items())
            lines.append(f"- {name} {candidate['close']:,.2f} on {candidate['day']}: {levels}")
        if not candidates:
            lines.append("- unavailable")
    lines.append("")
    lines.append("HEADLINES:")
    if headlines:
        for index, h in enumerate(headlines[:max_headlines], 1):
            summary = h.get("summary", "")
            extra = f" - {summary}" if summary and summary[:40] != h["title"][:40] else ""
            lines.append(f"- [{index}] [{h['source']}; published={h.get('published_at') or 'unknown'}] {h['title']}{extra}")
    else:
        lines.append("- (no headlines fetched this run - say so, do not invent news)")
    return "\n".join(lines)
