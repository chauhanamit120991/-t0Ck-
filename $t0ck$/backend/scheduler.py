import hashlib
import logging
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import pandas as pd
import yfinance as yf

from database import (
    compute_decayed_catalyst_scores,
    compute_dual_horizon_intelligence,
    get_active_politician_tickers,
    get_db_connection,
    get_iv_52w_bounds,
    get_macro_state,
    get_sector_for_ticker,
    maintenance_cleanup,
    save_catalyst_event,
    save_iv_snapshot,
    save_macro_state,
    save_politician_trade,
    save_signal,
    save_stock_analysis,
)
from gemini_client import extract_catalysts_batch
from market_intel import (
    analyze_real_option_chain,
    compute_earnings_intelligence,
    compute_insider_activity,
    compute_volume_and_sector_metrics,
    fetch_google_news_rss,
    fetch_macro_regime_snapshot,
    fetch_sec_8k_and_insiders,
    filter_and_deduplicate_news,
    safe_http_get,
    validate_ticker,
)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Core watchlist tracked across AI, Semis, Energy/Power, Finance, Healthcare & Industrials
DEFAULT_TICKERS = [
    "AAPL", "TSLA", "MSFT", "NVDA", "GOOGL", "META", "AMZN",
    "AVGO", "SMCI", "ANET", "VRT",
    "SMR", "OKLO", "CEG", "VST",
    "MSTR", "COIN", "JPM", "GS", "BAC", "BTC-USD", "ETH-USD",
    "LLY", "UNH",
    "XOM", "CVX", "WMT", "CAT",
]


def get_tracked_tickers() -> List[str]:
    """Combines default watchlist with the most actively bought Congressional tickers."""
    try:
        active = get_active_politician_tickers(limit=8)
        tickers = list(DEFAULT_TICKERS)
        for t in active:
            if t not in tickers:
                tickers.append(t)
        return tickers
    except Exception as exc:
        logger.error("Error fetching active politician tickers: %s", exc)
        return DEFAULT_TICKERS


def sync_macro_regime(force: bool = False) -> Dict[str, Any]:
    """
    Syncs the zero-key Macroeconomic & Policy Regime snapshot (FRED CSV + Fed RSS +
    Federal Register + VIX/VIX3M/Treasury yields). Cached for 60 minutes unless forced.
    """
    cached = get_macro_state()
    if cached and not force:
        try:
            updated = datetime.fromisoformat(str(cached.get("updated_at", "")).replace("Z", "+00:00"))
            if updated.tzinfo is None:
                updated = updated.replace(tzinfo=timezone.utc)
            if (datetime.now(timezone.utc) - updated) < timedelta(minutes=60):
                return cached
        except Exception:
            pass

    logger.info("Syncing zero-key Macroeconomic & Policy Regime...")
    snapshot = fetch_macro_regime_snapshot()
    save_macro_state(snapshot)
    return snapshot


def calculate_rsi(prices_series: pd.Series, period: int = 14) -> Optional[float]:
    """Calculates Wilder's smoothed 14-day RSI."""
    if len(prices_series) <= period:
        return None
    try:
        delta = prices_series.diff()
        gain = delta.clip(lower=0)
        loss = -delta.clip(upper=0)
        avg_gain = gain.ewm(com=period - 1, adjust=False).mean()
        avg_loss = loss.ewm(com=period - 1, adjust=False).mean()
        rs = avg_gain / avg_loss
        rsi = 100.0 - (100.0 / (1.0 + rs))
        val = rsi.iloc[-1]
        return round(float(val), 2) if not pd.isna(val) else None
    except Exception as exc:
        logger.error("Error calculating RSI: %s", exc)
        return None


def get_ticker_trade_and_sentiment_stats(ticker: str) -> tuple:
    """Retrieves buy_count, sell_count, and filtered catalyst sentiment for a ticker."""
    conn = get_db_connection()
    try:
        threshold_date = (datetime.now() - timedelta(days=60)).strftime("%Y-%m-%d")
        row = conn.execute(
            """
            SELECT
                SUM(CASE WHEN transaction_type = 'Purchase' THEN 1 ELSE 0 END) as buy_count,
                SUM(CASE WHEN transaction_type LIKE 'Sale%' THEN 1 ELSE 0 END) as sell_count
            FROM politician_trades
            WHERE ticker = ? AND transaction_date >= ?
            """,
            (ticker, threshold_date),
        ).fetchone()
        buy_count = int(row[0] or 0) if row else 0
        sell_count = int(row[1] or 0) if row else 0

        # Prefer filtered catalyst sentiment; fall back to legacy signals table
        cat_row = conn.execute(
            "SELECT AVG(sentiment_score) FROM catalyst_events WHERE ticker = ?",
            (ticker,),
        ).fetchone()
        avg_sentiment = float(cat_row[0]) if (cat_row and cat_row[0] is not None) else None
        if avg_sentiment is None:
            sig_row = conn.execute(
                "SELECT AVG(sentiment_score) FROM signals WHERE ticker = ?",
                (ticker,),
            ).fetchone()
            avg_sentiment = float(sig_row[0]) if (sig_row and sig_row[0] is not None) else 0.0

        return buy_count, sell_count, round(avg_sentiment, 3)
    except Exception as exc:
        logger.error("Error fetching ticker stats for %s: %s", ticker, exc)
        return 0, 0, 0.0
    finally:
        conn.close()


