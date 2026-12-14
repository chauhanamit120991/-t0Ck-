import logging
import math
import os
import re
import secrets
import threading
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Dict

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))

from database import (
    calculate_long_short_signals,
    calculate_option_recommendation,
    get_all_signals,
    get_catalysts,
    get_db_connection,
    get_db_size_stats,
    get_macro_state,
    get_opportunities_ranked,
    get_recent_politician_trades,
    get_sector_for_ticker,
    get_stats,
    get_top_politician_stocks,
    init_db,
    maintenance_cleanup,
)
from gemini_client import get_gemini_usage_stats
from market_intel import safe_http_get, validate_ticker
from scheduler import (
    analyze_ticker_on_demand,
    fetch_and_process_politician_trades,
    get_ticker_trade_and_sentiment_stats,
    run_update_cycle,
    scheduler,
    sync_macro_regime,
)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("api")

# ---------------------------------------------------------------------------
# Lightweight In-Memory Sliding-Window Rate Limiter (Zero External Deps)
# ---------------------------------------------------------------------------

_rate_lock = threading.Lock()
_rate_buckets: Dict[str, deque] = defaultdict(deque)


def _check_rate_limit(client_key: str, max_requests: int, window_seconds: int) -> bool:
    now = time.monotonic()
    with _rate_lock:
        bucket = _rate_buckets[client_key]
        while bucket and (now - bucket[0]) > window_seconds:
            bucket.popleft()
        if len(bucket) >= max_requests:
            return False
        bucket.append(now)
        return True


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("Initializing ultra-lite SQLite database...")
    init_db()
    scheduler.start()
    yield
    scheduler.stop()


app = FastAPI(
    title="CapitalIntel Financial Intelligence API",
    description="Zero-key, ultra-lite stock & options dual-horizon analysis API",
    version="2.0.0",
    lifespan=lifespan,
)

app.extra["logger"] = logger

# Strict CORS allow-list (never wildcard origins with credentials)
ALLOWED_ORIGINS = [
    origin.strip()
    for origin in os.getenv(
        "ALLOWED_ORIGINS",
        "http://localhost:5173,http://127.0.0.1:5173,http://localhost:3000,http://127.0.0.1:3000,http://localhost:8000,http://127.0.0.1:8000",
    ).split(",")
    if origin.strip()
]

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Content-Type", "Accept"],
)


# Security Headers & API Rate-Limiting Middleware
# TODO(security): For multi-user or public Render deployments, enforce server-side
# authentication (OAuth2/OIDC or Argon2 sessions with __Host- HttpOnly Secure cookies
# and CSRF tokens) on all /api/* routes, especially POST /api/refresh and POST /api/db/compact.
@app.middleware("http")
async def security_and_rate_limit_middleware(request: Request, call_next):
    path = request.url.path
    if path.startswith("/api/"):
        client_ip = request.client.host if request.client else "unknown"
        if path in ("/api/refresh", "/api/db/compact"):
            allowed = _check_rate_limit(f"expensive:{client_ip}", max_requests=4, window_seconds=60)
        elif path == "/api/stock-analysis":
            allowed = _check_rate_limit(f"analysis:{client_ip}", max_requests=30, window_seconds=60)
        else:
            allowed = _check_rate_limit(f"general:{client_ip}", max_requests=120, window_seconds=60)

        if not allowed:
            return Response(
                content='{"detail":"Rate limit exceeded. Please retry shortly."}',
                status_code=429,
                media_type="application/json",
            )

    csp_nonce = secrets.token_urlsafe(16)
    request.state.csp_nonce = csp_nonce

    response: Response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    # Strict nonce-based CSP (zero 'unsafe-inline' in script-src).
    # TODO(security): Pre-compile frontend JSX with Vite/esbuild so 'unsafe-eval' can also be removed.
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; "
        f"script-src 'self' https://cdnjs.cloudflare.com 'unsafe-eval' 'nonce-{csp_nonce}'; "
        "style-src 'self' https://fonts.googleapis.com 'unsafe-inline'; "
        "font-src 'self' https://fonts.gstatic.com; "
        "img-src 'self' data:; "
        "connect-src 'self'; "
        "frame-ancestors 'none'; "
        "object-src 'none';"
    )
    if path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
    return response


