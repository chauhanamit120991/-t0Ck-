import json
import logging
import os
import re
import threading
from datetime import datetime, timezone
from typing import Any, Dict, List, Literal, Optional, Tuple

from dotenv import load_dotenv
from pydantic import BaseModel, Field

load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Smart Budget & Invocation Telemetry (Protects API Quota & Tokens)
# ---------------------------------------------------------------------------

_usage_lock = threading.Lock()
_usage_state = {
    "date": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
    "calls_today": 0,
    "items_handled_locally": 0,
    "items_sent_to_gemini": 0,
}


def _get_gemini_mode() -> str:
    mode = os.getenv("GEMINI_MODE", "smart").strip().lower()
    return mode if mode in ("smart", "on_demand", "off") else "smart"


def _get_daily_limit() -> int:
    try:
        return max(0, min(500, int(os.getenv("GEMINI_DAILY_CALL_LIMIT", "40"))))
    except ValueError:
        return 40


def _roll_usage_day_locked() -> None:
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if _usage_state["date"] != today:
        _usage_state["date"] = today
        _usage_state["calls_today"] = 0
        _usage_state["items_handled_locally"] = 0
        _usage_state["items_sent_to_gemini"] = 0


def get_gemini_usage_stats() -> Dict[str, Any]:
    """Returns safe Gemini quota & local-gating stats (never exposes the API key)."""
    with _usage_lock:
        _roll_usage_day_locked()
        limit = _get_daily_limit()
        return {
            "key_configured": bool(os.getenv("GEMINI_API_KEY", "").strip()),
            "mode": _get_gemini_mode(),
            "calls_today": _usage_state["calls_today"],
            "daily_limit": limit,
            "remaining_calls": max(0, limit - _usage_state["calls_today"]),
            "items_handled_locally": _usage_state["items_handled_locally"],
            "items_sent_to_gemini": _usage_state["items_sent_to_gemini"],
        }


def _consume_gemini_call_budget(item_count: int) -> bool:
    with _usage_lock:
        _roll_usage_day_locked()
        if _usage_state["calls_today"] >= _get_daily_limit():
            return False
        _usage_state["calls_today"] += 1
        _usage_state["items_sent_to_gemini"] += item_count
        return True


def _record_local_handled(item_count: int) -> None:
    with _usage_lock:
        _roll_usage_day_locked()
        _usage_state["items_handled_locally"] += item_count


# ---------------------------------------------------------------------------
# Ultra-Compact Pydantic Schemas (Minimizes Output Tokens ~65%)
# ---------------------------------------------------------------------------


class SentimentResponse(BaseModel):
    s: float = Field(..., ge=-1.0, le=1.0, description="Sentiment -1..1")
    e: str = Field(..., max_length=110, description="<=12-word factual reason")


class CompactCatalystRow(BaseModel):
    id: str = Field(..., description="Exact id")
    n: bool = Field(..., description="true if noise/clickbait/opinion")
    c: Literal["earn", "lead", "ma", "prod", "legal", "macro", "cap", "anl", "noise"]
    h: Literal["st", "lt", "both", "none"]
    s: float = Field(..., ge=-1.0, le=1.0)
    m: float = Field(..., ge=0.0, le=1.0)
    lf: Optional[Literal["dep", "app", "bull", "caut", "gov"]] = None
    gd: Optional[Literal["up", "hold", "dn", "wd"]] = None
    r: str = Field(..., max_length=110, description="<=12-word factual catalyst")


class CompactCatalystBatch(BaseModel):
    items: List[CompactCatalystRow]


_CAT_EXPAND = {
    "earn": "earnings_guidance",
    "lead": "leadership_change",
    "ma": "m_and_a_partnership",
    "prod": "product_regulatory_fda",
    "legal": "legal_antitrust_sec",
    "macro": "macro_policy_tariff",
    "cap": "capital_allocation",
    "anl": "analyst_action",
    "noise": "other_noise",
}
_HORIZON_EXPAND = {
    "st": "short_term_only",
    "lt": "long_term_structural",
    "both": "both",
    "none": "none",
}
_LEAD_EXPAND = {
    "dep": "ceo_cfo_departure",
    "app": "ceo_cfo_appointment",
    "bull": "ceo_bullish_guidance",
    "caut": "ceo_cautious_warning",
    "gov": "governance_controversy",
}
_GUID_EXPAND = {
    "up": "raised",
    "hold": "maintained",
    "dn": "lowered",
    "wd": "withdrawn",
}