def _ingest_filtered_catalysts(
    ticker_obj: yf.Ticker,
    ticker_symbol: str,
    company_name: str,
    current_price: float,
    sec_intel: Dict[str, Any],
    include_google_rss: bool = True,
    is_on_demand: bool = False,
) -> int:
    """
    Collects multi-source news + SEC Form 8-K filings, runs Stages 1-4 of the noise filter,
    drops clickbait/duplicates BEFORE storing, and persists only high-materiality catalysts.
    """
    raw_items: List[Dict[str, Any]] = []

    # 1. SEC Form 8-K & Schedule 13D (Tier-1 primary source)
    for f8k in sec_intel.get("filings_8k", []):
        raw_items.append({
            "headline": f8k["headline"],
            "summary": f"SEC {f8k['form']} items: {', '.join(f8k.get('items', []))}",
            "source": f"SEC EDGAR {f8k['form']}",
            "published_at": f"{f8k['filed_date']}T16:00:00+00:00",
            "materiality": f8k.get("materiality", 0.8),
        })

    # 2. Yahoo Finance news
    try:
        yf_news = ticker_obj.news or []
        for item in yf_news[:8]:
            content = item.get("content", {}) if isinstance(item, dict) else {}
            headline = (content.get("title") or item.get("title") or "").strip()
            provider = (content.get("provider", {}) or {}).get("displayName") or "Yahoo Finance"
            summary = (content.get("summary") or "").strip()
            pub_date = content.get("pubDate") or content.get("displayTime") or datetime.now(timezone.utc).isoformat()
            if headline:
                raw_items.append({
                    "headline": headline,
                    "summary": summary,
                    "source": provider,
                    "published_at": pub_date,
                })
    except Exception as exc:
        logger.debug("Yahoo news fetch error for %s: %s", ticker_symbol, exc)

    # 3. Google News RSS (leadership, CEO quotes, guidance, lawsuits)
    if include_google_rss and "-" not in ticker_symbol:
        raw_items.extend(fetch_google_news_rss(ticker_symbol, company_name=company_name, limit=5))

    # Stages 1-3: Drop clickbait, deduplicate syndications, score source authority
    clusters = filter_and_deduplicate_news(raw_items, ticker_symbol, company_name=company_name)
    if not clusters:
        return 0

    # Skip clusters already stored in catalyst_events (zero redundant Gemini calls!)
    conn = get_db_connection()
    try:
        existing_ids = {
            row[0]
            for row in conn.execute(
                "SELECT cluster_id FROM catalyst_events WHERE ticker = ?",
                (ticker_symbol,),
            ).fetchall()
        }
    finally:
        conn.close()

    new_clusters = [c for c in clusters if c["cluster_id"] not in existing_ids]
    if not new_clusters:
        return 0

    # Stage 4: Smart, gated Gemini extraction (ONLY called for ambiguous Tier-1/2 items!)
    extracted_map = extract_catalysts_batch(new_clusters, ticker_symbol, is_on_demand=is_on_demand)

    saved_count = 0
    for c in new_clusters:
        cid = c["cluster_id"]
        ext = extracted_map.get(cid)
        if not ext:
            continue

        merged = {**c, **ext}
        if save_catalyst_event(merged):
            saved_count += 1
            # Also feed high-materiality signals into legacy `signals` table for backward compatibility
            save_signal(
                ticker=ticker_symbol,
                price=current_price,
                headline=merged["headline"],
                sentiment_score=float(merged["sentiment_score"]),
                explanation=f"[{merged.get('event_category', 'catalyst')}] {merged.get('rationale', '')}",
                timestamp=merged["published_at"],
            )

    return saved_count