# ---------------------------------------------------------------------------
# New Zero-Key Dual-Horizon & Macro Endpoints
# ---------------------------------------------------------------------------


@app.get("/api/macro-regime")
async def read_macro_regime(refresh: bool = False):
    """Returns live Macroeconomic & Policy Regime (FRED CSV, Fed RSS, Federal Register, VIX/Yields)."""
    try:
        data = sync_macro_regime(force=refresh)
        return {"status": "success", "data": data}
    except Exception as exc:
        logger.error("Failed to fetch macro regime: %s", exc)
        raise HTTPException(status_code=500, detail="Failed to fetch macroeconomic regime.")


@app.get("/api/opportunities")
async def read_opportunities(horizon: str = "all", limit: int = 30):
    """
    Returns tracked stocks separated cleanly into Short-Term Trades, Long-Term Compounders,
    Aligned Leaders, Tactical Trades, and Contrarian Accumulation pullbacks.
    """
    if horizon not in ("all", "short_term", "long_term"):
        raise HTTPException(status_code=400, detail="Invalid horizon parameter.")
    try:
        data = get_opportunities_ranked(horizon=horizon, limit=limit)
        data["macro_regime"] = get_macro_state()
        return {"status": "success", "data": data}
    except Exception as exc:
        logger.error("Failed to compute ranked opportunities: %s", exc)
        raise HTTPException(status_code=500, detail="Failed to fetch opportunities.")


@app.get("/api/catalysts")
async def read_catalysts(ticker: str = None, limit: int = 60):
    """Returns deduplicated, noise-filtered SEC 8-K, leadership, earnings, and policy catalysts."""
    cleaned_ticker = None
    if ticker:
        try:
            cleaned_ticker = validate_ticker(ticker)
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid ticker symbol.")
    try:
        events = get_catalysts(ticker=cleaned_ticker, limit=limit)
        return {"status": "success", "data": events}
    except Exception as exc:
        logger.error("Failed to fetch catalysts: %s", exc)
        raise HTTPException(status_code=500, detail="Failed to fetch catalysts.")


@app.post("/api/db/compact")
async def compact_database():
    """Manually prunes expired rows and runs SQLite VACUUM + WAL truncation to reclaim disk space."""
    try:
        before = get_db_size_stats()
        after = maintenance_cleanup(force_vacuum=True)
        return {
            "status": "success",
            "before_kb": before["total_kb"],
            "after_kb": after["total_kb"],
            "reclaimed_kb": round(max(0.0, before["total_kb"] - after["total_kb"]), 1),
            "db_stats": after,
        }
    except Exception as exc:
        logger.error("Database compaction failed: %s", exc)
        raise HTTPException(status_code=500, detail="Failed to compact database.")


# ---------------------------------------------------------------------------
# Upgraded Existing Endpoints (100% Backward Compatible)
# ---------------------------------------------------------------------------


@app.get("/api/signals")
async def read_signals(limit: int = 100):
    try:
        signals = get_all_signals(limit=limit)
        return {"status": "success", "data": signals}
    except Exception as exc:
        logger.error("Failed to fetch signals: %s", exc)
        raise HTTPException(status_code=500, detail="Failed to fetch signals.")


@app.get("/api/stats")
async def read_stats():
    try:
        stats = get_stats()
        stats["db_stats"] = get_db_size_stats()
        return {"status": "success", "data": stats}
    except Exception as exc:
        logger.error("Failed to fetch statistics: %s", exc)
        raise HTTPException(status_code=500, detail="Failed to fetch statistics.")


@app.post("/api/refresh")
async def refresh_signals():
    """Triggers a full zero-key refresh (macro + Congressional trades + tracked tickers + DB compaction)."""
    try:
        new_trades = fetch_and_process_politician_trades()
        stats = run_update_cycle()
        stats["new_trades"] = new_trades
        return stats
    except Exception as exc:
        logger.error("Refresh cycle failed: %s", exc)
        raise HTTPException(status_code=500, detail="Refresh cycle failed.")