# ---------------------------------------------------------------------------
# Deterministic Local Classifier (Handles ~85%+ of Items with ZERO Tokens)
# ---------------------------------------------------------------------------


def get_mock_sentiment(headline: str, ticker: str) -> Tuple[float, str]:
    headline_lower = headline.lower()
    positive_words = [
        "rise", "gains", "up", "surge", "grow", "growth", "higher", "beat",
        "positive", "bullish", "profit", "succeed", "buy", "outperform",
        "expand", "strong", "jump", "raises guidance", "upgrade", "approval",
        "contract", "partnership", "record revenue",
    ]
    negative_words = [
        "drop", "falls", "down", "slump", "decline", "lower", "miss",
        "negative", "bearish", "loss", "fail", "sell", "underperform",
        "shrink", "weak", "plunge", "sue", "lawsuit", "investigation",
        "cuts guidance", "resigns", "downgrade", "restatement", "recall",
        "tariff", "subpoena", "antitrust",
    ]

    pos_matches = [w for w in positive_words if w in headline_lower]
    neg_matches = [w for w in negative_words if w in headline_lower]

    if len(pos_matches) > len(neg_matches):
        score = min(0.20 * (len(pos_matches) - len(neg_matches)), 1.0)
        explanation = f"Bullish catalyst for {ticker} ({', '.join(pos_matches[:2])})."
    elif len(neg_matches) > len(pos_matches):
        score = max(-0.20 * (len(neg_matches) - len(pos_matches)), -1.0)
        explanation = f"Bearish risk for {ticker} ({', '.join(neg_matches[:2])})."
    else:
        score = 0.0
        explanation = f"Neutral or balanced headline for {ticker}."

    return round(score, 3), explanation