def fetch_and_process_politician_trades() -> int:
    """
    Fetches latest Congressional stock disclosures over TLS-verified HTTPS.
    """
    url = "https://raw.githubusercontent.com/kadoa-org/congress-trading-monitor/main/public/data/trades.json"
    logger.info("Fetching Congressional stock disclosures...")
    try:
        resp = safe_http_get(url, timeout=15.0)
        trades = resp.json()
    except Exception as exc:
        logger.error("Failed to fetch Congressional stock trades: %s", exc)
        return 0

    new_trades_count = 0
    for trade in trades[:200]:
        ticker = trade.get("ticker")
        if not ticker or not isinstance(ticker, str) or not ticker.isalnum():
            continue
        trade["ticker"] = ticker.upper().strip()
        if save_politician_trade(trade):
            new_trades_count += 1

    logger.info("Congressional trades updated. Added %d new trades.", new_trades_count)
    return new_trades_count


def analyze_ticker_comprehensive(
    ticker_symbol: str,
    macro_state: Optional[Dict[str, Any]] = None,
    include_google_rss: bool = True,
    is_on_demand: bool = False,
) -> Optional[Dict[str, Any]]:
    """
    Full Zero-Key Dual-Horizon Analysis for a single ticker:
    - Price, Technicals (RSI, SMA50/200), RVOL, ATR%, HV20, Sector ETF Relative Strength
    - Earnings Surprises, Growth Beat Delta, Days to Earnings, 30d Analyst Revisions, PEG/FCF/Leverage
    - SEC Form 8-K & Schedule 13D + C-Suite Insider Activity
    - 5-Stage Noise-Filtered News & Leadership Catalysts
    - Real Option Chain Strategy (IV30, IV Rank, Expected Move, Liquidity Gate, Spread vs Single Leg)
    """
    ticker_symbol = validate_ticker(ticker_symbol)
    t = yf.Ticker(ticker_symbol)

    price = None
    try:
        p = t.fast_info.get("lastPrice", None)
        if p is not None:
            price = float(p)
    except Exception:
        pass

    hist = None
    try:
        hist = t.history(period="1y")
    except Exception as exc:
        logger.warning("History fetch failed for %s: %s", ticker_symbol, exc)

    if (price is None or price <= 0) and (hist is None or hist.empty):
        return None

    if price is None or price <= 0:
        price = float(hist["Close"].iloc[-1])

    info: Dict[str, Any] = {}
    try:
        info = t.info or {}
    except Exception:
        info = {}

    company_name = str(info.get("shortName") or info.get("longName") or "")
    sector = get_sector_for_ticker(ticker_symbol)

    # Technical indicators
    rsi = sma_50 = sma_200 = None
    if hist is not None and not hist.empty and len(hist) >= 50:
        closes = hist["Close"]
        rsi = calculate_rsi(closes)
        sma_50 = round(float(closes.rolling(window=50).mean().iloc[-1]), 2)
        if len(hist) >= 200:
            sma_200 = round(float(closes.rolling(window=200).mean().iloc[-1]), 2)

    # Volume, HV20, ATR% & Sector Relative Strength
    vol_sector = compute_volume_and_sector_metrics(hist, sector=sector, info=info)

    # Earnings Surprises, Growth Delta & Analyst Revisions
    earnings = compute_earnings_intelligence(t, info)

    # SEC Form 8-K / 13D + C-Suite Insider Activity
    sec_intel = fetch_sec_8k_and_insiders(ticker_symbol, days_back=35)
    insiders = compute_insider_activity(t, days_back=90)

    # Multi-source filtered catalysts (drops clickbait/duplicates before DB insert; gates Gemini calls)
    new_catalysts = _ingest_filtered_catalysts(
        ticker_obj=t,
        ticker_symbol=ticker_symbol,
        company_name=company_name,
        current_price=price,
        sec_intel=sec_intel,
        include_google_rss=include_google_rss,
        is_on_demand=is_on_demand,
    )

    catalysts_summary = compute_decayed_catalyst_scores(ticker_symbol)
    buy_count, sell_count, _ = get_ticker_trade_and_sentiment_stats(ticker_symbol)

    pe_ratio = info.get("trailingPE") or info.get("forwardPE")
    pe_ratio = round(float(pe_ratio), 2) if pe_ratio is not None else None
    peg_ratio = earnings.get("computed_peg")
    if peg_ratio is None and info.get("pegRatio") is not None:
        try:
            peg_ratio = round(float(info.get("pegRatio")), 2)
        except Exception:
            peg_ratio = None

    macro = macro_state or get_macro_state() or {"regime": "Risk-On Expansion", "st_multiplier": 1.0, "lt_contrarian_bonus": 0.0}

    # Decoupled Dual-Horizon Score & Quadrant Classification
    intel = compute_dual_horizon_intelligence(
        ticker=ticker_symbol,
        sector=sector,
        price=price,
        rsi=rsi,
        sma_50=sma_50,
        sma_200=sma_200,
        pe_ratio=pe_ratio,
        peg_ratio=peg_ratio,
        earnings=earnings,
        sec_intel=sec_intel,
        insiders=insiders,
        vol_sector=vol_sector,
        catalysts_summary=catalysts_summary,
        macro_state=macro,
        buy_count=buy_count,
        sell_count=sell_count,
    )

    # Real Option Chain Strategy (Black-Scholes Greeks, 45-90 DTE, 500+ OI, IV Rank Credit/Debit routing)
    iv_bounds = get_iv_52w_bounds(ticker_symbol)
    rf_rate = 0.042
    try:
        y10 = (macro.get("indicators") or {}).get("yield_10y")
        if y10 and 0.5 <= float(y10) <= 15.0:
            rf_rate = float(y10) / 100.0
    except Exception:
        pass

    options_plan = analyze_real_option_chain(
        ticker_obj=t,
        ticker=ticker_symbol,
        spot_price=price,
        hv_20=vol_sector.get("hv_20"),
        iv_rank_history=iv_bounds,
        st_signal=intel["short_term_signal"],
        days_to_earnings=earnings.get("days_to_earnings"),
        macro_regime=macro.get("regime", "Risk-On Expansion"),
        risk_free_rate=rf_rate,
    )
    save_iv_snapshot(ticker_symbol, iv_30=options_plan.get("iv_30"), hv_20=vol_sector.get("hv_20"))
    intel["options_plan"] = options_plan
    intel["new_catalysts_ingested"] = new_catalysts

    save_stock_analysis(
        ticker=ticker_symbol,
        price=round(price, 2),
        rsi=rsi,
        sma_50=sma_50,
        sma_200=sma_200,
        peg_ratio=peg_ratio,
        pe_ratio=pe_ratio,
        recommendation=intel["overall_signal"],
        intel_payload=intel,
    )

    logger.info(
        "Analyzed %s: Price=%.2f | ST=%.1f (%s) | LT=%.1f (%s) | Quadrant=%s | Opt=%s",
        ticker_symbol,
        price,
        intel["short_term_score"],
        intel["short_term_signal"],
        intel["long_term_score"],
        intel["long_term_signal"],
        intel["quadrant"],
        options_plan.get("strategy_name"),
    )

    conn = get_db_connection()
    try:
        row = conn.execute("SELECT * FROM stock_analysis WHERE ticker = ?", (ticker_symbol,)).fetchone()
        if row:
            return dict(row)
    finally:
        conn.close()
    return None