@app.get("/api/politician-trades")
async def read_politician_trades(
    limit: int = 100,
    ticker: str = None,
    party: str = None,
    tx_type: str = None,
    prominent_only: bool = True,
):
    try:
        trades = get_recent_politician_trades(
            limit=limit, ticker=ticker, party=party, tx_type=tx_type, prominent_only=prominent_only
        )
        return {"status": "success", "data": trades}
    except Exception as exc:
        logger.error("Failed to fetch politician trades: %s", exc)
        raise HTTPException(status_code=500, detail="Failed to fetch politician trades.")


@app.get("/api/politician-top-stocks")
async def read_politician_top_stocks(limit: int = 10, prominent_only: bool = True):
    try:
        stocks = get_top_politician_stocks(limit=limit, prominent_only=prominent_only)
        return {"status": "success", "data": stocks}
    except Exception as exc:
        logger.error("Failed to fetch top politician stocks: %s", exc)
        raise HTTPException(status_code=500, detail="Failed to fetch top politician stocks.")


@app.get("/api/stock-chart")
async def get_stock_chart(ticker: str):
    """Retrieves 6 months of historical daily stock candles for charting."""
    try:
        ticker_clean = validate_ticker(ticker)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid ticker symbol.")

    try:
        import yfinance as yf
        hist = yf.Ticker(ticker_clean).history(period="6mo")
        if hist.empty:
            raise HTTPException(status_code=404, detail="No chart data found for ticker.")

        data = [
            {
                "time": index.strftime("%Y-%m-%d"),
                "open": float(row["Open"]),
                "high": float(row["High"]),
                "low": float(row["Low"]),
                "close": float(row["Close"]),
                "volume": int(row["Volume"]),
            }
            for index, row in hist.iterrows()
        ]
        return {"status": "success", "data": data}
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("Failed to fetch chart data for %s: %s", ticker_clean, exc)
        raise HTTPException(status_code=500, detail="Failed to fetch chart data.")


@app.get("/api/stock-analysis")
async def get_stock_analysis_detail(ticker: str, refresh: bool = False):
    """
    Retrieves cached Dual-Horizon analysis (earnings beat/miss, SEC 8-K/Form 4, RVOL,
    sector alpha, real option chain plan, quadrant) or computes it live on demand.
    """
    try:
        ticker_upper = validate_ticker(ticker)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid ticker symbol.")

    try:
        data = None
        if not refresh:
            conn = get_db_connection()
            try:
                row = conn.execute(
                    "SELECT * FROM stock_analysis WHERE ticker = ?", (ticker_upper,)
                ).fetchone()
                if row and row["intel_json"]:
                    data = dict(row)
            finally:
                conn.close()

        if not data:
            data = analyze_ticker_on_demand(ticker_upper)

        if not data:
            return {"status": "not_found", "data": None}

        buy_count, sell_count, avg_sentiment = get_ticker_trade_and_sentiment_stats(ticker_upper)

        avg_amount_low = avg_amount_high = 0.0
        conn = get_db_connection()
        try:
            row_amt = conn.execute(
                "SELECT AVG(amount_low), AVG(amount_high) FROM politician_trades WHERE ticker = ?",
                (ticker_upper,),
            ).fetchone()
            if row_amt:
                avg_amount_low = float(row_amt[0] or 0.0)
                avg_amount_high = float(row_amt[1] or 0.0)
        finally:
            conn.close()

        data["buy_count"] = buy_count
        data["sell_count"] = sell_count
        data["avg_news_sentiment"] = avg_sentiment
        data["avg_amount_low"] = avg_amount_low
        data["avg_amount_high"] = avg_amount_high
        data["sector"] = get_sector_for_ticker(ticker_upper)
        data["last_price"] = data.get("price")
        data["signal"] = data.get("recommendation")

        data = calculate_long_short_signals(data)
        data.pop("intel_json", None)

        if not data.get("option_strategy"):
            data["option_strategy"] = calculate_option_recommendation(
                ticker=ticker_upper,
                price=data.get("price") or 0.0,
                recommendation=data.get("recommendation") or "Hold",
                sentiment_score=avg_sentiment,
            )

        data["top_catalysts"] = get_catalysts(ticker=ticker_upper, limit=5)
        data["macro_context"] = get_macro_state()
        return {"status": "success", "data": data}
    except Exception as exc:
        logger.error("Failed to fetch stock analysis for %s: %s", ticker_upper, exc)
        raise HTTPException(status_code=500, detail="Failed to fetch stock analysis.")