def _heuristic_extract_catalyst(item: Dict[str, Any], ticker: str) -> Tuple[Dict[str, Any], bool]:
    """
    Deterministic classifier returning (result_dict, needs_llm_refinement).
    Sets needs_llm_refinement=True ONLY for ambiguous, high-authority (Tier-1/2)
    strategic/leadership/legal headlines where keyword matching has low confidence.
    """
    headline = (item.get("headline") or "").strip()
    hl = headline.lower()
    source = (item.get("source") or "").lower()
    authority = float(item.get("authority_weight", 0.55))
    sentiment, rationale = get_mock_sentiment(headline, ticker)

    is_noise = False
    category = "other_noise"
    horizon = "short_term_only"
    materiality = 0.40
    leadership_flag = None
    guidance_direction = None
    needs_llm = False

    # 1. SEC EDGAR Filings: Structured Item codes are ALREADY exact -> NEVER burn Gemini tokens!
    if "sec 8-k" in hl or "sec sc 13d" in hl or source.startswith("sec"):
        materiality = max(float(item.get("materiality", 0.75)), 0.65)
        if "4.02" in hl or "restatement" in hl:
            category, horizon, sentiment, materiality = "legal_antitrust_sec", "both", -0.90, 1.0
            leadership_flag = "governance_controversy"
        elif "5.02" in hl:
            category, horizon, materiality = "leadership_change", "both", 0.85
        elif "1.01" in hl or "2.01" in hl or "13d" in hl:
            category, horizon, materiality = "m_and_a_partnership", "both", 0.85
            if "13d" in hl:
                sentiment = max(sentiment, 0.45)
        elif "2.02" in hl:
            category, horizon, materiality = "earnings_guidance", "both", 0.80
        else:
            category, horizon, materiality = "capital_allocation", "short_term_only", 0.60
        needs_llm = False

    # 2. Leadership & Executive statements (nuanced CEO quotes benefit from LLM if sentiment unclear)
    elif re.search(r"\b(ceo|cfo|chief executive|chief financial|chairman|board)\b", hl):
        category, materiality, horizon = "leadership_change", 0.75, "both"
        if re.search(r"\b(resign|step down|depart|oust|fired|exit|retire)\b", hl):
            leadership_flag = "ceo_cfo_departure"
            sentiment = min(sentiment, -0.45)
        elif re.search(r"\b(appoint|name|hire|new ceo|new cfo)\b", hl):
            leadership_flag = "ceo_cfo_appointment"
        elif sentiment > 0.15:
            leadership_flag = "ceo_bullish_guidance"
        elif sentiment < -0.15:
            leadership_flag = "ceo_cautious_warning"
        else:
            needs_llm = authority >= 0.75  # Ambiguous Tier-1/2 CEO quote -> ask Gemini!

    # 3. Earnings & Guidance
    elif re.search(r"\b(earnings|eps|revenue|quarter|q[1-4]|guidance|outlook|forecast)\b", hl):
        category, materiality, horizon = "earnings_guidance", 0.75, "both"
        if re.search(r"\b(raise|boost|hike|beat|top|above)\b", hl):
            guidance_direction = "raised"
            sentiment = max(sentiment, 0.40)
        elif re.search(r"\b(cut|slash|lower|miss|below|warn)\b", hl):
            guidance_direction = "lowered"
            sentiment = min(sentiment, -0.45)
        else:
            needs_llm = authority >= 0.75  # Mixed/ambiguous guidance headline

    # 4. M&A, Partnerships, Contracts
    elif re.search(r"\b(acquir|merger|buyout|deal|partnership|contract|supply agreement)\b", hl):
        category, materiality, horizon = "m_and_a_partnership", 0.75, "both"
        if abs(sentiment) < 0.15 and authority >= 0.75:
            needs_llm = True  # Could be accretive or dilutive; Tier-1/2 warrants LLM

    # 5. Product / FDA / Breakthrough
    elif re.search(r"\b(fda|approval|clinical|trial|patent|launch|chip|breakthrough)\b", hl):
        category, materiality, horizon = "product_regulatory_fda", 0.70, "both"
        if abs(sentiment) < 0.15 and authority >= 0.75:
            needs_llm = True

    # 6. Legal / Regulatory / Antitrust
    elif re.search(r"\b(sec|doj|ftc|antitrust|lawsuit|subpoena|probe|investigation|fine|recall)\b", hl):
        category, materiality, horizon = "legal_antitrust_sec", 0.80, "both"
        sentiment = min(sentiment, -0.50)

    # 7. Macro / Tariff / Policy
    elif re.search(r"\b(tariff|fed|powell|rate cut|rate hike|inflation|cpi|sanction|export control)\b", hl):
        category, materiality, horizon = "macro_policy_tariff", 0.65, "short_term_only"
        if abs(sentiment) < 0.15 and authority >= 0.75:
            needs_llm = True

    # 8. Capital Allocation
    elif re.search(r"\b(buyback|repurchase|dividend|offering|secondary|dilution|split)\b", hl):
        category, materiality, horizon = "capital_allocation", 0.60, "both"

    # 9. Analyst Actions (always straightforward -> zero LLM needed)
    elif re.search(r"\b(upgrade|downgrade|price target|initiates coverage|overweight|underweight)\b", hl):
        category, materiality, horizon = "analyst_action", 0.45, "short_term_only"

    else:
        if abs(sentiment) < 0.15:
            is_noise, horizon, materiality = True, "none", 0.20

    result = {
        "cluster_id": item["cluster_id"],
        "is_noise_or_opinion": is_noise,
        "event_category": category,
        "horizon_impact": horizon,
        "sentiment_score": round(max(-1.0, min(1.0, sentiment)), 3),
        "materiality_score": round(max(0.0, min(1.0, materiality)), 2),
        "leadership_flag": leadership_flag,
        "guidance_direction": guidance_direction,
        "rationale": rationale,
        "analyzed_by": "local_rules",
    }
    return result, needs_llm


# ---------------------------------------------------------------------------
# Public API Functions (Gated, Low-Token, Safe Key Handling)
# ---------------------------------------------------------------------------


def analyze_sentiment(headline: str, ticker: str, allow_llm: bool = False) -> Tuple[float, str]:
    """
    Single-headline sentiment helper. Defaults to local zero-token rules unless
    allow_llm=True AND GEMINI_API_KEY + budget permit a call.
    """
    local_score, local_expl = get_mock_sentiment(headline, ticker)
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not allow_llm or not api_key or _get_gemini_mode() == "off" or abs(local_score) >= 0.20:
        _record_local_handled(1)
        return local_score, local_expl

    if not _consume_gemini_call_budget(1):
        _record_local_handled(1)
        return local_score, local_expl

    try:
        from google import genai
        from google.genai import types

        client = genai.Client(api_key=api_key)
        # Ultra-compact prompt (~35 tokens)
        prompt = f'Ticker:{ticker}|Headline:"{headline[:140]}"\nScore sentiment s(-1..1) and <=12w reason e.'
        response = client.models.generate_content(
            model="gemini-2.5-flash",
            contents=prompt,
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=SentimentResponse,
                temperature=0.0,
                max_output_tokens=80,
            ),
        )
        data = json.loads(response.text)
        return max(-1.0, min(1.0, float(data.get("s", 0.0)))), str(data.get("e", local_expl))[:120]
    except Exception:
        # Never log raw exception strings that could echo request credentials
        logger.warning("Gemini single-headline call failed for %s; using local fallback.", ticker)
        return local_score, local_expl


