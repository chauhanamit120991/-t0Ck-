"""
Zero-Key, Lite Market Intelligence & Noise-Filtering Engine for $t0ck$.

Pulls macroeconomic, policy, earnings expectations, SEC EDGAR (Form 8-K / Form 4),
multi-source news, sector relative strength, and real option-chain volatility metrics
using 100% free, zero-API-key public endpoints (plus optional SEC_USER_AGENT env var).

Security guarantees:
- Strict TLS 1.2+ certificate verification (never disables SSL verification).
- Explicit outbound hostname allow-list to prevent SSRF.
- Hardened XML parsing that rejects DOCTYPE/ENTITY declarations (prevents XXE).
- Strict ticker validation against an allow-list regex.
"""

import csv
import hashlib
import io
import json
import logging
import math
import os
import re
import ssl
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote_plus, urlparse
import xml.etree.ElementTree as ET

import certifi
import httpx
import numpy as np
import pandas as pd
import yfinance as yf

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Security & Networking Guardrails
# ---------------------------------------------------------------------------

TICKER_REGEX = re.compile(r"^[A-Z0-9\.\-\^=]{1,15}$")

ALLOWED_UPSTREAM_HOSTS = frozenset({
    "fred.stlouisfed.org",
    "api.bls.gov",
    "www.federalreserve.gov",
    "www.federalregister.gov",
    "api.fiscaldata.treasury.gov",
    "data.sec.gov",
    "www.sec.gov",
    "news.google.com",
    "api.gdeltproject.org",
    "raw.githubusercontent.com",
    "query1.finance.yahoo.com",
    "query2.finance.yahoo.com",
})

# Polite SEC EDGAR User-Agent (can be customized via SEC_USER_AGENT env var)
DEFAULT_SEC_USER_AGENT = os.getenv(
    "SEC_USER_AGENT",
    "CapitalIntelResearch/2.0 (contact: research-alerts@capitalintel.local)",
)
STANDARD_USER_AGENT = "CapitalIntelResearch/2.0 (+https://localhost)"

# Rate-limiter state for SEC EDGAR (max 10 req/s; we cap safely at ~5 req/s)
_sec_lock = threading.Lock()
_last_sec_request_ts = 0.0

# Lightweight in-memory CIK cache (rebuilt lazily from SEC company_tickers.json; never bloats SQLite)
_cik_cache_lock = threading.Lock()
_cik_map: Dict[str, str] = {}
_cik_loaded_at: float = 0.0

# Lightweight in-memory Sector ETF 20-day return cache (TTL 15 min)
_sector_cache_lock = threading.Lock()
_sector_returns_cache: Dict[str, Dict[str, float]] = {}
_sector_cache_ts: float = 0.0

SECTOR_ETF_MAP: Dict[str, str] = {
    "Technology": "XLK",
    "Financial Services": "XLF",
    "Energy": "XLE",
    "Healthcare": "XLV",
    "Industrials": "XLI",
    "Consumer Cyclical": "XLY",
    "Consumer Defensive": "XLP",
    "Communication Services": "XLC",
    "Real Estate": "XLRE",
    "Utilities": "XLU",
    "Basic Materials": "XLB",
    "Other": "SPY",
}

# ---------------------------------------------------------------------------
# Safe HTTP & Hardened XML Utilities
# ---------------------------------------------------------------------------


def validate_ticker(ticker: str) -> str:
    """Validates and normalizes a ticker symbol against an allow-list regex."""
    if not ticker or not isinstance(ticker, str):
        raise ValueError("Ticker must be a non-empty string.")
    cleaned = ticker.upper().strip()
    if not TICKER_REGEX.match(cleaned):
        raise ValueError("Invalid ticker symbol format.")
    return cleaned


def _verify_allowed_url(url: str) -> None:
    """Ensures outbound HTTP calls only target HTTPS on explicitly allow-listed hosts."""
    parsed = urlparse(url)
    if parsed.scheme != "https":
        raise ValueError(f"Refused non-HTTPS upstream URL scheme: {parsed.scheme}")
    host = (parsed.hostname or "").lower()
    if host not in ALLOWED_UPSTREAM_HOSTS:
        raise ValueError(f"Refused non-allowlisted upstream host: {host}")


def _build_tls_context() -> ssl.SSLContext:
    ctx = ssl.create_default_context(cafile=certifi.where())
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    return ctx


def safe_http_get(
    url: str,
    *,
    headers: Optional[Dict[str, str]] = None,
    params: Optional[Dict[str, Any]] = None,
    timeout: float = 12.0,
    is_sec: bool = False,
) -> httpx.Response:
    """Performs a TLS-verified, host-allowlisted HTTP GET request."""
    _verify_allowed_url(url)

    if is_sec:
        global _last_sec_request_ts
        with _sec_lock:
            elapsed = time.monotonic() - _last_sec_request_ts
            if elapsed < 0.20:  # Max 5 req/sec (well below SEC's 10 req/sec limit)
                time.sleep(0.20 - elapsed)
            _last_sec_request_ts = time.monotonic()

    req_headers = {
        "User-Agent": DEFAULT_SEC_USER_AGENT if is_sec else STANDARD_USER_AGENT,
        "Accept-Encoding": "gzip, deflate",
    }
    if headers:
        req_headers.update(headers)

    with httpx.Client(
        verify=_build_tls_context(),
        timeout=timeout,
        follow_redirects=False,
    ) as client:
        resp = client.get(url, headers=req_headers, params=params)
        resp.raise_for_status()
        return resp


def safe_parse_xml(xml_text: str) -> ET.Element:
    """
    Hardened XML parser: rejects DOCTYPE, ENTITY, and XInclude directives before parsing
    to prevent XXE and billion-laughs DoS attacks without external XML libraries.
    """
    if not xml_text or len(xml_text) > 5_000_000:
        raise ValueError("XML payload empty or exceeds 5MB safety limit.")
    upper_sample = xml_text[:4000].upper()
    if "<!DOCTYPE" in upper_sample or "<!ENTITY" in upper_sample or "XINCLUDE" in upper_sample:
        raise ValueError("Unsafe XML construct (DOCTYPE/ENTITY/XInclude) rejected.")
    return ET.fromstring(xml_text)


# ---------------------------------------------------------------------------
# Pillar 1: Zero-Key Macroeconomic & Government Policy Intelligence
# ---------------------------------------------------------------------------

FRED_SERIES = [
    "DFF",           # Effective Federal Funds Rate (%)
    "DFEDTARU",      # Fed Funds Target Range - Upper Limit (%)
    "CPIAUCSL",      # Headline CPI Index (Monthly)
    "CPILFESL",      # Core CPI Index (Monthly)
    "PCEPILFE",      # Core PCE Price Index (Monthly)
    "DGS10",         # 10-Year Treasury Yield (%)
    "DGS2",          # 2-Year Treasury Yield (%)
    "T10Y2Y",        # 10Y-2Y Yield Curve Spread (%)
    "UNRATE",        # Unemployment Rate (%)
    "BAMLH0A0HYM2",  # ICE BofA US High Yield Credit OAS (%)
]


def _fetch_fred_csv_latest(series_id: str, lookback_days: int = 430) -> Dict[str, Optional[float]]:
    """
    Fetches a single FRED series via public fredgraph.csv (ZERO API KEY needed)
    for the last ~14 months and returns latest value, prior value, 5-obs change, and YoY %.
    """
    cosd = (datetime.now(timezone.utc) - timedelta(days=lookback_days)).strftime("%Y-%m-%d")
    url = f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={series_id}&cosd={cosd}"
    resp = safe_http_get(url, timeout=12.0)

    rows: List[Tuple[str, float]] = []
    reader = csv.reader(io.StringIO(resp.text))
    header = next(reader, None)
    if not header or len(header) < 2:
        return {}
    for row in reader:
        if len(row) < 2:
            continue
        dt_str, val_str = row[0].strip(), row[1].strip()
        if not val_str or val_str == ".":
            continue
        try:
            rows.append((dt_str, float(val_str)))
        except ValueError:
            continue

    if not rows:
        return {}

    latest_date, latest_val = rows[-1]
    prev_val = rows[-2][1] if len(rows) >= 2 else latest_val
    val_5_ago = rows[-6][1] if len(rows) >= 6 else prev_val

    # YoY calculation (for monthly CPI/PCE index series: compare vs ~12 observations ago)
    yoy_pct = None
    if len(rows) >= 13 and rows[-13][1] != 0:
        yoy_pct = ((latest_val - rows[-13][1]) / abs(rows[-13][1])) * 100.0

    # 3-month annualized trend (catches inflation inflections early)
    ann_3m_pct = None
    if len(rows) >= 4 and rows[-4][1] > 0:
        ratio = latest_val / rows[-4][1]
        if ratio > 0:
            ann_3m_pct = ((ratio ** 4) - 1.0) * 100.0

    return {
        "date": latest_date,
        "value": round(latest_val, 3),
        "prev_value": round(prev_val, 3),
        "delta_1": round(latest_val - prev_val, 3),
        "delta_5": round(latest_val - val_5_ago, 3),
        "yoy_pct": round(yoy_pct, 2) if yoy_pct is not None else None,
        "ann_3m_pct": round(ann_3m_pct, 2) if ann_3m_pct is not None else None,
    }