@app.get("/api/market-trends/trending")
async def get_trending_tickers():
    """Fetches trending stock tickers from Yahoo Finance over TLS-verified HTTPS."""
    try:
        import yfinance as yf

        resp = safe_http_get("https://query1.finance.yahoo.com/v1/finance/trending/US", timeout=10.0)
        payload = resp.json()
        symbols = [q["symbol"] for q in payload["finance"]["result"][0]["quotes"]][:10]

        res = []
        for symbol in symbols:
            try:
                t = yf.Ticker(symbol)
                info = t.fast_info
                price = info.get("lastPrice") or 0.0
                prev_close = info.get("previousClose") or price
                change = price - prev_close
                change_percent = (change / prev_close * 100) if prev_close else 0.0
                name = symbol
                try:
                    name = t.info.get("shortName") or t.info.get("longName") or symbol
                except Exception:
                    pass
                res.append({
                    "symbol": symbol,
                    "name": name,
                    "price": price,
                    "change": change,
                    "change_percent": change_percent,
                    "market_cap": f"${info.get('marketCap')/1e9:.2f}B" if info.get("marketCap") else "N/A",
                    "volume": f"{info.get('lastVolume')/1e6:.2f}M" if info.get("lastVolume") else "N/A",
                })
            except Exception:
                res.append({
                    "symbol": symbol, "name": symbol, "price": 0.0,
                    "change": 0.0, "change_percent": 0.0, "market_cap": "N/A", "volume": "N/A",
                })
        return {"status": "success", "data": res}
    except Exception as exc:
        logger.error("Failed to fetch trending tickers: %s", exc)
        raise HTTPException(status_code=500, detail="Failed to fetch trending tickers.")


@app.get("/api/market-trends/gainers")
async def get_top_gainers():
    """Fetches day gainers from Yahoo Finance screener over TLS-verified HTTPS."""
    try:
        resp = safe_http_get(
            "https://query1.finance.yahoo.com/v1/finance/screener/predefined/saved?formatted=true&scrIds=day_gainers",
            timeout=10.0,
        )
        quotes = resp.json()["finance"]["result"][0].get("quotes", [])
        res = [
            {
                "symbol": q.get("symbol"),
                "name": q.get("shortName") or q.get("longName") or q.get("symbol"),
                "price": q.get("regularMarketPrice", {}).get("raw", 0.0),
                "change": q.get("regularMarketChange", {}).get("raw", 0.0),
                "change_percent": q.get("regularMarketChangePercent", {}).get("raw", 0.0),
                "market_cap": q.get("marketCap", {}).get("fmt", "N/A"),
                "volume": q.get("regularMarketVolume", {}).get("fmt", "N/A"),
            }
            for q in quotes[:10]
        ]
        return {"status": "success", "data": res}
    except Exception as exc:
        logger.error("Failed to fetch top gainers: %s", exc)
        raise HTTPException(status_code=500, detail="Failed to fetch top gainers.")