def analyze_ticker_on_demand(ticker_symbol: str) -> Optional[Dict[str, Any]]:
    """On-demand analysis entry point for user search queries."""
    macro = sync_macro_regime(force=False)
    return analyze_ticker_comprehensive(
        ticker_symbol, macro_state=macro, include_google_rss=True, is_on_demand=True
    )


def run_update_cycle() -> Dict[str, Any]:
    """Runs a full zero-key refresh cycle (macro + tracked universe) and compacts SQLite."""
    start_time = time.time()
    macro = sync_macro_regime(force=True)
    tickers = get_tracked_tickers()
    logger.info("Running Zero-Key Dual-Horizon update cycle for %d tickers...", len(tickers))

    results: Dict[str, Any] = {}
    total_new_catalysts = 0

    for ticker in tickers:
        try:
            row = analyze_ticker_comprehensive(ticker, macro_state=macro, include_google_rss=True)
            if row:
                results[ticker] = {
                    "price": row.get("price"),
                    "recommendation": row.get("recommendation"),
                }
                total_new_catalysts += 1
        except Exception as exc:
            logger.error("Update failed for %s: %s", ticker, exc)

    db_stats = maintenance_cleanup()
    duration = time.time() - start_time
    logger.info(
        "Update cycle finished in %.1fs | DB size: %.1f KB | Macro Regime: %s",
        duration,
        db_stats.get("total_kb", 0.0),
        macro.get("regime"),
    )

    return {
        "status": "success",
        "new_records": total_new_catalysts,
        "macro_regime": macro.get("regime"),
        "db_stats": db_stats,
        "ticker_data": results,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


class BackgroundScheduler:
    """Runs an initial lite startup sync in the background without blocking server boot."""

    def __init__(self, interval_seconds: int = 600):
        self.interval = interval_seconds
        self.running = False
        self.thread = None

    def start(self):
        if self.running:
            return
        self.running = True
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()
        logger.info("Background scheduler started successfully.")

    def stop(self):
        self.running = False
        logger.info("Background scheduler stopping...")

    def _loop(self):
        try:
            logger.info("Running initial startup macro & disclosures sync...")
            sync_macro_regime(force=False)
            fetch_and_process_politician_trades()
            maintenance_cleanup()
        except Exception as exc:
            logger.error("Error during initial startup sync: %s", exc)

        # Manual refresh keeps free API/CPU usage minimal
        while self.running:
            time.sleep(1)


scheduler = BackgroundScheduler()