def fetch_fed_rss_announcements(limit: int = 5) -> List[Dict[str, str]]:
    """Fetches recent Federal Reserve monetary policy releases & speeches (zero key)."""
    feeds = [
        ("Federal Reserve Monetary Policy", "https://www.federalreserve.gov/feeds/press_monetary.xml"),
        ("Federal Reserve Speeches", "https://www.federalreserve.gov/feeds/speeches.xml"),
    ]
    items: List[Dict[str, str]] = []
    for source_label, url in feeds:
        try:
            resp = safe_http_get(url, timeout=10.0)
            root = safe_parse_xml(resp.text)
            for item in root.findall(".//item")[:limit]:
                title = (item.findtext("title") or "").strip()
                pub_date = (item.findtext("pubDate") or "").strip()
                link = (item.findtext("link") or "").strip()
                if title:
                    items.append({
                        "source": source_label,
                        "title": title,
                        "published": pub_date,
                        "url": link if link.startswith("https://") else "",
                        "category": "monetary_policy",
                    })
        except Exception as exc:
            logger.warning("Fed RSS fetch skipped for %s: %s", source_label, exc)
    return items[:limit]


def fetch_federal_register_policy(limit: int = 5) -> List[Dict[str, str]]:
    """
    Fetches recent market-moving Executive Orders & high-impact agency rules
    (tariffs, antitrust, FDA, SEC, Commerce export controls) from Federal Register API (zero key).
    """
    url = "https://www.federalregister.gov/api/v1/documents.json"
    params = {
        "per_page": limit,
        "order": "newest",
        "conditions[term]": "tariff OR semiconductor OR energy OR antitrust OR interest OR artificial intelligence OR pharmaceutical",
        "conditions[type][]": ["PRESDOCU", "RULE"],
    }
    try:
        resp = safe_http_get(url, params=params, timeout=10.0)
        payload = resp.json()
        results = []
        for doc in payload.get("results", [])[:limit]:
            title = (doc.get("title") or "").strip()
            agencies = [a.get("name", "") for a in (doc.get("agencies") or []) if a.get("name")]
            html_url = doc.get("html_url") or ""
            if title:
                results.append({
                    "source": agencies[0] if agencies else "Federal Register",
                    "title": title,
                    "published": doc.get("publication_date") or "",
                    "url": html_url if html_url.startswith("https://") else "",
                    "category": "government_policy",
                })
        return results
    except Exception as exc:
        logger.warning("Federal Register policy fetch failed: %s", exc)
        return []


def fetch_macro_regime_snapshot() -> Dict[str, Any]:
    """
    Builds a compact, high-signal Macroeconomic & Policy Regime snapshot using zero-key sources:
    - FRED direct CSVs (rates, inflation, curve, credit spreads, unemployment)
    - yfinance market regime proxies (^VIX, ^VIX3M, ^GSPC, ^TNX, DX-Y.NYB, HYG/LQD)
    - Federal Reserve RSS + Federal Register API (recent policy announcements)
    """
    fred_data: Dict[str, Dict[str, Any]] = {}
    for sid in FRED_SERIES:
        try:
            d = _fetch_fred_csv_latest(sid)
            if d:
                fred_data[sid] = d
        except Exception as exc:
            logger.warning("FRED CSV fetch failed for %s: %s", sid, exc)

    # Market volatility & credit proxies from yfinance
    vix = vix_3m = vix_sma_20 = sp500 = sp500_sma_50 = tnx = dxy = None
    hyg_lqd_5d_chg = None
    try:
        vix_h = yf.Ticker("^VIX").history(period="1mo")
        if not vix_h.empty:
            vix = float(vix_h["Close"].iloc[-1])
            vix_sma_20 = float(vix_h["Close"].tail(20).mean())
    except Exception:
        pass

    try:
        vix3m_h = yf.Ticker("^VIX3M").history(period="5d")
        if not vix3m_h.empty:
            vix_3m = float(vix3m_h["Close"].iloc[-1])
    except Exception:
        pass

    try:
        sp_h = yf.Ticker("^GSPC").history(period="3mo")
        if not sp_h.empty:
            sp500 = float(sp_h["Close"].iloc[-1])
            if len(sp_h) >= 50:
                sp500_sma_50 = float(sp_h["Close"].tail(50).mean())
    except Exception:
        pass

    try:
        tnx_h = yf.Ticker("^TNX").history(period="10d")
        if not tnx_h.empty:
            tnx = float(tnx_h["Close"].iloc[-1])
    except Exception:
        pass

    try:
        dxy_h = yf.Ticker("DX-Y.NYB").history(period="10d")
        if not dxy_h.empty:
            dxy = float(dxy_h["Close"].iloc[-1])
    except Exception:
        pass

    try:
        hyg_h = yf.Ticker("HYG").history(period="10d")
        lqd_h = yf.Ticker("LQD").history(period="10d")
        if len(hyg_h) >= 6 and len(lqd_h) >= 6:
            hyg_ret = (float(hyg_h["Close"].iloc[-1]) / float(hyg_h["Close"].iloc[-6]) - 1.0) * 100.0
            lqd_ret = (float(lqd_h["Close"].iloc[-1]) / float(lqd_h["Close"].iloc[-6]) - 1.0) * 100.0
            hyg_lqd_5d_chg = round(hyg_ret - lqd_ret, 2)
    except Exception:
        pass

    # Extract key macro figures (gracefully falling back to market proxies if FRED is temporarily unreachable)
    fed_funds = fred_data.get("DFF", {}).get("value")
    fed_target_upper = fred_data.get("DFEDTARU", {}).get("value")
    fed_funds_delta = fred_data.get("DFEDTARU", {}).get("delta_1") or fred_data.get("DFF", {}).get("delta_5") or 0.0
    cpi_yoy = fred_data.get("CPIAUCSL", {}).get("yoy_pct")
    core_cpi_yoy = fred_data.get("CPILFESL", {}).get("yoy_pct")
    core_cpi_3m_ann = fred_data.get("CPILFESL", {}).get("ann_3m_pct")
    core_pce_yoy = fred_data.get("PCEPILFE", {}).get("yoy_pct")
    unemployment = fred_data.get("UNRATE", {}).get("value")
    yield_10y = fred_data.get("DGS10", {}).get("value") or tnx
    yield_10y_5d_bps = round((fred_data.get("DGS10", {}).get("delta_5") or 0.0) * 100.0, 1)
    yield_2y = fred_data.get("DGS2", {}).get("value")
    yield_curve = fred_data.get("T10Y2Y", {}).get("value")
    if yield_curve is None and yield_10y is not None and yield_2y is not None:
        yield_curve = round(yield_10y - yield_2y, 3)

    hy_oas_pct = fred_data.get("BAMLH0A0HYM2", {}).get("value")
    hy_oas_bps = round(hy_oas_pct * 100.0, 0) if hy_oas_pct is not None else None
    hy_oas_5d_bps = round((fred_data.get("BAMLH0A0HYM2", {}).get("delta_5") or 0.0) * 100.0, 1)

    vix_term_ratio = round(vix / vix_3m, 3) if (vix and vix_3m and vix_3m > 0) else None

    # Rate Stance Label
    rate_stance = "Holding Steady"
    if fed_funds_delta and fed_funds_delta <= -0.20:
        rate_stance = "Rate Cut Cycle (Easing)"
    elif fed_funds_delta and fed_funds_delta >= 0.20:
        rate_stance = "Rate Hike / Tightening"

    # Classify Macro Regime (drives Short-Term & Long-Term score overlays)
    regime = "Risk-On Expansion"
    regime_theme = "emerald"
    st_multiplier = 1.0
    lt_contrarian_bonus = 0.0
    regime_drivers: List[str] = []

    is_panic = (vix is not None and vix >= 30.0) or (vix_term_ratio is not None and vix_term_ratio > 1.05)
    is_rate_shock = (
        yield_10y_5d_bps >= 20.0
        or (core_cpi_3m_ann is not None and core_cpi_yoy is not None and core_cpi_3m_ann > core_cpi_yoy + 0.6)
        or (core_pce_yoy is not None and core_pce_yoy >= 3.2)
    )
    is_stress = (
        (vix is not None and vix >= 20.0)
        or (hy_oas_5d_bps >= 40.0)
        or (hy_oas_bps is not None and hy_oas_bps >= 450)
        or (sp500 is not None and sp500_sma_50 is not None and sp500 < sp500_sma_50)
    )

    if is_panic:
        regime = "Panic & Capitulation"
        regime_theme = "rose"
        st_multiplier = 0.70  # High IV crush & whipsaw risk; avoid naked long options
        lt_contrarian_bonus = 8.0  # Historically strong entry for quality long-term compounders
        regime_drivers.append(f"VIX panic/backwardation ({vix:.1f})" if vix else "Extreme volatility spike")
    elif is_rate_shock:
        regime = "Rate / Inflation Shock"
        regime_theme = "amber"
        st_multiplier = 0.85
        regime_drivers.append(
            f"10Y yield surged {yield_10y_5d_bps:+.0f} bps in 5d"
            if yield_10y_5d_bps >= 20.0
            else f"Inflation running hot (Core CPI {core_cpi_yoy}% / 3m ann {core_cpi_3m_ann}%)"
        )
    elif is_stress:
        regime = "Elevated Stress / Risk-Off"
        regime_theme = "amber"
        st_multiplier = 0.85
        if vix and vix >= 20.0:
            regime_drivers.append(f"VIX elevated at {vix:.1f}")
        if hy_oas_5d_bps >= 40.0:
            regime_drivers.append(f"Credit spreads widened {hy_oas_5d_bps:+.0f} bps")
        if sp500 and sp500_sma_50 and sp500 < sp500_sma_50:
            regime_drivers.append("S&P 500 trading below 50-day SMA")
    else:
        regime = "Risk-On Expansion"
        regime_theme = "emerald"
        st_multiplier = 1.05
        regime_drivers.append("Contained VIX, stable credit spreads, supportive trend.")

    if yield_curve is not None and yield_curve < 0:
        regime_drivers.append(f"Yield curve inverted (10Y-2Y: {yield_curve:+.2f}%)")

    # Fetch recent policy announcements (compact top 6 combined)
    policy_updates = fetch_fed_rss_announcements(limit=3) + fetch_federal_register_policy(limit=3)

    return {
        "regime": regime,
        "regime_theme": regime_theme,
        "rate_stance": rate_stance,
        "st_multiplier": st_multiplier,
        "lt_contrarian_bonus": lt_contrarian_bonus,
        "regime_drivers": regime_drivers,
        "indicators": {
            "fed_funds_rate": fed_funds,
            "fed_target_upper": fed_target_upper,
            "cpi_yoy_pct": cpi_yoy,
            "core_cpi_yoy_pct": core_cpi_yoy,
            "core_cpi_3m_ann_pct": core_cpi_3m_ann,
            "core_pce_yoy_pct": core_pce_yoy,
            "unemployment_pct": unemployment,
            "yield_10y": round(yield_10y, 2) if yield_10y is not None else None,
            "yield_10y_5d_bps": yield_10y_5d_bps,
            "yield_2y": round(yield_2y, 2) if yield_2y is not None else None,
            "yield_curve_10y_2y": round(yield_curve, 2) if yield_curve is not None else None,
            "hy_credit_spread_bps": hy_oas_bps,
            "hy_credit_5d_bps": hy_oas_5d_bps,
            "hyg_lqd_5d_chg_pct": hyg_lqd_5d_chg,
            "vix": round(vix, 2) if vix is not None else None,
            "vix_sma_20": round(vix_sma_20, 2) if vix_sma_20 is not None else None,
            "vix_term_ratio": vix_term_ratio,
            "dxy": round(dxy, 2) if dxy is not None else None,
            "sp500": round(sp500, 2) if sp500 is not None else None,
        },
        "policy_updates": policy_updates[:6],
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }


# ---------------------------------------------------------------------------
# Pillar 2: Zero-Key Corporate Earnings, Surprises & Growth Expectations
# ---------------------------------------------------------------------------


def _safe_float(val: Any) -> Optional[float]:
    if val is None:
        return None
    try:
        f = float(val)
        return None if (math.isnan(f) or math.isinf(f)) else f
    except (ValueError, TypeError):
        return None


def compute_earnings_intelligence(ticker_obj: yf.Ticker, info: Dict[str, Any]) -> Dict[str, Any]:
    """
    Computes quarterly EPS & Revenue beats/misses, Actual vs. Expected YoY growth delta,
    4-quarter beat consistency, days to next earnings, and 7d/30d analyst revision velocity
    using yfinance (zero key).
    """
    result: Dict[str, Any] = {
        "last_eps_actual": None,
        "last_eps_est": None,
        "last_eps_surprise_pct": None,
        "last_report_date": None,
        "days_since_earnings": None,
        "next_earnings_date": None,
        "days_to_earnings": None,
        "eps_beat_count_4q": 0,
        "eps_quarters_checked": 0,
        "avg_eps_surprise_4q_pct": None,
        "actual_rev_yoy_pct": None,
        "expected_rev_yoy_pct": None,
        "rev_growth_delta_pp": None,
        "expected_eps_growth_next_y_pct": None,
        "forward_pe": None,
        "trailing_pe": None,
        "computed_peg": None,
        "fcf_margin_pct": None,
        "fcf_yield_pct": None,
        "op_margin_pct": None,
        "op_margin_yoy_delta_pp": None,
        "growth_decelerating": False,
        "net_debt_to_ebitda": None,
        "rev_up_30d": 0,
        "rev_down_30d": 0,
        "revision_breadth_30d": 0.0,
    }

    now_utc = datetime.now(timezone.utc)

    # 1. Historical & upcoming earnings dates + EPS surprises
    try:
        ed = ticker_obj.earnings_dates
        if ed is not None and not ed.empty:
            past_rows = []
            future_dates = []
            for idx, row in ed.iterrows():
                dt = idx.to_pydatetime()
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                else:
                    dt = dt.astimezone(timezone.utc)

                rep = _safe_float(row.get("Reported EPS"))
                est = _safe_float(row.get("EPS Estimate"))
                surp = _safe_float(row.get("Surprise(%)"))

                if rep is not None and dt <= now_utc + timedelta(days=1):
                    # Compute safe surprise % if yfinance didn't supply it
                    if surp is None and est is not None:
                        surp = ((rep - est) / max(abs(est), 0.05)) * 100.0
                    elif surp is not None and abs(surp) <= 1.5 and est is not None:
                        # yfinance occasionally returns decimal vs percent depending on version; verify
                        recalc = ((rep - est) / max(abs(est), 0.05)) * 100.0
                        if abs(recalc - surp * 100.0) < abs(recalc - surp):
                            surp = surp * 100.0
                    past_rows.append((dt, rep, est, surp))
                elif dt > now_utc:
                    future_dates.append(dt)

            past_rows.sort(key=lambda x: x[0], reverse=True)
            if past_rows:
                last_dt, last_rep, last_est, last_surp = past_rows[0]
                result["last_report_date"] = last_dt.strftime("%Y-%m-%d")
                result["days_since_earnings"] = max(0, (now_utc - last_dt).days)
                result["last_eps_actual"] = round(last_rep, 3)
                result["last_eps_est"] = round(last_est, 3) if last_est is not None else None
                result["last_eps_surprise_pct"] = round(last_surp, 2) if last_surp is not None else None

                last_4 = past_rows[:4]
                result["eps_quarters_checked"] = len(last_4)
                beats = sum(1 for r in last_4 if r[3] is not None and r[3] > 0)
                surps = [r[3] for r in last_4 if r[3] is not None]
                result["eps_beat_count_4q"] = beats
                if surps:
                    result["avg_eps_surprise_4q_pct"] = round(float(np.mean(surps)), 2)

            if future_dates:
                next_dt = min(future_dates)
                result["next_earnings_date"] = next_dt.strftime("%Y-%m-%d")
                result["days_to_earnings"] = max(0, (next_dt - now_utc).days)
    except Exception as exc:
        logger.debug("earnings_dates unavailable: %s", exc)

    # 2. Forward Revenue & Earnings Growth Estimates + Actual vs Expected Growth Delta
    try:
        rev_est = ticker_obj.revenue_estimate
        if rev_est is not None and not rev_est.empty:
            for key in ("0q", "+1q", "0y"):
                if key in rev_est.index:
                    sg = _safe_float(rev_est.loc[key].get("growth"))
                    if sg is not None:
                        result["expected_rev_yoy_pct"] = round(sg * 100.0 if abs(sg) < 5 else sg, 2)
                        break
    except Exception:
        pass

    try:
        eps_est_df = ticker_obj.earnings_estimate
        if eps_est_df is not None and not eps_est_df.empty:
            for key in ("+1y", "0y"):
                if key in eps_est_df.index:
                    eg = _safe_float(eps_est_df.loc[key].get("growth"))
                    if eg is not None:
                        result["expected_eps_growth_next_y_pct"] = round(eg * 100.0 if abs(eg) < 5 else eg, 2)
                        break
    except Exception:
        pass

    # Actual YoY Revenue Growth & FCF Margin from info / quarterly statements
    rev_growth_info = _safe_float(info.get("revenueGrowth"))
    if rev_growth_info is not None:
        result["actual_rev_yoy_pct"] = round(rev_growth_info * 100.0, 2)
    else:
        try:
            q_inc = ticker_obj.quarterly_income_stmt
            if q_inc is not None and not q_inc.empty and q_inc.shape[1] >= 5:
                for row_name in ("Total Revenue", "Operating Revenue"):
                    if row_name in q_inc.index:
                        r_now = _safe_float(q_inc.loc[row_name].iloc[0])
                        r_yoy = _safe_float(q_inc.loc[row_name].iloc[4])
                        if r_now is not None and r_yoy and r_yoy > 0:
                            result["actual_rev_yoy_pct"] = round(((r_now - r_yoy) / r_yoy) * 100.0, 2)
                            break
        except Exception:
            pass

    if result["actual_rev_yoy_pct"] is not None and result["expected_rev_yoy_pct"] is not None:
        result["rev_growth_delta_pp"] = round(
            result["actual_rev_yoy_pct"] - result["expected_rev_yoy_pct"], 2
        )

    # 3. 30-Day Analyst EPS Revision Momentum
    try:
        revs = ticker_obj.eps_revisions
        if revs is not None and not revs.empty:
            row_key = "0q" if "0q" in revs.index else revs.index[0]
            up30 = int(_safe_float(revs.loc[row_key].get("upLast30days")) or 0)
            dn30 = int(_safe_float(revs.loc[row_key].get("downLast30days")) or 0)
            result["rev_up_30d"] = up30
            result["rev_down_30d"] = dn30
            total_rev = up30 + dn30
            if total_rev > 0:
                result["revision_breadth_30d"] = round((up30 - dn30) / total_rev, 3)
    except Exception:
        pass

    # 4. Reliable Forward P/E, Computed PEG, FCF Yield (4-5%+ target), Margin Expansion & Growth Deceleration
    forward_pe = _safe_float(info.get("forwardPE"))
    trailing_pe = _safe_float(info.get("trailingPE"))
    result["forward_pe"] = round(forward_pe, 2) if (forward_pe and forward_pe > 0) else None
    result["trailing_pe"] = round(trailing_pe, 2) if (trailing_pe and trailing_pe > 0) else None

    raw_peg = _safe_float(info.get("pegRatio")) or _safe_float(info.get("trailingPegRatio"))
    eps_g = result["expected_eps_growth_next_y_pct"]
    if raw_peg is not None and 0 < raw_peg < 20:
        result["computed_peg"] = round(raw_peg, 2)
    elif forward_pe and forward_pe > 0 and eps_g and eps_g > 2.0:
        result["computed_peg"] = round(forward_pe / eps_g, 2)
    elif trailing_pe and trailing_pe > 0 and eps_g and eps_g > 2.0:
        result["computed_peg"] = round(trailing_pe / eps_g, 2)

    fcf = _safe_float(info.get("freeCashflow"))
    tot_rev = _safe_float(info.get("totalRevenue"))
    mkt_cap = _safe_float(info.get("marketCap"))
    if fcf is not None and tot_rev and tot_rev > 0:
        result["fcf_margin_pct"] = round((fcf / tot_rev) * 100.0, 2)
    if fcf is not None and mkt_cap and mkt_cap > 0:
        result["fcf_yield_pct"] = round((fcf / mkt_cap) * 100.0, 2)

    op_margin = _safe_float(info.get("operatingMargins"))
    if op_margin is not None:
        result["op_margin_pct"] = round(op_margin * 100.0, 2)

    # Operating Margin Expansion (Latest Quarter vs Year-Ago Quarter)
    try:
        q_inc = ticker_obj.quarterly_income_stmt
        if q_inc is not None and not q_inc.empty and q_inc.shape[1] >= 5:
            rev_row = next((r for r in ("Total Revenue", "Operating Revenue") if r in q_inc.index), None)
            op_row = next((r for r in ("Operating Income", "EBIT") if r in q_inc.index), None)
            if rev_row and op_row:
                r0, r4 = _safe_float(q_inc.loc[rev_row].iloc[0]), _safe_float(q_inc.loc[rev_row].iloc[4])
                o0, o4 = _safe_float(q_inc.loc[op_row].iloc[0]), _safe_float(q_inc.loc[op_row].iloc[4])
                if r0 and r4 and r0 > 0 and r4 > 0 and o0 is not None and o4 is not None:
                    m0 = (o0 / r0) * 100.0
                    m4 = (o4 / r4) * 100.0
                    result["op_margin_yoy_delta_pp"] = round(m0 - m4, 2)
    except Exception:
        pass

    # Detect Growth Deceleration (Sell Trigger): forward revenue growth dropping >5pp below trailing YoY or negative
    act_r = result["actual_rev_yoy_pct"]
    exp_r = result["expected_rev_yoy_pct"]
    if (act_r is not None and act_r < 0.0) or (
        act_r is not None and exp_r is not None and exp_r < act_r - 5.0 and exp_r < 10.0
    ):
        result["growth_decelerating"] = True

    tot_debt = _safe_float(info.get("totalDebt"))
    tot_cash = _safe_float(info.get("totalCash"))
    ebitda = _safe_float(info.get("ebitda"))
    if tot_debt is not None and tot_cash is not None and ebitda and ebitda > 0:
        result["net_debt_to_ebitda"] = round((tot_debt - tot_cash) / ebitda, 2)

    return result