@app.get("/api/market-vix-analysis")
async def get_market_vix_analysis():
    """Fetches VIX and S&P 500 data, performs risk assessment, and computes drawdown boundaries."""
    try:
        import yfinance as yf

        vix_hist = yf.Ticker("^VIX").history(period="30d")
        if vix_hist.empty:
            raise HTTPException(status_code=404, detail="Failed to fetch VIX historical data.")

        current_vix = float(vix_hist["Close"].iloc[-1])
        prev_vix = float(vix_hist["Close"].iloc[-2]) if len(vix_hist) >= 2 else current_vix
        vix_change = current_vix - prev_vix
        vix_change_pct = (vix_change / prev_vix * 100) if prev_vix else 0.0
        vix_sma_20 = float(vix_hist["Close"].tail(20).mean())

        sp500_hist = yf.Ticker("^GSPC").history(period="2d")
        current_sp = sp_change = sp_change_pct = 0.0
        if not sp500_hist.empty:
            current_sp = float(sp500_hist["Close"].iloc[-1])
            if len(sp500_hist) >= 2:
                prev_sp = float(sp500_hist["Close"].iloc[-2])
                sp_change = current_sp - prev_sp
                sp_change_pct = (sp_change / prev_sp * 100) if prev_sp else 0.0

        sqrt_12 = math.sqrt(12.0)
        expected_low_pct_1sd = -(current_vix / sqrt_12)
        expected_low_pct_2sd = -(current_vix * 2.0 / sqrt_12)

        if current_vix < 12.0:
            fear_level, color_theme = "Extreme Complacency", "cyan"
            fear_desc = "VIX is extremely low. Market complacency can precede short-term pullbacks."
        elif current_vix < 20.0:
            fear_level, color_theme = "Low to Moderate Fear", "emerald"
            fear_desc = "VIX is within normal historical ranges, supportive of standard trend continuation."
        elif current_vix < 30.0:
            fear_level, color_theme = "Elevated Fear", "amber"
            fear_desc = "VIX is elevated. Uncertainty is high; favor defined-risk option spreads."
        else:
            fear_level, color_theme = "Panic & Capitulation", "rose"
            fear_desc = "VIX is in extreme panic territory. Historically offers contrarian long-term entries for quality compounders."

        if current_vix > vix_sma_20:
            if current_vix > 20.0:
                market_bias = "Risk-Off / Short-Term Bearish"
                bias_desc = "VIX is rising above its 20-day average and above 20, signaling active downside hedging."
            else:
                market_bias = "Caution / Rising Volatility"
                bias_desc = "VIX is climbing above its 20-day trend; monitor for volatility expansion."
        else:
            if current_vix > 20.0:
                market_bias = "Elevated Risk / Consolidating"
                bias_desc = "VIX remains above 20 but is trending below its 20-day SMA, signaling stabilization."
            else:
                market_bias = "Risk-On / Strong Bullish Trend"
                bias_desc = "VIX is low and below its 20-day average, supporting a stable uptrend."

        return {
            "status": "success",
            "data": {
                "vix_price": current_vix,
                "vix_change": vix_change,
                "vix_change_pct": vix_change_pct,
                "vix_sma_20": vix_sma_20,
                "sp500_price": current_sp,
                "sp500_change": sp_change,
                "sp500_change_pct": sp_change_pct,
                "expected_low_pct_1sd": expected_low_pct_1sd,
                "expected_low_pct_2sd": expected_low_pct_2sd,
                "fear_level": fear_level,
                "color_theme": color_theme,
                "fear_desc": fear_desc,
                "market_bias": market_bias,
                "bias_desc": bias_desc,
                "last_updated": datetime.now(timezone.utc).isoformat(),
            },
        }
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("Failed to fetch VIX analysis: %s", exc)
        raise HTTPException(status_code=500, detail="Failed to fetch market VIX analysis.")


@app.get("/api/health")
async def health_check():
    """Health check endpoint with live SQLite footprint, Macro Regime, and Gemini token-saving stats."""
    macro = get_macro_state()
    return {
        "status": "healthy",
        "scheduler_running": scheduler.running,
        "database_connected": True,
        "db_stats": get_db_size_stats(),
        "macro_regime": macro.get("regime") if macro else "Pending Sync",
        "gemini_usage": get_gemini_usage_stats(),
    }


# Serve index.html with a per-request cryptographic CSP nonce for boot.js (zero 'unsafe-inline')
FRONTEND_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "frontend")


@app.get("/", include_in_schema=False)
@app.get("/index.html", include_in_schema=False)
async def serve_index(request: Request):
    index_file = os.path.join(FRONTEND_PATH, "index.html")
    if not os.path.exists(index_file):
        raise HTTPException(status_code=404, detail="Frontend index not found.")
    with open(index_file, "r", encoding="utf-8") as fh:
        html = fh.read()
    nonce = getattr(request.state, "csp_nonce", "")
    html = html.replace("__CSP_NONCE__", nonce)
    return Response(content=html, media_type="text/html; charset=utf-8", headers={"Cache-Control": "no-store"})


# Serve remaining static frontend assets (must be mounted after API & root routes)
if os.path.exists(FRONTEND_PATH):
    app.mount("/", StaticFiles(directory=FRONTEND_PATH, html=False), name="frontend")