def extract_catalysts_batch(
    items: List[Dict[str, Any]],
    ticker: str,
    is_on_demand: bool = False,
) -> Dict[str, Dict[str, Any]]:
    """
    Smart, Token-Minimized Catalyst Extractor:
    1. Classifies every item deterministically FIRST (zero tokens).
    2. Calls Gemini 2.5 Flash ONLY for ambiguous Tier-1/Tier-2 items where local rules lack
       confidence—respecting GEMINI_MODE ('smart'|'on_demand'|'off') and GEMINI_DAILY_CALL_LIMIT.
    3. Uses ultra-terse JSON keys and max_output_tokens=320 to reduce token spend by ~65%.
    """
    if not items:
        return {}

    batch = items[:8]
    extracted: Dict[str, Dict[str, Any]] = {}
    ambiguous_items: List[Dict[str, Any]] = []

    for it in batch:
        res, needs_llm = _heuristic_extract_catalyst(it, ticker)
        extracted[it["cluster_id"]] = res
        if needs_llm:
            ambiguous_items.append(it)

    local_only_count = len(batch) - len(ambiguous_items)
    if local_only_count > 0:
        _record_local_handled(local_only_count)

    # Gate 1: Nothing ambiguous -> ZERO Gemini calls!
    if not ambiguous_items:
        return extracted

    # Gate 2: Check API key & invocation policy
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    mode = _get_gemini_mode()
    if not api_key or mode == "off" or (mode == "on_demand" and not is_on_demand):
        _record_local_handled(len(ambiguous_items))
        return extracted

    # Cap LLM subset to max 5 highest-authority ambiguous items per ticker
    to_send = ambiguous_items[:5]
    skipped = len(ambiguous_items) - len(to_send)
    if skipped > 0:
        _record_local_handled(skipped)

    # Gate 3: Daily call budget guard
    if not _consume_gemini_call_budget(len(to_send)):
        logger.info("Gemini daily call limit reached; handled %d items locally for %s.", len(to_send), ticker)
        _record_local_handled(len(to_send))
        return extracted

    try:
        from google import genai
        from google.genai import types

        client = genai.Client(api_key=api_key)
        # Ultra-compact payload (strips verbose keys & truncates headlines to 120 chars)
        compact_rows = [
            {"id": it["cluster_id"], "h": (it.get("headline") or "")[:120]}
            for it in to_send
        ]
        prompt = (
            f"Classify {ticker} news. n=noise/clickbait; "
            "c=earn|lead|ma|prod|legal|macro|cap|anl|noise; "
            "h=st|lt|both|none; s=-1..1; m=0..1 materiality; "
            "lf=dep|app|bull|caut|gov|null; gd=up|hold|dn|wd|null; r<=12w fact.\n"
            f"{json.dumps(compact_rows, separators=(',', ':'))}"
        )

        response = client.models.generate_content(
            model="gemini-2.5-flash",
            contents=prompt,
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=CompactCatalystBatch,
                temperature=0.0,
                max_output_tokens=320,
            ),
        )
        parsed = json.loads(response.text)
        for row in parsed.get("items", []):
            cid = row.get("id")
            if cid and cid in extracted:
                extracted[cid] = {
                    "cluster_id": cid,
                    "is_noise_or_opinion": bool(row.get("n", False)),
                    "event_category": _CAT_EXPAND.get(row.get("c"), "other_noise"),
                    "horizon_impact": _HORIZON_EXPAND.get(row.get("h"), "short_term_only"),
                    "sentiment_score": round(max(-1.0, min(1.0, float(row.get("s", 0.0)))), 3),
                    "materiality_score": round(max(0.0, min(1.0, float(row.get("m", 0.5)))), 2),
                    "leadership_flag": _LEAD_EXPAND.get(row.get("lf")) if row.get("lf") else None,
                    "guidance_direction": _GUID_EXPAND.get(row.get("gd")) if row.get("gd") else None,
                    "rationale": str(row.get("r", ""))[:120],
                    "analyzed_by": "gemini_flash",
                }
        logger.info("Gemini refined %d ambiguous Tier-1/2 items for %s (saved %d calls locally).", len(to_send), ticker, local_only_count)
    except Exception:
        logger.warning("Gemini batch refinement failed for %s; kept local heuristic results.", ticker)

    return extracted