# ---------------------------------------------------------------------------
# Pillar 3: Zero-Key SEC EDGAR (Form 8-K, Form 4 Insiders) & Noise Filter
# ---------------------------------------------------------------------------

FORM_8K_ITEM_LABELS = {
    "1.01": ("Material Agreement / M&A", "both", 0.85),
    "1.02": ("Termination of Material Agreement", "both", 0.80),
    "1.03": ("Bankruptcy or Receivership", "both", 1.00),
    "2.01": ("Acquisition or Disposition of Assets", "long_term_structural", 0.85),
    "2.02": ("Results of Operations / Earnings Release", "both", 0.80),
    "2.05": ("Restructuring / Exit Costs", "both", 0.70),
    "2.06": ("Material Impairment", "long_term_structural", 0.80),
    "4.02": ("Accounting Restatement / Non-Reliance RED FLAG", "both", 1.00),
    "5.02": ("Executive / Director Departure or Appointment", "both", 0.85),
    "7.01": ("Regulation FD Strategic Disclosure", "short_term_only", 0.60),
    "8.01": ("Other Material Corporate Event", "short_term_only", 0.55),
}


def _resolve_sec_cik(ticker: str) -> Optional[str]:
    """Resolves a US stock ticker to a zero-padded 10-digit SEC CIK (cached in RAM)."""
    global _cik_loaded_at
    if "-" in ticker or "^" in ticker or "=" in ticker:
        return None

    with _cik_cache_lock:
        if _cik_map and (time.time() - _cik_loaded_at) < 86400:
            return _cik_map.get(ticker)

    try:
        resp = safe_http_get("https://www.sec.gov/files/company_tickers.json", is_sec=True, timeout=12.0)
        raw = resp.json()
        new_map: Dict[str, str] = {}
        for entry in raw.values():
            sym = str(entry.get("ticker", "")).upper().strip()
            cik_num = entry.get("cik_str")
            if sym and cik_num is not None:
                new_map[sym] = f"{int(cik_num):010d}"
        with _cik_cache_lock:
            _cik_map.clear()
            _cik_map.update(new_map)
            _cik_loaded_at = time.time()
            return _cik_map.get(ticker)
    except Exception as exc:
        logger.warning("SEC CIK map fetch failed: %s", exc)
        return None


def fetch_sec_8k_and_insiders(ticker: str, days_back: int = 30) -> Dict[str, Any]:
    """
    Fetches recent SEC Form 8-K material filings (with exact Item codes) and
    counts recent Form 4 filings for a ticker directly from data.sec.gov (zero API key).
    """
    ticker = validate_ticker(ticker)
    cik = _resolve_sec_cik(ticker)
    out = {
        "cik": cik,
        "filings_8k": [],
        "has_restatement_veto": False,
        "has_leadership_change_8k": False,
        "recent_form4_count": 0,
    }
    if not cik:
        return out

    cutoff = (datetime.now(timezone.utc) - timedelta(days=days_back)).strftime("%Y-%m-%d")
    url = f"https://data.sec.gov/submissions/CIK{cik}.json"
    try:
        resp = safe_http_get(url, is_sec=True, timeout=12.0)
        recent = resp.json().get("filings", {}).get("recent", {})
        forms = recent.get("form", [])
        dates = recent.get("filingDate", [])
        items_list = recent.get("items", [])
        accessions = recent.get("accessionNumber", [])
        primary_docs = recent.get("primaryDocument", [])

        for i in range(min(len(forms), 120)):
            f_date = dates[i] if i < len(dates) else ""
            if not f_date or f_date < cutoff:
                break
            form = forms[i]
            if form == "4":
                out["recent_form4_count"] += 1
            elif form in ("8-K", "8-K/A", "SC 13D", "SC 13D/A"):
                raw_items = items_list[i] if i < len(items_list) else []
                if isinstance(raw_items, str):
                    raw_items = [x.strip() for x in raw_items.split(",") if x.strip()]

                matched_labels = []
                max_mat = 0.50
                horizon = "short_term_only"
                for code in raw_items:
                    if code in FORM_8K_ITEM_LABELS:
                        lbl, h_imp, mat = FORM_8K_ITEM_LABELS[code]
                        matched_labels.append(f"Item {code}: {lbl}")
                        if mat > max_mat:
                            max_mat = mat
                        if h_imp == "both" or h_imp == "long_term_structural":
                            horizon = h_imp
                    if code == "4.02":
                        out["has_restatement_veto"] = True
                    if code == "5.02":
                        out["has_leadership_change_8k"] = True

                if form.startswith("SC 13D"):
                    matched_labels = ["Schedule 13D: Activist Investor >5% Stake Disclosed"]
                    max_mat = 0.90
                    horizon = "both"

                if not matched_labels:
                    continue

                acc = accessions[i] if i < len(accessions) else ""
                acc_nodash = acc.replace("-", "")
                pdoc = primary_docs[i] if i < len(primary_docs) else ""
                doc_url = (
                    f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{acc_nodash}/{pdoc}"
                    if acc_nodash and pdoc
                    else ""
                )
                out["filings_8k"].append({
                    "accession": acc,
                    "form": form,
                    "filed_date": f_date,
                    "items": raw_items,
                    "headline": f"SEC {form} — {'; '.join(matched_labels[:2])}",
                    "materiality": max_mat,
                    "horizon_impact": horizon,
                    "url": doc_url,
                })
                if len(out["filings_8k"]) >= 5:
                    break
    except Exception as exc:
        logger.warning("SEC submissions fetch failed for %s: %s", ticker, exc)

    return out


