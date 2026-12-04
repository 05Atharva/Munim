"""Render a short Telegram briefing from computed market moves and model analysis."""
import json
import re
from decimal import Decimal
from html import escape
from textwrap import shorten

from . import market_data, memory, prompts
from .llm import LLMError


def _short(value, limit):
    return shorten(value, width=limit, placeholder="…") if isinstance(value, str) else ""


def prepare_report(result: dict, headlines: list) -> tuple[list, dict]:
    """Keep explanations with linkable evidence and choose at most three unique sources."""
    explanations, sources = [], {}
    for item in memory.model_list(result, "possible_drivers", 2):
        if not isinstance(item, dict):
            continue
        claim = _short(item.get("interpretation"), 350)
        if not claim:
            continue
        ids = memory.model_list(item, "source_ids", 3)
        linked = market_data.cited_articles(headlines, ids)
        references = []
        for source_id, article in linked.items():
            if source_id not in sources and len(sources) < 3:
                sources[source_id] = article
            if source_id in sources:
                references.append(f"[{source_id}]")
        if references:
            explanations.append(f"• {claim} {' '.join(references)}")
    return explanations, sources


def review_report(llm, result: dict, quotes: dict, sources: dict, *, opening_quotes=None, candidates=None) -> dict:
    fields = ("market_context", "possible_drivers", "counterpoint", "watch", "watch_instrument",
              "watch_level_id", "new_notes")
    draft = {key: result.get(key) for key in fields}
    evidence = market_data.format_snapshot(quotes, [], for_digest=True, opening_quotes=opening_quotes,
                                           candidates=candidates)
    for source_id, article in sources.items():
        evidence += f"\n[{source_id}] {article['source']} · {article.get('published_at', 'unknown')}: {article['title']}. {article.get('summary', '')}"
    reviewed = llm.complete_json(
        "You are reviewing a market briefing against evidence, not writing a new market story.",
        prompts.VERIFY_REPORT.format(draft=json.dumps(draft, ensure_ascii=False), evidence=evidence),
        temperature=0.1, max_tokens=1100,
    )
    if not isinstance(reviewed.get("market_context"), str) or not isinstance(reviewed.get("possible_drivers"), list):
        raise LLMError("Report review returned invalid fields.")
    return {field: reviewed.get(field) for field in fields}


def watch_line(result: dict, candidates: dict) -> tuple[str, str]:
    sentence = result.get("watch")
    if not isinstance(sentence, str) or not sentence.strip():
        return "", "empty"
    instrument, level_id = result.get("watch_instrument"), result.get("watch_level_id")
    if not isinstance(instrument, str) or level_id not in ("upper", "lower"):
        return "", "invalid"
    target = candidates.get(instrument, {}).get("levels", {}).get(level_id)
    watch = sentence.strip()
    instrument_pattern = rf"(?<!\w){re.escape(instrument)}(?!\w)"
    if target is None or len(watch) > 260 or not re.search(instrument_pattern, watch, re.IGNORECASE):
        return "", "invalid"
    remainder = re.sub(instrument_pattern, "", watch, flags=re.IGNORECASE)
    number_pattern = r"[0-9]+(?:,[0-9]{3})*(?:\.[0-9]+)?"
    numbers = re.findall(number_pattern, remainder)
    direction = "above" if level_id == "upper" else "below"
    comparison = re.search(rf"\b{direction}\s+[$₹]?\s*({number_pattern})(?![\w%])", remainder, re.IGNORECASE)
    if (len(numbers) != 1 or not comparison or comparison[1] != numbers[0]
            or Decimal(numbers[0].replace(",", "")) != Decimal(str(target))):
        return "", "invalid"
    return watch, "valid"


def _daily_moves(quotes: dict, *, use_completed: bool) -> list:
    moves = []
    sessions = []
    for name in ("Nifty 50", "Sensex"):
        quote = quotes.get(name)
        if isinstance(quote, dict) and market_data.valid_level(quote.get("last")):
            day = quote.get("quote_time", "unknown")[:10]
            status = market_data.bar_status(name, quote)
            if use_completed and status.startswith("provisional"):
                day = quote.get("previous_quote_time", "")[:10]
                if day and quote.get("prev"):
                    moves.append(f"• {name} {quote['prev']:,.2f}")
                    sessions.append(f"{day} prior close")
                continue
            description = "close" if status == "after regular session; provider close" else status
            moves.append(f"• {name} {market_data.quote_move(name, quote)}")
            sessions.append(f"{day} {description}")
    if moves:
        if len(set(sessions)) == 1:
            moves.append(f"{sessions[0]} · Yahoo Finance")
        else:
            moves = [f"{move} · {session}" for move, session in zip(moves, sessions)]
            moves.append("Levels from Yahoo Finance.")
    return moves


def render_report(title: str, quotes: dict, result: dict, explanations: list, sources: dict, *, html=False,
                  opening_quotes=None, candidates=None) -> str:
    def text(value):
        return escape(value) if html else value

    def heading(label):
        return f"<b>{text(label)}</b>" if html else label

    if opening_quotes:
        moves = [f"• {market_data.opening_move(name, q)}" for name, q in opening_quotes.items()]
        moves.append("Five-minute bars from Yahoo Finance. Quotes may be delayed.")
    else:
        moves = _daily_moves(quotes, use_completed=opening_quotes is not None)
        if opening_quotes is not None:
            moves.insert(0, "Current Indian intraday quotes were unavailable.")
    missing_names = market_data.missing_core_closes(quotes)
    moves.extend(f"• {name} close unavailable from the feed." for name in missing_names)
    context = _short(result.get("market_context"), 340)
    if context:
        moves.append(context)
    if not moves:
        moves.append("Indian benchmark levels were unavailable.")
    drivers = list(explanations) or ["The briefing has no source-backed explanation for this session."]
    counterpoint = _short(result.get("counterpoint"), 260)
    if counterpoint:
        drivers.append(f"Counterpoint — {counterpoint}")

    sections = [
        heading(title),
        heading("📊 Market moves") + "\n" + text("\n".join(moves)),
        heading("🔎 What the evidence suggests") + "\n" + text("\n".join(drivers)),
    ]
    if candidates is None:
        candidates = market_data.watch_candidates(quotes)
    watch, _ = watch_line(result, candidates)
    if not watch and opening_quotes and {"Nifty Bank", "Nifty 50"} <= opening_quotes.keys():
        watch = "Watch whether Nifty Bank is still diverging from the Nifty 50 at today's close."
    elif not watch and quotes.get("Nifty Bank") and quotes.get("Nifty 50"):
        watch = "Compare Nifty Bank with the Nifty 50 after the next Indian session closes."
    elif not watch:
        watch = "Check the next available Indian benchmark closes."
    sections.append(heading("👀 What to watch") + "\n" + text(watch))

    if sources:
        links = []
        for source_id, article in sources.items():
            label = f"[{source_id}] {_short(article['source'], 100)}"
            url = article["url"]
            links.append(f'<a href="{escape(url, quote=True)}">{text(label)}</a>' if html else f"{label} — {url}")
        sections.append(heading("Sources") + "\n" + (" · " if html else "\n").join(links))
    return "\n\n".join(sections)