def compute_insider_activity(ticker_obj: yf.Ticker, days_back: int = 90) -> Dict[str, Any]:
    """
    Summarizes C-suite open-market insider purchases vs. sales from yfinance insider_transactions
    (zero key), identifying high-conviction cluster buying (>=3 unique buyers).
    """
    summary = {
        "open_market_buys_90d": 0,
        "open_market_sells_90d": 0,
        "unique_buyers_90d": 0,
        "net_buy_value_90d": 0.0,
        "cluster_buying_flag": False,
        "label": "Neutral",
    }
    try:
        df = ticker_obj.insider_transactions
        if df is None or df.empty:
            return summary

        cutoff = datetime.now(timezone.utc) - timedelta(days=days_back)
        buyers = set()
        buy_val = 0.0
        sell_val = 0.0

        for _, row in df.iterrows():
            dt_val = row.get("Start Date")
            if dt_val is not None:
                try:
                    dt = pd.to_datetime(dt_val)
                    if dt.tzinfo is None:
                        dt = dt.tz_localize(timezone.utc)
                    if dt < cutoff:
                        continue
                except Exception:
                    pass

            text = str(row.get("Text") or row.get("Transaction") or "").lower()
            insider_name = str(row.get("Insider") or "").strip()
            val = _safe_float(row.get("Value")) or 0.0

            if "purchase" in text and "option" not in text:
                summary["open_market_buys_90d"] += 1
                if insider_name:
                    buyers.add(insider_name)
                buy_val += abs(val)
            elif "sale" in text:
                summary["open_market_sells_90d"] += 1
                sell_val += abs(val)

        summary["unique_buyers_90d"] = len(buyers)
        summary["net_buy_value_90d"] = round(buy_val - sell_val, 2)
        summary["cluster_buying_flag"] = len(buyers) >= 3

        if summary["cluster_buying_flag"]:
            summary["label"] = f"Strong Cluster Buying ({len(buyers)} insiders)"
        elif summary["open_market_buys_90d"] > 0 and buy_val > sell_val:
            summary["label"] = f"Net Insider Buying ({summary['open_market_buys_90d']} buys)"
        elif summary["open_market_sells_90d"] >= 4 and summary["open_market_buys_90d"] == 0:
            summary["label"] = f"Heavy Insider Selling ({summary['open_market_sells_90d']} sells)"
    except Exception:
        pass
    return summary


# ---------------------------------------------------------------------------
# 5-Stage News Noise Filter & Multi-Source Collector (Zero Key)
# ---------------------------------------------------------------------------

CLICKBAIT_PATTERNS = re.compile(
    r"(?i)("
    r"^\d+\s+(stocks|reasons|ai stocks|things|ways|dividend stocks|growth stocks)"
    r"|why\s+.+\s+stock\s+is\s+(up|down|moving|rising|falling|sinking|surging)\s+today"
    r"|if\s+you\s+invested\s+\$"
    r"|should\s+you\s+buy"
    r"|is\s+.+\s+stock\s+a\s+buy"
    r"|better\s+buy:"
    r"|wall\s+street\s+analysts\s+think"
    r"|stock\s+market\s+today:"
    r"|here'?s\s+why\s+.+\s+(rose|fell|dropped|jumped|moved)"
    r"|prediction:\s+"
    r"|where\s+will\s+.+\s+be\s+in\s+\d+\s+years"
    r"|millionaire[- ]maker"
    r")"
)

TIER1_SOURCES = ("sec", "reuters", "associated press", "pr newswire", "business wire", "globenewswire", "federal reserve")
TIER2_SOURCES = ("bloomberg", "wall street journal", "wsj", "financial times", "cnbc", "barron", "dow jones")
TIER4_LOW_SIGNAL = ("motley fool", "investorplace", "zacks", "simply wall st", "24/7 wall st", "insider monkey", "tipranks")


def get_source_authority(source_name: str) -> float:
    s = (source_name or "").lower()
    if any(k in s for k in TIER1_SOURCES):
        return 1.00
    if any(k in s for k in TIER2_SOURCES):
        return 0.80
    if any(k in s for k in TIER4_LOW_SIGNAL):
        return 0.20
    return 0.55


def _tokenize_title(text: str) -> set:
    cleaned = re.sub(r"[^a-z0-9\s]", " ", text.lower())
    stopwords = {"the", "a", "an", "to", "of", "in", "on", "for", "and", "or", "is", "are", "with", "as", "at", "by", "from", "stock", "shares", "inc", "corp"}
    return {t for t in cleaned.split() if len(t) > 2 and t not in stopwords}


def _jaccard(a: set, b: set) -> float:
    if not a or not b:
        return 0.0
    inter = len(a & b)
    union = len(a | b)
    return inter / union if union else 0.0


def fetch_google_news_rss(ticker: str, company_name: str = "", limit: int = 6) -> List[Dict[str, Any]]:
    """Fetches recent leadership/earnings/policy news via Google News RSS (zero key)."""
    query_term = f'"{company_name}" OR {ticker}' if company_name else ticker
    q = quote_plus(f"({query_term}) (CEO OR earnings OR guidance OR SEC OR acquisition OR lawsuit OR contract) when:7d")
    url = f"https://news.google.com/rss/search?q={q}&hl=en-US&gl=US&ceid=US:en"
    items: List[Dict[str, Any]] = []
    try:
        resp = safe_http_get(url, timeout=8.0)
        root = safe_parse_xml(resp.text)
        for node in root.findall(".//item")[:limit]:
            raw_title = (node.findtext("title") or "").strip()
            pub_date = (node.findtext("pubDate") or "").strip()
            source_el = node.find("source")
            source_name = (source_el.text or "").strip() if source_el is not None else "Google News"
            # Strip trailing " - Source Name" from Google News titles
            if " - " in raw_title and source_name:
                headline = raw_title.rsplit(" - ", 1)[0].strip()
            else:
                headline = raw_title
            if headline:
                items.append({
                    "headline": headline,
                    "source": source_name,
                    "published_at": pub_date or datetime.now(timezone.utc).isoformat(),
                    "summary": "",
                })
    except Exception as exc:
        logger.debug("Google News RSS fetch skipped for %s: %s", ticker, exc)
    return items


def filter_and_deduplicate_news(
    raw_items: List[Dict[str, Any]],
    ticker: str,
    company_name: str = "",
) -> List[Dict[str, Any]]:
    """
    Stages 1-3 of the Noise-Filtering Funnel:
    1. Drop clickbait/listicles & low-authority noise blogs.
    2. Cluster syndicated reprints via token Jaccard similarity >= 0.60, keeping highest-authority source.
    3. Compute cluster_id + authority_weight + mention_count.
    """
    clusters: List[Dict[str, Any]] = []
    ticker_l = ticker.lower()
    short_co = (company_name or "").split()[0].lower() if company_name else ""

    for item in raw_items:
        headline = (item.get("headline") or "").strip()
        if len(headline) < 15:
            continue

        # Stage 1: Deterministic clickbait / SEO spam filter
        if CLICKBAIT_PATTERNS.search(headline):
            continue

        source = (item.get("source") or "Yahoo Finance").strip()
        authority = get_source_authority(source)
        # Drop pure retail opinion blogs unless headline has explicit leadership/earnings keywords
        if authority <= 0.20 and not re.search(r"(?i)(ceo|cfo|earnings|guidance|sec|doj|fda|merger|acquisition|recall)", headline):
            continue

        # Relevance check: ticker or company first word should appear if we know company name
        hl_lower = headline.lower()
        if short_co and len(short_co) >= 4 and (ticker_l not in hl_lower and short_co not in hl_lower):
            # Allow SEC filings which always belong to the ticker
            if not source.upper().startswith("SEC"):
                continue

        tokens = _tokenize_title(headline)
        merged = False
        for c in clusters:
            if _jaccard(tokens, c["_tokens"]) >= 0.60:
                c["mention_count"] += 1
                if authority > c["authority_weight"]:
                    c["authority_weight"] = authority
                    c["source"] = source
                    c["headline"] = headline
                merged = True
                break

        if not merged:
            cluster_hash = hashlib.sha256(f"{ticker}:{headline.lower()[:80]}".encode("utf-8")).hexdigest()[:20]
            clusters.append({
                "cluster_id": cluster_hash,
                "ticker": ticker,
                "headline": headline,
                "summary": (item.get("summary") or "")[:300],
                "source": source,
                "authority_weight": authority,
                "mention_count": 1,
                "published_at": item.get("published_at") or datetime.now(timezone.utc).isoformat(),
                "_tokens": tokens,
            })

    # Strip internal token sets and sort by authority * log(mentions)
    for c in clusters:
        c.pop("_tokens", None)
    clusters.sort(key=lambda x: (x["authority_weight"], x["mention_count"]), reverse=True)
    return clusters[:8]


# ---------------------------------------------------------------------------
# Pillar 4: Sector Relative Strength, RVOL & Real Options Chain Selector
# ---------------------------------------------------------------------------


def get_sector_etf_returns(sector: str) -> Dict[str, float]:
    """Computes 5d and 20d returns for the sector's SPDR ETF (cached 15 min in RAM)."""
    global _sector_cache_ts
    etf = SECTOR_ETF_MAP.get(sector, "SPY")
    now = time.time()
    with _sector_cache_lock:
        if (now - _sector_cache_ts) < 900 and etf in _sector_returns_cache:
            return _sector_returns_cache[etf]

    try:
        hist = yf.Ticker(etf).history(period="2mo")
        if len(hist) >= 21:
            c = hist["Close"]
            ret_5d = (float(c.iloc[-1]) / float(c.iloc[-6]) - 1.0) * 100.0
            ret_20d = (float(c.iloc[-1]) / float(c.iloc[-21]) - 1.0) * 100.0
            res = {"etf": etf, "ret_5d": round(ret_5d, 2), "ret_20d": round(ret_20d, 2)}
            with _sector_cache_lock:
                _sector_returns_cache[etf] = res
                _sector_cache_ts = now
            return res
    except Exception:
        pass
    return {"etf": etf, "ret_5d": 0.0, "ret_20d": 0.0}


def compute_volume_and_sector_metrics(
    hist: pd.DataFrame,
    sector: str,
    info: Dict[str, Any],
) -> Dict[str, Any]:
    """Computes RVOL (relative volume), ATR%, 5d/20d abnormal return vs sector ETF, and short interest."""
    metrics: Dict[str, Any] = {
        "rvol_20d": None,
        "atr_14_pct": None,
        "hv_20": None,
        "ret_5d_pct": None,
        "ret_20d_pct": None,
        "sector_etf": SECTOR_ETF_MAP.get(sector, "SPY"),
        "abnormal_ret_5d_pct": None,
        "abnormal_ret_20d_pct": None,
        "short_pct_of_float": None,
        "short_ratio_dtc": None,
    }
    if hist is None or hist.empty or len(hist) < 22:
        return metrics

    closes = hist["Close"]
    vols = hist["Volume"]
    spot = float(closes.iloc[-1])

    # Relative Volume (today vs 20-day avg excluding today)
    avg_vol_20 = float(vols.iloc[-21:-1].mean())
    if avg_vol_20 > 0:
        metrics["rvol_20d"] = round(float(vols.iloc[-1]) / avg_vol_20, 2)

    # 14-day ATR %
    try:
        high_low = hist["High"] - hist["Low"]
        high_prev = (hist["High"] - closes.shift(1)).abs()
        low_prev = (hist["Low"] - closes.shift(1)).abs()
        tr = pd.concat([high_low, high_prev, low_prev], axis=1).max(axis=1)
        atr_14 = float(tr.tail(14).mean())
        if spot > 0:
            metrics["atr_14_pct"] = round((atr_14 / spot) * 100.0, 2)
    except Exception:
        pass

    # 20-day Annualized Historical Volatility (HV20 %)
    try:
        log_rets = np.log(closes / closes.shift(1)).dropna().tail(20)
        if len(log_rets) >= 15:
            metrics["hv_20"] = round(float(log_rets.std() * math.sqrt(252.0) * 100.0), 2)
    except Exception:
        pass

    # Idiosyncratic (Abnormal) Return vs Sector ETF
    ret_5d = (spot / float(closes.iloc[-6]) - 1.0) * 100.0
    ret_20d = (spot / float(closes.iloc[-21]) - 1.0) * 100.0
    metrics["ret_5d_pct"] = round(ret_5d, 2)
    metrics["ret_20d_pct"] = round(ret_20d, 2)

    sec = get_sector_etf_returns(sector)
    metrics["sector_etf"] = sec["etf"]
    metrics["abnormal_ret_5d_pct"] = round(ret_5d - sec["ret_5d"], 2)
    metrics["abnormal_ret_20d_pct"] = round(ret_20d - sec["ret_20d"], 2)

    # Short interest
    spf = _safe_float(info.get("shortPercentOfFloat"))
    if spf is not None:
        metrics["short_pct_of_float"] = round(spf * 100.0 if spf <= 1.5 else spf, 2)
    sr = _safe_float(info.get("shortRatio"))
    if sr is not None:
        metrics["short_ratio_dtc"] = round(sr, 2)

    # Algorithmic Chart Structure: Support Floor, Resistance Ceiling, HH/HL Uptrend & 1.5x Volume Breakout
    sr_info = compute_chart_structure_and_sr(hist, rvol_20d=metrics.get("rvol_20d"), atr_14_pct=metrics.get("atr_14_pct"))
    metrics.update(sr_info)

    return metrics


def compute_chart_structure_and_sr(
    hist: pd.DataFrame,
    rvol_20d: Optional[float] = None,
    atr_14_pct: Optional[float] = None,
) -> Dict[str, Any]:
    """
    Detects key pivot Support Floor & Resistance Ceiling, Higher-Highs/Higher-Lows trend
    structure, confirmed 1.5x-volume breakouts, support breakdowns, and real chart stop-loss.
    """
    out: Dict[str, Any] = {
        "support_level": None,
        "resistance_level": None,
        "dist_to_support_pct": None,
        "dist_to_resistance_pct": None,
        "near_support": False,
        "under_resistance": False,
        "breakout_confirmed": False,
        "false_breakout_warning": False,
        "support_breakdown": False,
        "hh_hl_uptrend": False,
        "suggested_stop_loss": None,
        "stop_distance_pct": None,
    }
    if hist is None or hist.empty or len(hist) < 40:
        return out

    recent = hist.tail(126).copy()  # ~6 months of daily candles
    closes = recent["Close"].astype(float)
    highs = recent["High"].astype(float)
    lows = recent["Low"].astype(float)
    spot = float(closes.iloc[-1])

    # Identify local swing highs & lows (5-bar pivot window) excluding the most recent 2 bars
    pivot_highs: List[float] = []
    pivot_lows: List[float] = []
    n = len(recent)
    for i in range(2, n - 3):
        h_val = float(highs.iloc[i])
        l_val = float(lows.iloc[i])
        if h_val >= float(highs.iloc[i - 2 : i + 3].max()):
            pivot_highs.append(h_val)
        if l_val <= float(lows.iloc[i - 2 : i + 3].min()):
            pivot_lows.append(l_val)

    # Support = highest pivot low <= spot * 1.005 (fallback to 20-day low)
    below_supports = [p for p in pivot_lows if p <= spot * 1.005]
    support = max(below_supports) if below_supports else float(lows.iloc[-21:-1].min())

    # Resistance = lowest pivot high >= spot * 0.995 (fallback to prior 20-day high excluding today)
    above_res = [p for p in pivot_highs if p >= spot * 0.995]
    prior_20d_high = float(highs.iloc[-21:-1].max())
    resistance = min(above_res) if above_res else prior_20d_high

    out["support_level"] = round(support, 2)
    out["resistance_level"] = round(resistance, 2)

    if spot > 0:
        dist_sup = ((spot - support) / spot) * 100.0
        dist_res = ((resistance - spot) / spot) * 100.0
        out["dist_to_support_pct"] = round(dist_sup, 2)
        out["dist_to_resistance_pct"] = round(dist_res, 2)
        out["near_support"] = 0.0 <= dist_sup <= 3.5
        out["under_resistance"] = 0.2 <= dist_res <= 2.5

        # Breakout check against prior 20d/60d ceiling
        breakout_level = min(resistance, prior_20d_high)
        if spot >= breakout_level * 0.998 and float(closes.iloc[-2]) < breakout_level:
            if rvol_20d is not None and rvol_20d >= 1.5:
                out["breakout_confirmed"] = True
            else:
                out["false_breakout_warning"] = True

        # Support breakdown check (Sell trigger)
        if spot < support * 0.99:
            out["support_breakdown"] = True

        # Higher Highs & Higher Lows check (recent 30 trading days vs prior 30 trading days)
        if len(recent) >= 60:
            prev_30_h = float(highs.iloc[-60:-30].max())
            curr_30_h = float(highs.iloc[-30:].max())
            prev_30_l = float(lows.iloc[-60:-30].min())
            curr_30_l = float(lows.iloc[-30:].min())
            out["hh_hl_uptrend"] = (curr_30_h > prev_30_h) and (curr_30_l > prev_30_l)

        # Chart-derived Stop-Loss (just below support floor, bounded by 1.5x ATR / 2%–8%)
        atr_stop = spot * (1.0 - max(0.02, min(0.08, ((atr_14_pct or 2.5) * 1.5) / 100.0)))
        support_stop = support * 0.985
        stop_loss = max(spot * 0.91, min(spot * 0.98, min(support_stop, atr_stop) if support_stop < spot else atr_stop))
        out["suggested_stop_loss"] = round(stop_loss, 2)
        out["stop_distance_pct"] = round(((spot - stop_loss) / spot) * 100.0, 2)

    return out


# ---------------------------------------------------------------------------
# Pure-Python Black-Scholes Greeks (Zero Extra Dependencies)
# ---------------------------------------------------------------------------


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _norm_pdf(x: float) -> float:
    return math.exp(-0.5 * x * x) / math.sqrt(2.0 * math.pi)


def compute_bs_greeks(
    spot: float,
    strike: float,
    dte: int,
    iv_decimal: float,
    opt_type: str,
    risk_free_rate: float = 0.042,
) -> Dict[str, Optional[float]]:
    """Computes Black-Scholes Delta and daily Theta ($/share/day) in pure Python."""
    if spot <= 0 or strike <= 0 or dte <= 0 or not iv_decimal or iv_decimal <= 0.01:
        return {"delta": None, "theta_daily": None}
    t = dte / 365.0
    sqrt_t = math.sqrt(t)
    try:
        d1 = (math.log(spot / strike) + (risk_free_rate + 0.5 * iv_decimal * iv_decimal) * t) / (iv_decimal * sqrt_t)
        d2 = d1 - iv_decimal * sqrt_t
        if opt_type.lower() == "call":
            delta = _norm_cdf(d1)
            theta_annual = (
                -(spot * _norm_pdf(d1) * iv_decimal) / (2.0 * sqrt_t)
                - risk_free_rate * strike * math.exp(-risk_free_rate * t) * _norm_cdf(d2)
            )
        else:
            delta = _norm_cdf(d1) - 1.0
            theta_annual = (
                -(spot * _norm_pdf(d1) * iv_decimal) / (2.0 * sqrt_t)
                + risk_free_rate * strike * math.exp(-risk_free_rate * t) * _norm_cdf(-d2)
            )
        return {
            "delta": round(delta, 3),
            "theta_daily": round(theta_annual / 365.0, 4),
        }
    except Exception:
        return {"delta": None, "theta_daily": None}


def analyze_real_option_chain(
    ticker_obj: yf.Ticker,
    ticker: str,
    spot_price: float,
    hv_20: Optional[float],
    iv_rank_history: Optional[Tuple[float, float]],
    st_signal: str,
    days_to_earnings: Optional[int],
    macro_regime: str,
    risk_free_rate: float = 0.042,
) -> Dict[str, Any]:
    """
    Institutional-Grade Zero-Key Option Strategy Engine:
    1. HARD EARNINGS IV-CRUSH BLOCK: Blocks buying options within 7 days of earnings.
    2. 45–90+ DTE TARGETING: Selects expiration near 60 DTE (45–110 DTE) to minimize Theta decay.
    3. STRICT LIQUIDITY GATE: Requires Open Interest >= 500 and tight bid-ask spread
       ($0.01–$0.05 on contracts <$2, or <=$0.15 / <=4% on higher-priced contracts).
    4. REAL BLACK-SCHOLES GREEKS: Selects 0.40–0.70 Delta (target ~0.55) for long options
       and ~0.30 / ~0.15 Delta for credit spreads.
    5. TRUE IV RANK ROUTING:
       - IV Rank < 30%  -> BUY Long Call / Long Put (cheap IV)
       - 30%–50%        -> BUY Defined-Risk Debit Vertical Spread
       - IV Rank > 50%  -> SELL Premium via Credit Vertical Spread (Bull Put / Bear Call Spread)
    """
    base_na = {
        "type": "N/A",
        "strike": 0.0,
        "expiration": "N/A",
        "dte": 0,
        "premium": 0.0,
        "amount": 0.0,
        "strategy_name": "N/A",
        "action_side": "NONE",
        "delta": None,
        "theta_daily": None,
        "iv_30": None,
        "hv_20": hv_20,
        "iv_rank": None,
        "put_call_vol_ratio": None,
        "uoa_flag": False,
        "expected_move_pct": None,
        "max_profit_per_contract": None,
        "max_risk_per_contract": None,
        "pop_est_pct": None,
        "liquidity_passed": False,
        "legs": [],
        "reason": "Options not available for this asset.",
    }
    if not ticker or "-" in ticker or "^" in ticker or spot_price <= 0:
        return base_na

    try:
        expirations = ticker_obj.options
        if not expirations:
            return base_na
    except Exception:
        return base_na

    today = datetime.now(timezone.utc).date()
    exp_candidates: List[Tuple[int, str]] = []
    for exp_str in expirations:
        try:
            d = datetime.strptime(exp_str, "%Y-%m-%d").date()
            dte = (d - today).days
            if dte >= 21:
                exp_candidates.append((dte, exp_str))
        except ValueError:
            continue

    if not exp_candidates:
        return base_na

    # Prefer 45-110 DTE (closest to 60 DTE) to avoid steep <30-day Theta decay
    preferred = [c for c in exp_candidates if 45 <= c[0] <= 110]
    pool = preferred if preferred else exp_candidates
    pool.sort(key=lambda x: abs(x[0] - 60))
    target_dte, target_exp = pool[0]

    try:
        chain = ticker_obj.option_chain(target_exp)
        calls = chain.calls
        puts = chain.puts
    except Exception:
        return base_na

    if calls is None or calls.empty or puts is None or puts.empty:
        return base_na

    calls = calls.copy()
    puts = puts.copy()
    calls["dist"] = (calls["strike"] - spot_price).abs()
    puts["dist"] = (puts["strike"] - spot_price).abs()
    atm_call = calls.sort_values("dist").iloc[0]
    atm_put = puts.sort_values("dist").iloc[0]

    c_iv = _safe_float(atm_call.get("impliedVolatility"))
    p_iv = _safe_float(atm_put.get("impliedVolatility"))
    ivs = [x * 100.0 for x in (c_iv, p_iv) if x is not None and 0.01 < x < 5.0]
    iv_30 = round(float(np.mean(ivs)), 2) if ivs else None

    def _mid_price(row: pd.Series) -> float:
        bid = _safe_float(row.get("bid")) or 0.0
        ask = _safe_float(row.get("ask")) or 0.0
        last = _safe_float(row.get("lastPrice")) or 0.0
        return (bid + ask) / 2.0 if (bid > 0 and ask > 0) else last

    straddle_mid = _mid_price(atm_call) + _mid_price(atm_put)
    expected_move_pct = round((straddle_mid / spot_price) * 100.0, 2) if straddle_mid > 0 else None

    call_vol = float(calls["volume"].fillna(0).sum())
    put_vol = float(puts["volume"].fillna(0).sum())
    pc_vol_ratio = round(put_vol / call_vol, 2) if call_vol > 0 else None

    uoa_flag = False
    for df_side in (calls, puts):
        if "volume" in df_side.columns and "openInterest" in df_side.columns:
            uoa_rows = df_side[
                (df_side["volume"].fillna(0) >= 500)
                & (df_side["openInterest"].fillna(0) > 0)
                & (df_side["volume"].fillna(0) > 2.0 * df_side["openInterest"].fillna(0))
            ]
            if not uoa_rows.empty:
                uoa_flag = True
                break

    # IV Rank from rolling SQLite iv_history (or IV/HV ratio proxy while history builds)
    iv_rank = None
    if iv_30 is not None and iv_rank_history is not None:
        iv_low, iv_high = iv_rank_history
        if iv_high > iv_low + 1.0:
            iv_rank = round(max(0.0, min(100.0, ((iv_30 - iv_low) / (iv_high - iv_low)) * 100.0)), 1)
    if iv_rank is None and iv_30 is not None and hv_20 and hv_20 > 0:
        iv_rank = round(max(5.0, min(95.0, ((iv_30 / hv_20) - 0.65) * 100.0)), 1)

    common_vol = {
        "dte": target_dte,
        "iv_30": iv_30,
        "hv_20": hv_20,
        "iv_rank": iv_rank,
        "put_call_vol_ratio": pc_vol_ratio,
        "uoa_flag": uoa_flag,
        "expected_move_pct": expected_move_pct,
    }

    # Rule 1: HARD EARNINGS IV-CRUSH BLOCK (within 7 days of earnings)
    if days_to_earnings is not None and 0 <= days_to_earnings <= 7:
        return {
            **base_na,
            **common_vol,
            "type": "Hold",
            "strategy_name": f"Avoid Options (Earnings in {days_to_earnings}d — IV Crush)",
            "reason": f"Hard guardrail: Earnings report in {days_to_earnings} day(s). Wait until post-earnings IV crush clears before entering options.",
        }

    is_bull = st_signal in ("Strong Buy", "Buy")
    is_bear = st_signal in ("Strong Sell", "Sell")
    if not is_bull and not is_bear:
        return {
            **base_na,
            **common_vol,
            "type": "Hold",
            "strategy_name": "Hold / No Option Edge",
            "reason": "Short-term catalysts, breakout structure, and momentum are neutral; preserve capital.",
        }

    # Helper to enrich a chain side with strict liquidity (OI >= 500 + tight spread) & Black-Scholes Greeks
    def _prepare_liquid_side(df_raw: pd.DataFrame, side_name: str) -> pd.DataFrame:
        df = df_raw.copy()
        df["oi_clean"] = df["openInterest"].fillna(0).astype(float)
        df["bid_c"] = df["bid"].fillna(0).astype(float)
        df["ask_c"] = df["ask"].fillna(0).astype(float)
        df["mid"] = df.apply(_mid_price, axis=1)
        df["spread_usd"] = (df["ask_c"] - df["bid_c"]).clip(lower=0.0)
        df["spread_pct"] = df.apply(
            lambda r: (r["spread_usd"] / r["mid"] * 100.0) if (r["mid"] > 0 and r["bid_c"] > 0 and r["ask_c"] > 0) else 99.0,
            axis=1,
        )
        # Strict institutional liquidity filter: OI >= 500 AND tight spread ($0.05 for <$2 options, else <=$0.15 or <=4%)
        tight_mask = (df["oi_clean"] >= 500) & (df["mid"] > 0.10) & (
            ((df["mid"] < 2.0) & (df["spread_usd"] <= 0.05))
            | ((df["mid"] >= 2.0) & ((df["spread_usd"] <= 0.15) | (df["spread_pct"] <= 4.0)))
        )
        liq = df[tight_mask].copy()
        if liq.empty:
            return liq

        # Compute Black-Scholes Delta & Theta for liquid candidates
        deltas = []
        thetas = []
        fallback_iv = (iv_30 / 100.0) if iv_30 else 0.35
        for _, row in liq.iterrows():
            row_iv = _safe_float(row.get("impliedVolatility"))
            eff_iv = row_iv if (row_iv and 0.05 <= row_iv <= 4.0) else fallback_iv
            g = compute_bs_greeks(spot_price, float(row["strike"]), target_dte, eff_iv, side_name, risk_free_rate)
            deltas.append(g["delta"])
            thetas.append(g["theta_daily"])
        liq["delta"] = deltas
        liq["abs_delta"] = liq["delta"].apply(lambda x: abs(x) if x is not None else None)
        liq["theta_daily"] = thetas
        return liq.dropna(subset=["abs_delta"])

    # Determine IV Rank Regime:
    # < 30% -> BUY Long Option (0.40-0.70 Delta)
    # 30%-50% -> BUY Debit Spread
    # > 50% OR Panic VIX -> SELL Credit Spread (Bull Put if bullish, Bear Call if bearish)
    sell_premium_mode = (iv_rank is not None and iv_rank > 50.0) or macro_regime == "Panic & Capitulation"
    debit_spread_mode = (not sell_premium_mode) and (
        (iv_rank is not None and iv_rank >= 30.0)
        or (days_to_earnings is not None and 0 <= days_to_earnings <= target_dte)
    )

    if sell_premium_mode:
        # Sell Credit Spread on opposite option type: Bullish -> Bull Put Credit Spread; Bearish -> Bear Call Credit Spread
        credit_side = "put" if is_bull else "call"
        credit_df = _prepare_liquid_side(puts if is_bull else calls, credit_side)
        if credit_df.empty:
            return {
                **base_na,
                **common_vol,
                "type": "Hold",
                "strategy_name": "Equity Only (Failed 500+ OI / Tight Spread Gate)",
                "reason": f"High IV Rank ({iv_rank}%), but {target_exp} chain failed strict 500+ OI & tight spread liquidity rules.",
            }

        # Short leg ~0.30 Delta (range 0.20-0.40), protective wing ~0.15 Delta further OTM
        short_cands = credit_df[(credit_df["abs_delta"] >= 0.20) & (credit_df["abs_delta"] <= 0.42)]
        if short_cands.empty:
            short_cands = credit_df
        short_cands = short_cands.copy()
        short_cands["d_err"] = (short_cands["abs_delta"] - 0.30).abs()
        short_leg = short_cands.sort_values("d_err").iloc[0]

        if is_bull:
            wing_df = credit_df[credit_df["strike"] < float(short_leg["strike"])]
        else:
            wing_df = credit_df[credit_df["strike"] > float(short_leg["strike"])]

        if not wing_df.empty:
            wing_df = wing_df.copy()
            wing_df["w_err"] = (wing_df["abs_delta"] - 0.15).abs()
            long_wing = wing_df.sort_values("w_err").iloc[0]
            net_credit = max(0.05, float(short_leg["mid"]) - float(long_wing["mid"]))
            width = abs(float(short_leg["strike"]) - float(long_wing["strike"]))
            max_risk = max(0.05, width - net_credit)
            pop_est = round((1.0 - float(short_leg["abs_delta"])) * 100.0, 1)
            strat_name = "Bull Put Credit Spread (Sell High IV)" if is_bull else "Bear Call Credit Spread (Sell High IV)"
            legs = [
                {
                    "action": "SELL", "type": credit_side.upper(), "strike": round(float(short_leg["strike"]), 2),
                    "delta": round(float(short_leg["delta"]), 3), "theta_daily": round(float(short_leg["theta_daily"] or 0.0), 4),
                    "mid": round(float(short_leg["mid"]), 2), "open_interest": int(short_leg["oi_clean"]),
                    "bid_ask_spread_usd": round(float(short_leg["spread_usd"]), 2),
                },
                {
                    "action": "BUY", "type": credit_side.upper(), "strike": round(float(long_wing["strike"]), 2),
                    "delta": round(float(long_wing["delta"]), 3), "theta_daily": round(float(long_wing["theta_daily"] or 0.0), 4),
                    "mid": round(float(long_wing["mid"]), 2), "open_interest": int(long_wing["oi_clean"]),
                    "bid_ask_spread_usd": round(float(long_wing["spread_usd"]), 2),
                },
            ]
            return {
                **base_na,
                **common_vol,
                "type": "Put" if is_bull else "Call",
                "strike": round(float(short_leg["strike"]), 2),
                "expiration": f"{target_exp} 16:00",
                "premium": round(net_credit, 2),
                "amount": round(net_credit * 100.0, 2),
                "strategy_name": strat_name,
                "action_side": "SELL_CREDIT",
                "delta": round(float(short_leg["delta"]) - float(long_wing["delta"]), 3),
                "theta_daily": round(-(float(short_leg["theta_daily"] or 0) - float(long_wing["theta_daily"] or 0)), 4),
                "max_profit_per_contract": round(net_credit * 100.0, 2),
                "max_risk_per_contract": round(max_risk * 100.0, 2),
                "pop_est_pct": pop_est,
                "liquidity_passed": True,
                "legs": legs,
                "reason": (
                    f"IV Rank > 50% ({iv_rank}%): Sell expensive premium via {target_dte}-DTE {strat_name}. "
                    f"Est. PoP ~{pop_est}%, OI {int(short_leg['oi_clean'])}, spread ${float(short_leg['spread_usd']):.2f}."
                ),
            }

    # Buy Mode (IV Rank < 30% Long Option, or 30%-50% Debit Vertical Spread)
    opt_type = "Call" if is_bull else "Put"
    liq_df = _prepare_liquid_side(calls if is_bull else puts, opt_type.lower())
    if liq_df.empty:
        return {
            **base_na,
            **common_vol,
            "type": "Hold",
            "strategy_name": "Equity Only (Failed 500+ OI / Tight Spread Gate)",
            "reason": f"No {target_exp} ({target_dte} DTE) contracts met strict 500+ Open Interest & tight bid-ask spread rules. Trade shares instead.",
        }

    # Select long leg strictly inside 0.40 - 0.70 Delta (target 0.55 Delta)
    delta_band = liq_df[(liq_df["abs_delta"] >= 0.40) & (liq_df["abs_delta"] <= 0.70)]
    if delta_band.empty:
        return {
            **base_na,
            **common_vol,
            "type": "Hold",
            "strategy_name": "Equity Only (No Liquid 0.40–0.70 Delta Contract)",
            "reason": f"No liquid contracts in the 0.40–0.70 Delta band for {target_exp}. Avoid thin/far-OTM lottery contracts.",
        }

    delta_band = delta_band.copy()
    delta_band["d_err"] = (delta_band["abs_delta"] - 0.55).abs()
    long_leg = delta_band.sort_values("d_err").iloc[0]

    legs = [
        {
            "action": "BUY", "type": opt_type.upper(), "strike": round(float(long_leg["strike"]), 2),
            "delta": round(float(long_leg["delta"]), 3), "theta_daily": round(float(long_leg["theta_daily"] or 0.0), 4),
            "mid": round(float(long_leg["mid"]), 2), "open_interest": int(long_leg["oi_clean"]),
            "bid_ask_spread_usd": round(float(long_leg["spread_usd"]), 2),
        }
    ]

    net_debit = float(long_leg["mid"])
    strategy_name = f"Long {opt_type} (Buy Low IV)"
    max_profit = None
    reason_parts = [
        f"{target_dte} DTE (45–90d low-theta zone)",
        f"Delta {float(long_leg['delta']):+.2f} (0.40–0.70 target)",
        f"OI {int(long_leg['oi_clean'])} / Spread ${float(long_leg['spread_usd']):.2f}",
    ]

    if debit_spread_mode:
        if is_bull:
            wing_df = liq_df[liq_df["strike"] > float(long_leg["strike"])]
        else:
            wing_df = liq_df[liq_df["strike"] < float(long_leg["strike"])]
        if not wing_df.empty:
            wing_df = wing_df.copy()
            wing_df["w_err"] = (wing_df["abs_delta"] - 0.30).abs()
            short_leg = wing_df.sort_values("w_err").iloc[0]
            net_debit = max(0.05, float(long_leg["mid"]) - float(short_leg["mid"]))
            width = abs(float(short_leg["strike"]) - float(long_leg["strike"]))
            max_profit = round(max(0.0, (width - net_debit) * 100.0), 2)
            legs.append({
                "action": "SELL", "type": opt_type.upper(), "strike": round(float(short_leg["strike"]), 2),
                "delta": round(float(short_leg["delta"]), 3), "theta_daily": round(float(short_leg["theta_daily"] or 0.0), 4),
                "mid": round(float(short_leg["mid"]), 2), "open_interest": int(short_leg["oi_clean"]),
                "bid_ask_spread_usd": round(float(short_leg["spread_usd"]), 2),
            })
            strategy_name = "Bull Call Debit Spread" if is_bull else "Bear Put Debit Spread"
            if days_to_earnings is not None and 0 <= days_to_earnings <= target_dte:
                reason_parts.append(f"Earnings in {days_to_earnings}d falls inside {target_dte} DTE — debit spread hedges IV crush")
            else:
                reason_parts.append(f"IV Rank {iv_rank}% (30–50% mid band) — debit spread reduces vega & theta cost")
    else:
        reason_parts.append(f"Cheap IV Rank ({iv_rank}% < 30%) favors outright long {opt_type.lower()}")

    return {
        **base_na,
        **common_vol,
        "type": opt_type,
        "strike": round(float(long_leg["strike"]), 2),
        "expiration": f"{target_exp} 16:00",
        "premium": round(net_debit, 2),
        "amount": round(net_debit * 100.0, 2),
        "strategy_name": strategy_name,
        "action_side": "BUY_DEBIT",
        "delta": round(float(long_leg["delta"]), 3),
        "theta_daily": round(float(long_leg["theta_daily"] or 0.0), 4),
        "max_profit_per_contract": max_profit,
        "max_risk_per_contract": round(net_debit * 100.0, 2),
        "pop_est_pct": round(float(long_leg["abs_delta"]) * 100.0, 1),
        "liquidity_passed": True,
        "legs": legs,
        "reason": "; ".join(reason_parts) + ".",
    }
