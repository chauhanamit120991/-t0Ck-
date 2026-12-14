import json
import math
import os
import re
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "market.db")

_INIT_LOCK = threading.Lock()
_DB_INITIALIZED = False

# Configurable ultra-lite retention limits
MAX_CATALYSTS_PER_TICKER = 15
MAX_CACHED_TICKERS = 250
SHORT_TERM_CATALYST_TTL_DAYS = 21
STRUCTURAL_CATALYST_TTL_DAYS = 120
IV_HISTORY_TTL_DAYS = 370  # ~260 trading days
SOFT_DB_SIZE_LIMIT_MB = 10.0


def get_db_connection() -> sqlite3.Connection:
    """Establishes a WAL-enabled, busy-timeout-safe connection to the SQLite database."""
    conn = sqlite3.connect(DB_PATH, timeout=15.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout = 5000;")
    except sqlite3.Error:
        pass
    return conn


def init_db(force: bool = False) -> None:
    """Initializes the SQLite database with ultra-lite pragmas and additive schema migrations."""
    global _DB_INITIALIZED
    if _DB_INITIALIZED and not force:
        return

    with _INIT_LOCK:
        if _DB_INITIALIZED and not force:
            return

        conn = get_db_connection()
        try:
            # Configure incremental auto-vacuum & WAL mode to keep disk footprint tiny
            conn.execute("PRAGMA journal_mode = WAL;")
            conn.execute("PRAGMA synchronous = NORMAL;")
            conn.execute("PRAGMA auto_vacuum = INCREMENTAL;")

            conn.execute("""
                CREATE TABLE IF NOT EXISTS signals (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ticker TEXT NOT NULL,
                    price REAL NOT NULL,
                    headline TEXT UNIQUE NOT NULL,
                    sentiment_score REAL NOT NULL,
                    explanation TEXT,
                    timestamp TEXT NOT NULL
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS politician_trades (
                    id TEXT PRIMARY KEY,
                    filer_name TEXT NOT NULL,
                    chamber TEXT,
                    party TEXT,
                    state TEXT,
                    ticker TEXT,
                    asset_name TEXT,
                    transaction_date TEXT NOT NULL,
                    filing_date TEXT,
                    transaction_type TEXT,
                    amount_range TEXT,
                    amount_low REAL,
                    amount_high REAL,
                    doc_url TEXT
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS stock_analysis (
                    ticker TEXT PRIMARY KEY,
                    price REAL NOT NULL,
                    rsi REAL,
                    sma_50 REAL,
                    sma_200 REAL,
                    peg_ratio REAL,
                    pe_ratio REAL,
                    recommendation TEXT,
                    last_updated TEXT NOT NULL,
                    intel_json TEXT
                )
            """)
            # Additive migration for existing DBs that predate intel_json
            cols = {row[1] for row in conn.execute("PRAGMA table_info(stock_analysis);").fetchall()}
            if "intel_json" not in cols:
                conn.execute("ALTER TABLE stock_analysis ADD COLUMN intel_json TEXT;")

            # Ultra-lite macro state (1 single compact row, < 15 KB)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS macro_state (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    regime TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
            """)

            # Rolling IV30 / HV20 snapshot ring (4 tiny columns -> < 650 KB for 50 tickers/yr)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS iv_history (
                    ticker TEXT NOT NULL,
                    snap_date TEXT NOT NULL,
                    iv_30 REAL,
                    hv_20 REAL,
                    PRIMARY KEY (ticker, snap_date)
                )
            """)

            # Filtered, deduplicated high-materiality catalysts only (zero noise stored)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS catalyst_events (
                    cluster_id TEXT PRIMARY KEY,
                    ticker TEXT NOT NULL,
                    headline TEXT NOT NULL,
                    source TEXT,
                    authority_weight REAL NOT NULL,
                    mention_count INTEGER NOT NULL DEFAULT 1,
                    event_category TEXT NOT NULL,
                    horizon_impact TEXT NOT NULL,
                    sentiment_score REAL NOT NULL,
                    materiality_score REAL NOT NULL,
                    leadership_flag TEXT,
                    guidance_direction TEXT,
                    rationale TEXT,
                    published_at TEXT NOT NULL
                )
            """)

            # Compact indexes for fast reads
            conn.execute("CREATE INDEX IF NOT EXISTS idx_catalysts_ticker_date ON catalyst_events(ticker, published_at DESC);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_signals_ticker_ts ON signals(ticker, timestamp DESC);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_trades_ticker_date ON politician_trades(ticker, transaction_date DESC);")
            conn.commit()
            _DB_INITIALIZED = True
        except Exception as exc:
            print(f"Error initializing database: {exc}")
        finally:
            conn.close()

        seed_mock_data()
        maintenance_cleanup()


def seed_mock_data() -> None:
    """Seeds sample politician trades only if the table is completely empty."""
    today = datetime.now()
    date_1 = (today - timedelta(days=1)).strftime("%Y-%m-%d")
    date_2 = (today - timedelta(days=2)).strftime("%Y-%m-%d")

    mock_trades = [
        ("mock_1", "Nancy Pelosi", "senate", "D", "CA", "NVDA", "NVIDIA Corporation Common Stock", date_1, date_1, "Purchase", "$500,001 - $1,000,000", 500001, 1000000, "https://disclosures-clerk.house.gov/"),
        ("mock_2", "Tommy Tuberville", "senate", "R", "AL", "TSLA", "Tesla Inc. Common Stock", date_1, date_1, "Purchase", "$100,001 - $250,000", 100001, 250000, "https://disclosures-clerk.house.gov/"),
        ("mock_3", "Michael McCaul", "house", "R", "TX", "MSFT", "Microsoft Corporation Common Stock", date_2, date_2, "Purchase", "$50,001 - $100,000", 50001, 100000, "https://disclosures-clerk.house.gov/"),
        ("mock_4", "Ro Khanna", "house", "D", "CA", "AAPL", "Apple Inc. Common Stock", date_2, date_2, "Purchase", "$15,001 - $50,000", 15001, 50000, "https://disclosures-clerk.house.gov/"),
        ("mock_5", "Josh Gottheimer", "house", "D", "NJ", "GOOGL", "Alphabet Inc. Common Stock", date_1, date_1, "Purchase", "$1,001 - $15,000", 1001, 15000, "https://disclosures-clerk.house.gov/"),
        ("mock_6", "Nancy Pelosi", "senate", "D", "CA", "AAPL", "Apple Inc. Common Stock", date_1, date_1, "Sale (Full)", "$100,001 - $250,000", 100001, 250000, "https://disclosures-clerk.house.gov/"),
    ]

    conn = get_db_connection()
    try:
        count = conn.execute("SELECT COUNT(*) FROM politician_trades;").fetchone()[0]
        if count == 0:
            conn.executemany(
                """
                INSERT OR IGNORE INTO politician_trades (
                    id, filer_name, chamber, party, state, ticker, asset_name,
                    transaction_date, filing_date, transaction_type, amount_range,
                    amount_low, amount_high, doc_url
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                mock_trades,
            )
            conn.commit()
    except Exception as exc:
        print(f"Error seeding mock data: {exc}")
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Automatic Space Reclamation & Storage Budget Enforcement
# ---------------------------------------------------------------------------


def get_db_size_stats() -> Dict[str, Any]:
    """Returns current SQLite disk footprint (main + WAL) and table row counts."""
    main_bytes = os.path.getsize(DB_PATH) if os.path.exists(DB_PATH) else 0
    wal_path = DB_PATH + "-wal"
    wal_bytes = os.path.getsize(wal_path) if os.path.exists(wal_path) else 0
    total_bytes = main_bytes + wal_bytes

    counts: Dict[str, int] = {}
    conn = get_db_connection()
    try:
        for tbl in ("stock_analysis", "catalyst_events", "iv_history", "signals", "politician_trades"):
            try:
                counts[tbl] = int(conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0])
            except sqlite3.Error:
                counts[tbl] = 0
    finally:
        conn.close()

    return {
        "total_kb": round(total_bytes / 1024.0, 1),
        "total_mb": round(total_bytes / (1024.0 * 1024.0), 3),
        "soft_limit_mb": SOFT_DB_SIZE_LIMIT_MB,
        "row_counts": counts,
    }


def maintenance_cleanup(
    news_days_limit: int = 10,
    trades_days_limit: int = 60,
    force_vacuum: bool = False,
) -> Dict[str, Any]:
    """
    Enforces strict ultra-lite DB footprint:
    - Prunes expired rows by horizon TTL (never wipes rolling IV Rank or active fundamentals).
    - Caps catalysts at MAX_CATALYSTS_PER_TICKER and evicts stale LRU tickers beyond MAX_CACHED_TICKERS.
    - Reclaims freed OS disk pages via incremental_vacuum + WAL truncation (or full VACUUM if > soft limit).
    """
    now = datetime.now(timezone.utc)
    iso_news_cutoff = (now - timedelta(days=news_days_limit)).isoformat()
    iso_st_cat_cutoff = (now - timedelta(days=SHORT_TERM_CATALYST_TTL_DAYS)).isoformat()
    iso_lt_cat_cutoff = (now - timedelta(days=STRUCTURAL_CATALYST_TTL_DAYS)).isoformat()
    date_trades_cutoff = (now - timedelta(days=trades_days_limit)).strftime("%Y-%m-%d")
    date_iv_cutoff = (now - timedelta(days=IV_HISTORY_TTL_DAYS)).strftime("%Y-%m-%d")

    conn = get_db_connection()
    try:
        conn.execute("DELETE FROM politician_trades WHERE transaction_date < ?", (date_trades_cutoff,))
        conn.execute("DELETE FROM signals WHERE timestamp < ?", (iso_news_cutoff,))
        conn.execute("DELETE FROM iv_history WHERE snap_date < ?", (date_iv_cutoff,))

        # Horizon-aware catalyst pruning
        conn.execute(
            """
            DELETE FROM catalyst_events
            WHERE (horizon_impact = 'short_term_only' AND published_at < ?)
               OR (published_at < ?)
            """,
            (iso_st_cat_cutoff, iso_lt_cat_cutoff),
        )

        # Enforce per-ticker catalyst row cap (keep latest MAX_CATALYSTS_PER_TICKER per ticker)
        conn.execute(
            """
            DELETE FROM catalyst_events
            WHERE cluster_id IN (
                SELECT cluster_id FROM (
                    SELECT cluster_id,
                           ROW_NUMBER() OVER (PARTITION BY ticker ORDER BY published_at DESC, materiality_score DESC) AS rn
                    FROM catalyst_events
                ) WHERE rn > ?
            )
            """,
            (MAX_CATALYSTS_PER_TICKER,),
        )

        # Enforce LRU ticker cap on stock_analysis
        conn.execute(
            """
            DELETE FROM stock_analysis
            WHERE ticker IN (
                SELECT ticker FROM stock_analysis
                ORDER BY last_updated DESC
                LIMIT -1 OFFSET ?
            )
            """,
            (MAX_CACHED_TICKERS,),
        )

        # Remove mock politician trades once real trades exist
        real_count = conn.execute("SELECT COUNT(*) FROM politician_trades WHERE id NOT LIKE 'mock%'").fetchone()[0]
        if real_count > 0:
            conn.execute("DELETE FROM politician_trades WHERE id LIKE 'mock%'")

        conn.commit()

        # Reclaim freed disk pages automatically
        size_mb = (os.path.getsize(DB_PATH) / (1024.0 * 1024.0)) if os.path.exists(DB_PATH) else 0.0
        if force_vacuum or size_mb >= SOFT_DB_SIZE_LIMIT_MB:
            conn.execute("VACUUM;")
        else:
            conn.execute("PRAGMA incremental_vacuum(200);")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
    except Exception as exc:
        print(f"Error during database maintenance cleanup: {exc}")
    finally:
        conn.close()

    return get_db_size_stats()


# Backward-compatible alias
def prune_old_data(news_days_limit: int = 10, trades_days_limit: int = 60) -> None:
    maintenance_cleanup(news_days_limit=news_days_limit, trades_days_limit=trades_days_limit)


# ---------------------------------------------------------------------------
# Macro State, IV History & Filtered Catalyst Persistence
# ---------------------------------------------------------------------------


def save_macro_state(snapshot: Dict[str, Any]) -> bool:
    """Upserts the single compact macro_state row (< 15 KB)."""
    init_db()
    conn = get_db_connection()
    try:
        conn.execute(
            """
            INSERT INTO macro_state (id, regime, payload_json, updated_at)
            VALUES (1, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                regime = excluded.regime,
                payload_json = excluded.payload_json,
                updated_at = excluded.updated_at
            """,
            (
                str(snapshot.get("regime", "Risk-On Expansion")),
                json.dumps(snapshot, separators=(",", ":")),
                snapshot.get("updated_at") or datetime.now(timezone.utc).isoformat(),
            ),
        )
        conn.commit()
        return True
    except Exception as exc:
        print(f"Error saving macro state: {exc}")
        return False
    finally:
        conn.close()


def get_macro_state() -> Optional[Dict[str, Any]]:
    """Retrieves the cached Macro & Policy Regime snapshot."""
    init_db()
    conn = get_db_connection()
    try:
        row = conn.execute("SELECT payload_json FROM macro_state WHERE id = 1").fetchone()
        if row and row["payload_json"]:
            return json.loads(row["payload_json"])
        return None
    except Exception:
        return None
    finally:
        conn.close()


def save_iv_snapshot(ticker: str, iv_30: Optional[float], hv_20: Optional[float]) -> None:
    """Saves today's compact IV30/HV20 observation (1 tiny row per ticker per day)."""
    if iv_30 is None and hv_20 is None:
        return
    init_db()
    snap_date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    conn = get_db_connection()
    try:
        conn.execute(
            """
            INSERT INTO iv_history (ticker, snap_date, iv_30, hv_20)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(ticker, snap_date) DO UPDATE SET
                iv_30 = COALESCE(excluded.iv_30, iv_history.iv_30),
                hv_20 = COALESCE(excluded.hv_20, iv_history.hv_20)
            """,
            (ticker.upper().strip(), snap_date, iv_30, hv_20),
        )
        conn.commit()
    except Exception:
        pass
    finally:
        conn.close()


def get_iv_52w_bounds(ticker: str) -> Optional[Tuple[float, float]]:
    """Returns (min_iv_30, max_iv_30) over the past year if at least 15 observations exist."""
    init_db()
    conn = get_db_connection()
    try:
        row = conn.execute(
            """
            SELECT COUNT(*), MIN(iv_30), MAX(iv_30)
            FROM iv_history
            WHERE ticker = ? AND iv_30 IS NOT NULL
            """,
            (ticker.upper().strip(),),
        ).fetchone()
        if row and row[0] >= 15 and row[1] is not None and row[2] is not None:
            return float(row[1]), float(row[2])
        return None
    finally:
        conn.close()


def save_catalyst_event(event: Dict[str, Any]) -> bool:
    """
    Persists a deduplicated, high-materiality catalyst event (drops noise before insert).
    If the same cluster already exists, merges mention_count and keeps higher authority.
    """
    if event.get("is_noise_or_opinion") or float(event.get("materiality_score", 0.0)) < 0.35:
        return False

    init_db()
    conn = get_db_connection()
    try:
        conn.execute(
            """
            INSERT INTO catalyst_events (
                cluster_id, ticker, headline, source, authority_weight, mention_count,
                event_category, horizon_impact, sentiment_score, materiality_score,
                leadership_flag, guidance_direction, rationale, published_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(cluster_id) DO UPDATE SET
                mention_count = MAX(catalyst_events.mention_count, excluded.mention_count),
                authority_weight = MAX(catalyst_events.authority_weight, excluded.authority_weight),
                materiality_score = MAX(catalyst_events.materiality_score, excluded.materiality_score)
            """,
            (
                event["cluster_id"],
                event["ticker"].upper().strip(),
                (event["headline"] or "")[:300],
                (event.get("source") or "Unknown")[:80],
                float(event.get("authority_weight", 0.55)),
                int(event.get("mention_count", 1)),
                event.get("event_category", "other_noise"),
                event.get("horizon_impact", "short_term_only"),
                float(event.get("sentiment_score", 0.0)),
                float(event.get("materiality_score", 0.50)),
                event.get("leadership_flag"),
                event.get("guidance_direction"),
                (event.get("rationale") or "")[:320],
                event.get("published_at") or datetime.now(timezone.utc).isoformat(),
            ),
        )
        conn.commit()
        return True
    except Exception as exc:
        print(f"Error saving catalyst event: {exc}")
        return False
    finally:
        conn.close()


def get_catalysts(ticker: Optional[str] = None, limit: int = 60) -> List[Dict[str, Any]]:
    """Retrieves filtered high-materiality catalysts sorted by recency & materiality."""
    init_db()
    limit_val = min(max(int(limit), 1), 200)
    conn = get_db_connection()
    try:
        if ticker and re.match(r"^[A-Za-z0-9\.\-^=]{1,15}$", ticker):
            cursor = conn.execute(
                """
                SELECT * FROM catalyst_events
                WHERE ticker = ?
                ORDER BY published_at DESC, materiality_score DESC
                LIMIT ?
                """,
                (ticker.upper().strip(), limit_val),
            )
        else:
            cursor = conn.execute(
                """
                SELECT * FROM catalyst_events
                ORDER BY published_at DESC, materiality_score DESC
                LIMIT ?
                """,
                (limit_val,),
            )
        return [dict(r) for r in cursor.fetchall()]
    finally:
        conn.close()


def compute_decayed_catalyst_scores(ticker: str) -> Dict[str, Any]:
    """
    Stage 5 Time-Decay Engine: computes separate decayed short-term and long-term
    catalyst scores plus veto/leadership flags for a ticker from catalyst_events.
    """
    events = get_catalysts(ticker=ticker, limit=15)
    now = datetime.now(timezone.utc)

    st_weighted_sum = 0.0
    st_weight_total = 0.0
    lt_weighted_sum = 0.0
    lt_weight_total = 0.0
    leadership_alerts: List[str] = []
    guidance_signal: Optional[str] = None
    has_governance_veto = False

    half_life_map_st = {
        "analyst_action": 2.0,
        "macro_policy_tariff": 4.0,
        "earnings_guidance": 14.0,
        "leadership_change": 10.0,
        "m_and_a_partnership": 10.0,
        "product_regulatory_fda": 10.0,
        "legal_antitrust_sec": 21.0,
        "capital_allocation": 7.0,
    }
    half_life_map_lt = {
        "earnings_guidance": 90.0,
        "leadership_change": 180.0,
        "m_and_a_partnership": 180.0,
        "product_regulatory_fda": 180.0,
        "legal_antitrust_sec": 365.0,
        "capital_allocation": 90.0,
        "macro_policy_tariff": 45.0,
    }

    for ev in events:
        cat = ev.get("event_category", "other_noise")
        horizon = ev.get("horizon_impact", "short_term_only")
        auth = float(ev.get("authority_weight", 0.55))
        mat = float(ev.get("materiality_score", 0.4))
        sent = float(ev.get("sentiment_score", 0.0))
        mentions = max(1, int(ev.get("mention_count", 1)))
        mention_boost = 1.0 + min(0.35, 0.12 * math.log2(mentions))

        age_days = 1.0
        pub = ev.get("published_at") or ""
        try:
            dt = datetime.fromisoformat(pub.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            age_days = max(0.0, (now - dt).total_seconds() / 86400.0)
        except Exception:
            try:
                dt = datetime.strptime(pub[:10], "%Y-%m-%d").replace(tzinfo=timezone.utc)
                age_days = max(0.0, (now - dt).total_seconds() / 86400.0)
            except Exception:
                age_days = 3.0

        if horizon in ("short_term_only", "both"):
            hl = half_life_map_st.get(cat, 5.0)
            w = auth * mat * mention_boost * (0.5 ** (age_days / hl))
            st_weighted_sum += w * sent
            st_weight_total += w

        if horizon in ("long_term_structural", "both") and cat != "analyst_action":
            hl_lt = half_life_map_lt.get(cat, 90.0)
            w_lt = auth * mat * (0.5 ** (age_days / hl_lt))
            lt_weighted_sum += w_lt * sent
            lt_weight_total += w_lt

        l_flag = ev.get("leadership_flag")
        if l_flag and age_days <= 45:
            leadership_alerts.append(f"{l_flag}: {ev.get('headline', '')[:90]}")
            if l_flag == "governance_controversy":
                has_governance_veto = True
        if not guidance_signal and ev.get("guidance_direction") and age_days <= 45:
            guidance_signal = ev.get("guidance_direction")

    st_score_norm = (st_weighted_sum / st_weight_total) if st_weight_total > 0.05 else 0.0
    lt_score_norm = (lt_weighted_sum / lt_weight_total) if lt_weight_total > 0.05 else 0.0

    return {
        "st_catalyst_sentiment": round(max(-1.0, min(1.0, st_score_norm)), 3),
        "lt_catalyst_sentiment": round(max(-1.0, min(1.0, lt_score_norm)), 3),
        "catalyst_count": len(events),
        "leadership_alerts": leadership_alerts[:3],
        "guidance_direction": guidance_signal,
        "has_governance_veto": has_governance_veto,
        "top_catalysts": events[:5],
    }


# ---------------------------------------------------------------------------
# Stock Analysis & Existing Table Operations
# ---------------------------------------------------------------------------


def save_stock_analysis(
    ticker: str,
    price: float,
    rsi: Optional[float],
    sma_50: Optional[float],
    sma_200: Optional[float],
    peg_ratio: Optional[float],
    pe_ratio: Optional[float],
    recommendation: str,
    intel_payload: Optional[Dict[str, Any]] = None,
) -> bool:
    """Saves or updates technical, fundamental, and compact dual-horizon intel for a ticker."""
    init_db()
    conn = get_db_connection()
    try:
        intel_str = json.dumps(intel_payload, separators=(",", ":")) if intel_payload is not None else None
        conn.execute(
            """
            INSERT INTO stock_analysis (
                ticker, price, rsi, sma_50, sma_200, peg_ratio, pe_ratio, recommendation, last_updated, intel_json
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(ticker) DO UPDATE SET
                price = excluded.price,
                rsi = excluded.rsi,
                sma_50 = excluded.sma_50,
                sma_200 = excluded.sma_200,
                peg_ratio = excluded.peg_ratio,
                pe_ratio = excluded.pe_ratio,
                recommendation = excluded.recommendation,
                last_updated = excluded.last_updated,
                intel_json = COALESCE(excluded.intel_json, stock_analysis.intel_json)
            """,
            (
                ticker.upper().strip(),
                price,
                rsi,
                sma_50,
                sma_200,
                peg_ratio,
                pe_ratio,
                recommendation,
                datetime.now(timezone.utc).isoformat(),
                intel_str,
            ),
        )
        conn.commit()
        return True
    except Exception as exc:
        print(f"Error saving stock analysis for {ticker}: {exc}")
        return False
    finally:
        conn.close()


def save_signal(
    ticker: str,
    price: float,
    headline: str,
    sentiment_score: float,
    explanation: str,
    timestamp: str,
) -> bool:
    """Saves a financial signal to the signals table (ignores duplicate headlines)."""
    init_db()
    conn = get_db_connection()
    try:
        conn.execute(
            """
            INSERT INTO signals (ticker, price, headline, sentiment_score, explanation, timestamp)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (ticker, price, headline, sentiment_score, explanation, timestamp),
        )
        conn.commit()
        return True
    except sqlite3.IntegrityError:
        return False
    except Exception as exc:
        print(f"Error saving signal: {exc}")
        return False
    finally:
        conn.close()


def _extract_cached_option_strategy(intel_json: Optional[str]) -> Optional[Dict[str, Any]]:
    if not intel_json:
        return None
    try:
        intel = json.loads(intel_json)
        opt = intel.get("options_plan")
        if isinstance(opt, dict) and opt.get("type"):
            return opt
    except Exception:
        pass
    return None


def get_all_signals(limit: int = 100) -> List[Dict[str, Any]]:
    """Retrieves latest signals joined with cached stock analysis & real options strategy."""
    init_db()
    limit_val = min(max(int(limit), 1), 300)
    conn = get_db_connection()
    try:
        cursor = conn.execute(
            """
            SELECT s.id, s.ticker, s.price, s.headline, s.sentiment_score, s.explanation, s.timestamp,
                   a.recommendation, a.rsi, a.sma_50, a.sma_200, a.peg_ratio, a.pe_ratio,
                   a.price as last_price, a.intel_json
            FROM signals s
            LEFT JOIN stock_analysis a ON s.ticker = a.ticker
            ORDER BY s.timestamp DESC LIMIT ?
            """,
            (limit_val,),
        )
        results = []
        for row in cursor.fetchall():
            d = dict(row)
            intel_raw = d.pop("intel_json", None)
            cached_opt = _extract_cached_option_strategy(intel_raw)
            d["option_strategy"] = cached_opt or calculate_option_recommendation(
                ticker=d.get("ticker"),
                price=d.get("price"),
                recommendation=d.get("recommendation"),
                sentiment_score=d.get("sentiment_score"),
                ref_date_str=d.get("timestamp"),
            )
            results.append(d)
        return results
    finally:
        conn.close()


def get_stats() -> Dict[str, Any]:
    """Computes financial signal statistics."""
    init_db()
    conn = get_db_connection()
    try:
        total_count, avg_sentiment = conn.execute(
            "SELECT COUNT(*), AVG(sentiment_score) FROM signals"
        ).fetchone()
        cursor = conn.execute(
            "SELECT ticker, COUNT(*), AVG(sentiment_score), AVG(price) FROM signals GROUP BY ticker"
        )
        ticker_breakdown = {
            row[0]: {
                "count": row[1],
                "avg_sentiment": row[2] if row[2] is not None else 0.0,
                "avg_price": row[3] if row[3] is not None else 0.0,
            }
            for row in cursor.fetchall()
        }
        return {
            "total_count": total_count,
            "avg_sentiment": avg_sentiment if avg_sentiment is not None else 0.0,
            "tickers": ticker_breakdown,
        }
    finally:
        conn.close()


def save_politician_trade(trade_data: dict) -> bool:
    """Saves a politician stock trade within the last 60 days."""
    init_db()
    trade_date_str = trade_data.get("transaction_date")
    if trade_date_str:
        try:
            trade_date = datetime.strptime(trade_date_str, "%Y-%m-%d")
            today = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
            if trade_date < today - timedelta(days=60):
                return False
        except Exception:
            pass

    conn = get_db_connection()
    try:
        conn.execute(
            """
            INSERT INTO politician_trades (
                id, filer_name, chamber, party, state, ticker, asset_name,
                transaction_date, filing_date, transaction_type, amount_range,
                amount_low, amount_high, doc_url
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                trade_data.get("id"),
                trade_data.get("filer_name"),
                trade_data.get("chamber"),
                trade_data.get("party"),
                trade_data.get("state"),
                trade_data.get("ticker"),
                trade_data.get("asset_name"),
                trade_data.get("transaction_date"),
                trade_data.get("filing_date"),
                trade_data.get("transaction_type"),
                trade_data.get("amount_range_label"),
                trade_data.get("amount_range_low"),
                trade_data.get("amount_range_high"),
                trade_data.get("doc_url"),
            ),
        )
        conn.commit()
        return True
    except sqlite3.IntegrityError:
        return False
    except Exception as exc:
        print(f"Error saving politician trade: {exc}")
        return False
    finally:
        conn.close()


PROMINENT_PATTERNS = [
    "%Pelosi%", "%Khanna%", "%McCaul%", "%Tuberville%", "%Gottheimer%",
    "%Blumenthal%", "%Shreve%", "%Justice%", "%Rick%Scott%", "%Romney%",
    "%McCormick%", "%Marjorie%Greene%", "%Crenshaw%", "%Whitehouse%",
    "%Mark%Green%", "%Frankel%", "%Rutherford%", "%Susie%Lee%", "%Blumenauer%",
]


def get_recent_politician_trades(
    limit: int = 100,
    ticker: str = None,
    party: str = None,
    tx_type: str = None,
    prominent_only: bool = True,
) -> List[Dict[str, Any]]:
    """Retrieves recent politician trades joined with cached stock analysis."""
    init_db()
    threshold_date_str = (datetime.now() - timedelta(days=60)).strftime("%Y-%m-%d")
    query = """
        SELECT t.id, t.filer_name, t.chamber, t.party, t.state, t.ticker, t.asset_name,
               t.transaction_date, t.filing_date, t.transaction_type, t.amount_range,
               t.amount_low, t.amount_high, t.doc_url,
               a.recommendation, a.price as last_price,
               a.rsi, a.sma_50, a.sma_200, a.peg_ratio, a.pe_ratio, a.intel_json
        FROM politician_trades t
        LEFT JOIN stock_analysis a ON t.ticker = a.ticker
        WHERE t.transaction_date >= ?
    """
    params: List[Any] = [threshold_date_str]

    if prominent_only:
        like_clauses = " AND (" + " OR ".join(["t.filer_name LIKE ?" for _ in PROMINENT_PATTERNS]) + ")"
        query += like_clauses
        params.extend(PROMINENT_PATTERNS)

    if ticker and isinstance(ticker, str) and re.match(r"^[A-Za-z0-9\.\-^=]{1,20}$", ticker):
        query += " AND t.ticker = ?"
        params.append(ticker.upper())
    if party and isinstance(party, str) and party.isalpha() and len(party) == 1:
        query += " AND t.party = ?"
        params.append(party.upper())
    if tx_type and isinstance(tx_type, str) and tx_type in ("Purchase", "Sale", "Exchange"):
        query += " AND t.transaction_type = ?"
        params.append(tx_type)

    query += " ORDER BY transaction_date DESC, filing_date DESC LIMIT ?"
    try:
        limit_val = min(max(int(limit), 1), 500)
    except (ValueError, TypeError):
        limit_val = 100
    params.append(limit_val)

    conn = get_db_connection()
    try:
        cursor = conn.execute(query, params)
        results = []
        for row in cursor.fetchall():
            d = dict(row)
            intel_raw = d.pop("intel_json", None)
            ticker_symbol = d.get("ticker")
            price = d.get("last_price") or 0.0
            if not price or price <= 0:
                row_price = conn.execute(
                    "SELECT price FROM signals WHERE ticker = ? ORDER BY timestamp DESC LIMIT 1",
                    (ticker_symbol,),
                ).fetchone()
                if row_price:
                    price = row_price[0]

            tx_action = d.get("transaction_type") or ""
            overall_rec = d.get("recommendation") or "Hold"
            synthesized_rec = "Hold"
            if "Purchase" in tx_action and overall_rec in ("Strong Buy", "Buy", "Hold"):
                synthesized_rec = "Buy"
            elif "Sale" in tx_action and overall_rec in ("Strong Sell", "Sell", "Hold"):
                synthesized_rec = "Sell"

            cached_opt = _extract_cached_option_strategy(intel_raw)
            if cached_opt and (
                (synthesized_rec == "Buy" and cached_opt.get("type") == "Call")
                or (synthesized_rec == "Sell" and cached_opt.get("type") == "Put")
            ):
                d["option_strategy"] = cached_opt
            else:
                d["option_strategy"] = calculate_option_recommendation(
                    ticker=ticker_symbol,
                    price=price,
                    recommendation=synthesized_rec,
                    sentiment_score=None,
                    ref_date_str=d.get("transaction_date"),
                )
            results.append(d)
        return results
    finally:
        conn.close()


SECTOR_MAP = {
    "AAPL": "Technology", "MSFT": "Technology", "NVDA": "Technology", "AMD": "Technology",
    "AVGO": "Technology", "GOOGL": "Technology", "META": "Technology", "NFLX": "Technology",
    "SMCI": "Technology", "ANET": "Technology",
    "JPM": "Financial Services", "GS": "Financial Services", "V": "Financial Services",
    "MA": "Financial Services", "BAC": "Financial Services", "MS": "Financial Services",
    "MSTR": "Financial Services", "COIN": "Financial Services",
    "TSLA": "Consumer Cyclical", "HD": "Consumer Cyclical", "AMZN": "Consumer Cyclical",
    "WMT": "Consumer Defensive",
    "T": "Communication Services", "VZ": "Communication Services",
    "XOM": "Energy", "CVX": "Energy", "SHEL": "Energy", "BP": "Energy",
    "SMR": "Energy", "OKLO": "Energy", "CEG": "Energy", "VST": "Energy",
    "PH": "Industrials", "GE": "Industrials", "CAT": "Industrials", "HON": "Industrials",
    "VRT": "Industrials",
    "SPG": "Real Estate", "PLD": "Real Estate", "AMT": "Real Estate",
    "MEDP": "Healthcare", "LLY": "Healthcare", "UNH": "Healthcare", "JNJ": "Healthcare",
    "PFE": "Healthcare", "ABBV": "Healthcare", "MRK": "Healthcare",
    "BTC-USD": "Cryptocurrency", "ETH-USD": "Cryptocurrency",
}

PE_BENCHMARKS = {
    "Technology": 30.0,
    "Financial Services": 16.0,
    "Energy": 18.0,
    "Healthcare": 22.0,
    "Industrials": 20.0,
    "Consumer Cyclical": 22.0,
    "Consumer Defensive": 20.0,
    "Communication Services": 22.0,
    "Real Estate": 20.0,
    "Utilities": 18.0,
    "Cryptocurrency": 35.0,
    "Other": 20.0,
}


def get_sector_for_ticker(ticker: str) -> str:
    """Resolves the industry sector for a ticker with fast local cache and yfinance fallback."""
    if not ticker or not isinstance(ticker, str):
        return "Other"
    ticker_upper = ticker.upper().strip()
    if ticker_upper in SECTOR_MAP:
        return SECTOR_MAP[ticker_upper]
    try:
        import yfinance as yf
        sector = yf.Ticker(ticker_upper).info.get("sector")
        if sector:
            for canonical in PE_BENCHMARKS:
                if canonical.split()[0].lower() in sector.lower():
                    return canonical
            return sector
    except Exception:
        pass
    return "Other"


def get_investment_signal(buy_count: int, sell_count: int, avg_sentiment: float) -> str:
    net_buys = buy_count - sell_count
    if net_buys >= 2 and avg_sentiment > 0.1:
        return "Strong Buy"
    if net_buys >= 1 or (net_buys == 0 and avg_sentiment > 0.15):
        return "Buy"
    if net_buys <= -2 and avg_sentiment < -0.1:
        return "Strong Sell"
    if net_buys <= -1 or (net_buys == 0 and avg_sentiment < -0.15):
        return "Sell"
    return "Hold"


def adjust_for_market_holidays(dt: datetime) -> datetime:
    holidays = {
        "2026-01-01", "2026-01-19", "2026-02-16", "2026-04-03", "2026-05-25",
        "2026-06-19", "2026-07-03", "2026-09-07", "2026-11-26", "2026-12-25",
        "2027-01-01", "2027-01-18", "2027-02-15", "2027-03-26", "2027-05-31",
    }
    while dt.strftime("%Y-%m-%d") in holidays or dt.weekday() >= 5:
        dt -= timedelta(days=1)
    return dt


def calculate_option_recommendation(
    ticker: str,
    price: float,
    recommendation: str,
    sentiment_score: float = None,
    ref_date_str: str = None,
) -> dict:
    """Fallback heuristic option strategy used only when a live option chain isn't cached yet."""
    if not ticker or "USD" in ticker.upper() or "-" in ticker or not price or price <= 0:
        return {"type": "N/A", "strike": 0.0, "expiration": "N/A", "premium": 0.0, "amount": 0.0}

    opt_type = "Hold"
    if recommendation in ("Strong Buy", "Buy"):
        opt_type = "Hold" if (sentiment_score is not None and sentiment_score < -0.15) else "Call"
    elif recommendation in ("Strong Sell", "Sell"):
        opt_type = "Hold" if (sentiment_score is not None and sentiment_score > 0.15) else "Put"

    if opt_type == "Hold":
        return {"type": "Hold", "strike": 0.0, "expiration": "N/A", "premium": 0.0, "amount": 0.0}

    if price < 10.0:
        interval = 0.50
    elif price < 50.0:
        interval = 1.00
    elif price < 100.0:
        interval = 2.50
    elif price < 500.0:
        interval = 5.00
    elif price < 1000.0:
        interval = 10.00
    else:
        interval = 50.00

    if opt_type == "Call":
        offset, prem_pct = (1.05, 0.025) if recommendation == "Strong Buy" else (1.03, 0.038)
        strike = round((price * offset) / interval) * interval
        if strike <= price:
            strike += interval
    else:
        offset, prem_pct = (0.95, 0.022) if recommendation == "Strong Sell" else (0.97, 0.035)
        strike = round((price * offset) / interval) * interval
        if strike >= price:
            strike -= interval

    premium = round(price * prem_pct, 2)
    target_dt = datetime.now() + timedelta(days=30)
    days_to_friday = (4 - target_dt.weekday()) % 7
    exp_dt = adjust_for_market_holidays(target_dt + timedelta(days=days_to_friday))
    return {
        "type": opt_type,
        "strike": float(strike),
        "expiration": exp_dt.strftime("%Y-%m-%d 16:00"),
        "premium": premium,
        "amount": round(premium * 100.0, 2),
        "strategy_name": f"Estimated {opt_type} (Refresh for live chain)",
    }


# ---------------------------------------------------------------------------
# Decoupled Dual-Horizon Intelligence Scoring Engine (0-100 ST vs 0-100 LT)
# ---------------------------------------------------------------------------


def _score_to_signal(score_100: float) -> str:
    if score_100 >= 72.0:
        return "Strong Buy"
    if score_100 >= 58.0:
        return "Buy"
    if score_100 <= 28.0:
        return "Strong Sell"
    if score_100 <= 42.0:
        return "Sell"
    return "Hold"


def compute_dual_horizon_intelligence(
    ticker: str,
    sector: str,
    price: float,
    rsi: Optional[float],
    sma_50: Optional[float],
    sma_200: Optional[float],
    pe_ratio: Optional[float],
    peg_ratio: Optional[float],
    earnings: Dict[str, Any],
    sec_intel: Dict[str, Any],
    insiders: Dict[str, Any],
    vol_sector: Dict[str, Any],
    catalysts_summary: Dict[str, Any],
    macro_state: Optional[Dict[str, Any]],
    buy_count: int = 0,
    sell_count: int = 0,
) -> Dict[str, Any]:
    """
    Separates high-volatility short-term trading setups (Days -> Weeks) from
    fundamentally strong long-term compounders (Months -> Years) using decoupled factors,
    Macro Regime Overlay, and Hard Veto Gates.
    """
    macro = macro_state or {"regime": "Risk-On Expansion", "st_multiplier": 1.0, "lt_contrarian_bonus": 0.0}
    macro_regime = macro.get("regime", "Risk-On Expansion")
    st_mult = float(macro.get("st_multiplier", 1.0))
    lt_contrarian = float(macro.get("lt_contrarian_bonus", 0.0))

    # =========================================================================
    # 1. SHORT-TERM CATALYST & MOMENTUM SCORE (0-100, neutral = 50)
    # =========================================================================
    st_score = 50.0
    st_drivers: List[str] = []
    event_risk_flags: List[str] = []

    # 1a. Decayed High-Materiality Catalysts (weight up to +/-18 pts)
    st_cat = float(catalysts_summary.get("st_catalyst_sentiment", 0.0))
    if abs(st_cat) >= 0.12:
        delta = st_cat * 18.0
        st_score += delta
        st_drivers.append(f"Filtered catalyst score {st_cat:+.2f} ({catalysts_summary.get('catalyst_count', 0)} events).")

    # 1b. Post-Earnings Announcement Drift (PEAD) & Earnings Proximity Guard (up to +/-14 pts)
    last_surp = earnings.get("last_eps_surprise_pct")
    days_since = earnings.get("days_since_earnings")
    rev_delta = earnings.get("rev_growth_delta_pp")
    if last_surp is not None and days_since is not None and days_since <= 25:
        if last_surp >= 5.0 and (rev_delta is None or rev_delta >= 0):
            st_score += 12.0
            st_drivers.append(f"Fresh earnings beat ({last_surp:+.1f}% EPS surprise {days_since}d ago) drives PEAD momentum.")
        elif last_surp <= -5.0:
            st_score -= 14.0
            st_drivers.append(f"Recent earnings miss ({last_surp:+.1f}% EPS surprise {days_since}d ago) weighs on near-term price.")

    days_to_earn = earnings.get("days_to_earnings")
    if days_to_earn is not None and 0 <= days_to_earn <= 5:
        event_risk_flags.append(f"EARNINGS_IN_{days_to_earn}D")

    # 1c. 30-Day Analyst Revision Velocity (up to +/-10 pts)
    rev_breadth = float(earnings.get("revision_breadth_30d") or 0.0)
    up30 = int(earnings.get("rev_up_30d") or 0)
    dn30 = int(earnings.get("rev_down_30d") or 0)
    if (up30 + dn30) >= 2:
        st_score += rev_breadth * 10.0
        if rev_breadth >= 0.4:
            st_drivers.append(f"Upward analyst EPS revisions ({up30} up vs {dn30} down in 30d).")
        elif rev_breadth <= -0.4:
            st_drivers.append(f"Downward analyst EPS revisions ({dn30} down vs {up30} up in 30d).")

    # 1d. Sector Relative Strength & RVOL Confirmation (up to +/-12 pts)
    abn_5d = vol_sector.get("abnormal_ret_5d_pct")
    rvol = vol_sector.get("rvol_20d")
    sec_etf = vol_sector.get("sector_etf", "SPY")
    if abn_5d is not None:
        if abn_5d >= 2.5:
            st_score += 7.0
            if rvol and rvol >= 1.4:
                st_score += 4.0
                st_drivers.append(f"Outperforming {sec_etf} by +{abn_5d:.1f}% (5d) on {rvol:.1f}x relative volume.")
        elif abn_5d <= -2.5:
            st_score -= 7.0
            if rvol and rvol >= 1.4:
                st_score -= 4.0
                st_drivers.append(f"Lagging {sec_etf} by {abn_5d:.1f}% (5d) on heavy {rvol:.1f}x selling volume.")

    # 1e. Chart Structure: Stacked Uptrend (>50 & >200 SMA), HH/HL, Support/Resistance & 1.5x Volume Breakout
    stacked_uptrend = bool(price and sma_50 and sma_200 and price > sma_50 > sma_200)
    hh_hl = bool(vol_sector.get("hh_hl_uptrend"))
    breakout_ok = bool(vol_sector.get("breakout_confirmed"))
    false_bo = bool(vol_sector.get("false_breakout_warning"))
    under_res = bool(vol_sector.get("under_resistance"))
    near_sup = bool(vol_sector.get("near_support"))
    sup_break = bool(vol_sector.get("support_breakdown"))
    sup_lvl = vol_sector.get("support_level")
    res_lvl = vol_sector.get("resistance_level")

    if stacked_uptrend:
        st_score += 6.0
        if hh_hl:
            st_score += 4.0
            st_drivers.append("Clean uptrend (Price > 50 > 200 SMA with Higher Highs / Higher Lows).")
    elif price and sma_50:
        st_score += 4.0 if price > sma_50 else -5.0

    # Breakout & Support/Resistance Rules (Rule 3 & Rule 5)
    if breakout_ok and macro_regime == "Risk-On Expansion":
        st_score += 10.0
        st_drivers.append(f"Confirmed resistance breakout above ${res_lvl} on heavy {rvol:.1f}x volume (>=1.5x) in rising market.")
    elif breakout_ok:
        st_score += 6.0
        st_drivers.append(f"Volume-confirmed breakout above ${res_lvl} ({rvol:.1f}x RVOL).")
    elif false_bo:
        st_score -= 5.0
        event_risk_flags.append("LOW_VOL_BREAKOUT_TRAP")
        st_drivers.append(f"Breakout above ${res_lvl} lacks 1.5x volume confirmation (false breakout risk).")
    elif under_res:
        st_score -= 6.0
        event_risk_flags.append("UNDER_RESISTANCE_CEILING")
        st_drivers.append(f"Trading right under resistance ceiling (${res_lvl}) — avoid chasing.")
    elif near_sup and not sup_break:
        st_score += 5.0
        st_drivers.append(f"Pulling back near chart support floor (${sup_lvl}).")

    if sup_break:
        st_score -= 10.0
        event_risk_flags.append("SUPPORT_BREAKDOWN")
        st_drivers.insert(0, f"SELL WARNING: Price broke below key chart support (${sup_lvl}).")

    if rsi is not None:
        recent_crash = last_surp is not None and last_surp <= -5.0 and (days_since or 99) <= 25
        if rsi < 32 and not recent_crash and not sup_break:
            st_score += 5.0
            st_drivers.append(f"Oversold RSI ({rsi:.1f}) near floor without earnings breakdown.")
        elif rsi > 76:
            st_score -= 5.0
            st_drivers.append(f"Stretched RSI ({rsi:.1f}) raises near-term pullback risk.")

    # 1f. Insider Cluster Buying & Short Squeeze Flag
    if insiders.get("cluster_buying_flag"):
        st_score += 7.0
        st_drivers.append(insiders["label"] + " signals C-suite conviction.")
    elif (buy_count - sell_count) >= 2:
        st_score += 3.0

    spf = vol_sector.get("short_pct_of_float")
    if spf is not None and spf >= 15.0:
        event_risk_flags.append(f"HIGH_SHORT_INTEREST_{spf:.0f}%")

    # Macro Regime Overlay on Short-Term conviction
    if macro_regime == "Rate / Inflation Shock" and sector in ("Technology", "Real Estate", "Consumer Cyclical"):
        st_score -= 6.0
        event_risk_flags.append("MACRO_RATE_HEADWIND")
    elif macro_regime in ("Panic & Capitulation", "Elevated Stress / Risk-Off"):
        event_risk_flags.append("MACRO_VOLATILITY_ELEVATED")
        # Compress bullish conviction toward neutral in stressed regimes
        if st_score > 50.0:
            st_score = 50.0 + (st_score - 50.0) * st_mult

    if sec_intel.get("has_restatement_veto"):
        st_score = min(st_score, 25.0)
        event_risk_flags.append("SEC_8K_RESTATEMENT_VETO")
        st_drivers.insert(0, "CRITICAL: SEC Form 8-K Item 4.02 accounting non-reliance/restatement disclosed.")

    st_score = round(max(0.0, min(100.0, st_score)), 1)
    st_signal = _score_to_signal(st_score)

    # =========================================================================
    # 2. LONG-TERM FUNDAMENTAL COMPOUNDER SCORE (0-100, neutral = 50)
    # =========================================================================
    lt_score = 50.0
    lt_drivers: List[str] = []
    lt_veto_flags: List[str] = []

    # 2a. 4-Quarter Earnings Beat Consistency (up to +/-14 pts)
    q_checked = int(earnings.get("eps_quarters_checked") or 0)
    q_beats = int(earnings.get("eps_beat_count_4q") or 0)
    if q_checked >= 3:
        beat_rate = q_beats / q_checked
        if beat_rate >= 0.75:
            lt_score += 12.0
            lt_drivers.append(f"Consistent execution: beat EPS estimates in {q_beats}/{q_checked} recent quarters.")
        elif beat_rate <= 0.25:
            lt_score -= 12.0
            lt_drivers.append(f"Weak execution: missed EPS in {q_checked - q_beats}/{q_checked} recent quarters.")

    # 2b. Actual Revenue Growth (10-20%+ target) & Growth Expectation Beat (up to +/-14 pts)
    act_rev = earnings.get("actual_rev_yoy_pct")
    exp_rev = earnings.get("expected_rev_yoy_pct")
    if act_rev is not None:
        if act_rev >= 15.0:
            lt_score += 10.0
            lt_drivers.append(f"Strong YoY revenue growth of {act_rev:+.1f}% (exceeds 10–20% compounder bar).")
        elif act_rev >= 10.0:
            lt_score += 7.0
            lt_drivers.append(f"Healthy YoY revenue growth of {act_rev:+.1f}%.")
        elif act_rev >= 5.0:
            lt_score += 3.0
        elif act_rev < 0.0:
            lt_score -= 10.0
            lt_drivers.append(f"Contracting revenue ({act_rev:+.1f}% YoY).")
    if rev_delta is not None:
        if rev_delta >= 2.0:
            lt_score += 4.0
            lt_drivers.append(f"Actual revenue growth beat consensus expectation by +{rev_delta:.1f}pp.")
        elif rev_delta <= -3.0:
            lt_score -= 4.0

    # 2c. Valuation vs Growth: Exact PEG <= 1.0 cheap / > 2.0 expensive + Forward P/E vs Sector (up to +/-16 pts)
    effective_peg = earnings.get("computed_peg") or peg_ratio
    if effective_peg is not None and effective_peg > 0:
        if effective_peg <= 1.05:
            lt_score += 12.0
            lt_drivers.append(f"Fair/cheap growth valuation (PEG {effective_peg:.2f} <= 1.0 target).")
        elif effective_peg <= 1.50:
            lt_score += 5.0
        elif effective_peg > 2.0:
            lt_score -= 10.0
            lt_drivers.append(f"Expensive relative to growth (PEG {effective_peg:.2f} > 2.0).")

    # Prioritize Forward P/E over Trailing P/E for peer comparison
    fwd_pe = earnings.get("forward_pe") or pe_ratio
    trl_pe = earnings.get("trailing_pe")
    benchmark_pe = PE_BENCHMARKS.get(sector, 20.0)
    if fwd_pe is not None and fwd_pe > 0:
        if fwd_pe < benchmark_pe * 0.80:
            lt_score += 6.0
            lt_drivers.append(f"Forward P/E ({fwd_pe:.1f}x) trades at discount to {sector} peers ({benchmark_pe:.0f}x).")
        elif fwd_pe > benchmark_pe * 1.55:
            lt_score -= 7.0
            lt_drivers.append(f"Forward P/E ({fwd_pe:.1f}x) is extended vs {sector} peers ({benchmark_pe:.0f}x).")
        if trl_pe and trl_pe > 0 and fwd_pe < trl_pe * 0.85:
            lt_score += 3.0  # Earnings growth compressing forward multiple

    # 2d. Cash Flow Yield (4–5%+ target), Expanding Margins & Balance Sheet Health (up to +/-16 pts)
    fcf_yield = earnings.get("fcf_yield_pct")
    fcf_margin = earnings.get("fcf_margin_pct")
    op_margin_delta = earnings.get("op_margin_yoy_delta_pp")
    if fcf_yield is not None:
        if fcf_yield >= 4.0:
            lt_score += 8.0
            lt_drivers.append(f"Strong Free Cash Flow Yield of {fcf_yield:.1f}% (>=4% target).")
        elif fcf_yield >= 2.0:
            lt_score += 3.0
        elif fcf_yield < 0.0:
            lt_score -= 8.0
            lt_drivers.append(f"Negative Free Cash Flow Yield ({fcf_yield:.1f}%) increases dilution risk.")
    elif fcf_margin is not None:
        if fcf_margin >= 15.0:
            lt_score += 6.0
        elif fcf_margin < -5.0:
            lt_score -= 7.0

    if op_margin_delta is not None:
        if op_margin_delta >= 1.0:
            lt_score += 5.0
            lt_drivers.append(f"Expanding operating margins (+{op_margin_delta:.1f}pp YoY).")
        elif op_margin_delta <= -2.0:
            lt_score -= 5.0
            lt_drivers.append(f"Compressing operating margins ({op_margin_delta:.1f}pp YoY).")

    nd_ebitda = earnings.get("net_debt_to_ebitda")
    if nd_ebitda is not None:
        if nd_ebitda < 1.0:
            lt_score += 4.0
        elif nd_ebitda > 4.0:
            lt_score -= 6.0
            lt_drivers.append(f"Elevated leverage (Net Debt/EBITDA {nd_ebitda:.1f}x).")

    # Growth Deceleration Sell Trigger
    if earnings.get("growth_decelerating"):
        lt_score -= 7.0
        lt_veto_flags.append("GROWTH_DECELERATING")
        lt_drivers.append("SELL/CAUTION: Business revenue growth is decelerating.")

    # Long-Term Pullback-to-Support Entry Bonus (Rule 5: Strong growth + fair PEG + pullback to support)
    if near_sup and lt_score >= 60.0 and not sup_break:
        lt_score += 4.0
        lt_drivers.append(f"Ideal long-term entry: pulling back near chart support (${sup_lvl}).")

    # 2e. Structural Trend, Insiders & Structural Catalysts (up to +/-12 pts)
    if sma_50 and sma_200:
        lt_score += 4.0 if sma_50 > sma_200 else -4.0

    lt_cat = float(catalysts_summary.get("lt_catalyst_sentiment", 0.0))
    if abs(lt_cat) >= 0.15:
        lt_score += lt_cat * 8.0

    if insiders.get("cluster_buying_flag"):
        lt_score += 6.0
        lt_drivers.append("Long-term conviction reinforced by C-suite open-market cluster buying.")
    elif insiders.get("open_market_buys_90d", 0) > insiders.get("open_market_sells_90d", 0):
        lt_score += 3.0

    # Contrarian panic bonus ONLY for fundamentally sound companies (lt_score >= 60)
    if lt_contrarian > 0 and lt_score >= 60.0 and sma_200 and price < sma_200:
        lt_score += lt_contrarian
        lt_drivers.append("Macro panic discount on a fundamentally strong compounder.")

    # Hard Long-Term Veto Gates
    if sec_intel.get("has_restatement_veto") or catalysts_summary.get("has_governance_veto"):
        lt_veto_flags.append("GOVERNANCE_OR_RESTATEMENT_VETO")
        lt_score = min(lt_score, 30.0)
        lt_drivers.insert(0, "VETO: Accounting restatement or severe governance event detected.")
    if sec_intel.get("has_leadership_change_8k"):
        lt_veto_flags.append("SEC_8K_LEADERSHIP_CHANGE")
        lt_drivers.append("SEC Form 8-K Item 5.02 leadership change disclosed — monitor strategic continuity.")

    lt_score = round(max(0.0, min(100.0, lt_score)), 1)
    lt_signal = _score_to_signal(lt_score)

    # =========================================================================
    # 3. QUADRANT CLASSIFICATION (Explicit Separation of ST vs LT)
    # =========================================================================
    if st_score >= 62.0 and lt_score >= 62.0:
        quadrant = "Aligned Leader"
    elif st_score >= 62.0 and lt_score < 50.0:
        quadrant = "Tactical Trade Only"
    elif st_score < 48.0 and lt_score >= 62.0:
        quadrant = "Contrarian Accumulation"
    elif st_score <= 42.0 and lt_score <= 45.0:
        quadrant = "Structural Avoid"
    else:
        quadrant = "Balanced Watch"

    # Explicit Actionable Buy/Sell Trigger Summary (Rule 5)
    buy_lt_trigger = (
        lt_score >= 62.0
        and (effective_peg is None or effective_peg <= 1.5)
        and (near_sup or (sma_200 is not None and price <= sma_200 * 1.05))
        and not lt_veto_flags
    )
    buy_st_trigger = (
        st_score >= 62.0
        and breakout_ok
        and macro_regime == "Risk-On Expansion"
        and not sup_break
    )
    sell_triggers: List[str] = []
    if earnings.get("growth_decelerating"):
        sell_triggers.append("Business growth slowing / contracting")
    if (effective_peg is not None and effective_peg > 2.2) or (fwd_pe is not None and fwd_pe > benchmark_pe * 1.65):
        sell_triggers.append("Valuation extreme relative to growth/peers")
    if sup_break:
        sell_triggers.append(f"Price broke below chart support (${sup_lvl})")
    if sec_intel.get("has_restatement_veto"):
        sell_triggers.append("SEC 8-K Item 4.02 accounting restatement veto")

    # Overall synthesis signal
    combined = 0.45 * st_score + 0.55 * lt_score
    overall_signal = _score_to_signal(combined)

    return {
        "quadrant": quadrant,
        "overall_signal": overall_signal,
        "macro_regime": macro_regime,
        "short_term_score": st_score,
        "short_term_signal": st_signal,
        "short_term_reason": " ".join(st_drivers[:3]) or "Short-term catalysts, volume, and momentum are balanced.",
        "long_term_score": lt_score,
        "long_term_signal": lt_signal,
        "long_term_reason": " ".join(lt_drivers[:3]) or "Fundamentals and valuation are in equilibrium.",
        "buy_long_term_trigger": buy_lt_trigger,
        "buy_short_term_trigger": buy_st_trigger,
        "sell_triggers": sell_triggers,
        "event_risk_flags": event_risk_flags,
        "lt_veto_flags": lt_veto_flags,
        "earnings": earnings,
        "insiders": insiders,
        "vol_sector": vol_sector,
        "sec_summary": {
            "recent_8k_count": len(sec_intel.get("filings_8k", [])),
            "recent_form4_count": sec_intel.get("recent_form4_count", 0),
            "has_restatement_veto": sec_intel.get("has_restatement_veto", False),
            "has_leadership_change_8k": sec_intel.get("has_leadership_change_8k", False),
        },
        "leadership_alerts": catalysts_summary.get("leadership_alerts", []),
        "guidance_direction": catalysts_summary.get("guidance_direction"),
    }


def calculate_long_short_signals(d: dict) -> dict:
    """
    Backward-compatible enrichment function. If rich `intel_json` was already computed
    by the Dual-Horizon Engine, hydrates directly from it; otherwise falls back cleanly.
    """
    intel_raw = d.get("intel_json")
    if isinstance(intel_raw, str) and intel_raw:
        try:
            intel = json.loads(intel_raw)
            d["quadrant"] = intel.get("quadrant", "Balanced Watch")
            d["macro_regime"] = intel.get("macro_regime", "Risk-On Expansion")
            d["short_term_score"] = intel.get("short_term_score", 50.0)
            d["short_term_signal"] = intel.get("short_term_signal", "Hold")
            d["short_term_reason"] = intel.get("short_term_reason", "Indicators are neutral.")
            d["long_term_score"] = intel.get("long_term_score", 50.0)
            d["long_term_signal"] = intel.get("long_term_signal", "Hold")
            d["long_term_reason"] = intel.get("long_term_reason", "Fundamentals are balanced.")
            d["event_risk_flags"] = intel.get("event_risk_flags", [])
            d["lt_veto_flags"] = intel.get("lt_veto_flags", [])
            d["earnings"] = intel.get("earnings", {})
            d["insiders"] = intel.get("insiders", {})
            d["vol_sector"] = intel.get("vol_sector", {})
            d["sec_summary"] = intel.get("sec_summary", {})
            d["leadership_alerts"] = intel.get("leadership_alerts", [])
            d["guidance_direction"] = intel.get("guidance_direction")
            d["buy_long_term_trigger"] = intel.get("buy_long_term_trigger", False)
            d["buy_short_term_trigger"] = intel.get("buy_short_term_trigger", False)
            d["sell_triggers"] = intel.get("sell_triggers", [])
            if intel.get("options_plan"):
                d["option_strategy"] = intel["options_plan"]
            return d
        except Exception:
            pass

    # Fallback heuristic scaled to 0-100 if intel_json is absent
    price = d.get("last_price") or d.get("price") or 0.0
    rsi = d.get("rsi")
    sma_50 = d.get("sma_50")
    sma_200 = d.get("sma_200")
    peg_ratio = d.get("peg_ratio")
    pe_ratio = d.get("pe_ratio")
    buy_count = d.get("buy_count") or 0
    sell_count = d.get("sell_count") or 0
    avg_sentiment = d.get("avg_news_sentiment") or 0.0

    st = 50.0
    if rsi is not None:
        st += 12.0 if rsi < 35 else (-10.0 if rsi > 70 else 0.0)
    st += avg_sentiment * 15.0
    if price and sma_50:
        st += 6.0 if price > sma_50 else -6.0
    st += max(-8.0, min(8.0, (buy_count - sell_count) * 4.0))
    st = round(max(0.0, min(100.0, st)), 1)

    lt = 50.0
    if peg_ratio is not None and peg_ratio > 0:
        lt += 14.0 if peg_ratio < 1.1 else (-10.0 if peg_ratio > 2.2 else 4.0)
    if sma_50 and sma_200:
        lt += 6.0 if sma_50 > sma_200 else -6.0
    if pe_ratio and pe_ratio > 0:
        bench = PE_BENCHMARKS.get(d.get("sector", "Other"), 20.0)
        lt += 8.0 if pe_ratio < bench * 0.8 else (-8.0 if pe_ratio > bench * 1.5 else 0.0)
    lt = round(max(0.0, min(100.0, lt)), 1)

    d["short_term_score"] = st
    d["short_term_signal"] = _score_to_signal(st)
    d["short_term_reason"] = "Computed from technical momentum and filtered sentiment."
    d["long_term_score"] = lt
    d["long_term_signal"] = _score_to_signal(lt)
    d["long_term_reason"] = "Computed from valuation ratios and structural trend."
    d["quadrant"] = (
        "Aligned Leader" if st >= 62 and lt >= 62
        else "Tactical Trade Only" if st >= 62 and lt < 50
        else "Contrarian Accumulation" if st < 48 and lt >= 62
        else "Structural Avoid" if st <= 42 and lt <= 45
        else "Balanced Watch"
    )
    return d


def get_opportunities_ranked(horizon: str = "all", limit: int = 30) -> Dict[str, Any]:
    """
    Returns all analyzed stocks ranked cleanly into Short-Term Trades, Long-Term Compounders,
    Aligned Leaders, and Contrarian Pullbacks for the Dual-Horizon Desk.
    """
    init_db()
    limit_val = min(max(int(limit), 1), 100)
    conn = get_db_connection()
    try:
        rows = conn.execute(
            """
            SELECT ticker, price, rsi, sma_50, sma_200, peg_ratio, pe_ratio, recommendation, last_updated, intel_json
            FROM stock_analysis
            WHERE price > 0
            ORDER BY last_updated DESC
            LIMIT 120
            """
        ).fetchall()
    finally:
        conn.close()

    items: List[Dict[str, Any]] = []
    for row in rows:
        d = dict(row)
        d["last_price"] = d["price"]
        d["signal"] = d["recommendation"]
        d["sector"] = get_sector_for_ticker(d["ticker"])
        d = calculate_long_short_signals(d)
        d.pop("intel_json", None)
        if not d.get("option_strategy"):
            d["option_strategy"] = calculate_option_recommendation(
                ticker=d["ticker"], price=d["price"], recommendation=d["short_term_signal"]
            )
        items.append(d)

    short_term = sorted(items, key=lambda x: x.get("short_term_score", 0), reverse=True)[:limit_val]
    long_term = sorted(items, key=lambda x: x.get("long_term_score", 0), reverse=True)[:limit_val]
    aligned = [x for x in items if x.get("quadrant") == "Aligned Leader"]
    aligned.sort(key=lambda x: (x.get("short_term_score", 0) + x.get("long_term_score", 0)), reverse=True)
    contrarian = [x for x in items if x.get("quadrant") == "Contrarian Accumulation"]
    contrarian.sort(key=lambda x: x.get("long_term_score", 0), reverse=True)
    tactical = [x for x in items if x.get("quadrant") == "Tactical Trade Only"]
    tactical.sort(key=lambda x: x.get("short_term_score", 0), reverse=True)

    if horizon == "short_term":
        return {"short_term": short_term, "total_tracked": len(items)}
    if horizon == "long_term":
        return {"long_term": long_term, "total_tracked": len(items)}

    return {
        "short_term": short_term,
        "long_term": long_term,
        "aligned_leaders": aligned[:limit_val],
        "contrarian_accumulation": contrarian[:limit_val],
        "tactical_trades": tactical[:limit_val],
        "total_tracked": len(items),
    }


def get_top_politician_stocks(limit: int = 10, prominent_only: bool = True) -> List[Dict[str, Any]]:
    """Retrieves top stocks bought by politicians enriched with Dual-Horizon signals."""
    init_db()
    try:
        limit_val = min(max(int(limit), 1), 100)
    except (ValueError, TypeError):
        limit_val = 10

    threshold_date_str = (datetime.now() - timedelta(days=60)).strftime("%Y-%m-%d")
    query = """
        SELECT t.ticker, COUNT(t.id) as trade_count,
               SUM(CASE WHEN t.transaction_type = 'Purchase' THEN 1 ELSE 0 END) as buy_count,
               SUM(CASE WHEN t.transaction_type LIKE 'Sale%' THEN 1 ELSE 0 END) as sell_count,
               AVG(t.amount_low) as avg_amount_low,
               AVG(t.amount_high) as avg_amount_high,
               IFNULL(s.avg_sentiment, 0.0) as avg_news_sentiment,
               IFNULL(a.price, IFNULL(s.last_price, 0.0)) as last_price,
               a.rsi, a.sma_50, a.sma_200, a.peg_ratio, a.pe_ratio,
               a.recommendation as calculated_recommendation, a.intel_json
        FROM politician_trades t
        LEFT JOIN (
            SELECT ticker, AVG(sentiment_score) as avg_sentiment, AVG(price) as last_price
            FROM signals
            GROUP BY ticker
        ) s ON t.ticker = s.ticker
        LEFT JOIN stock_analysis a ON t.ticker = a.ticker
        WHERE t.ticker IS NOT NULL AND t.ticker != '' AND t.transaction_date >= ?
    """
    params: List[Any] = [threshold_date_str]
    if prominent_only:
        like_clauses = " AND (" + " OR ".join(["t.filer_name LIKE ?" for _ in PROMINENT_PATTERNS]) + ")"
        query += like_clauses
        params.extend(PROMINENT_PATTERNS)

    query += " GROUP BY t.ticker ORDER BY buy_count DESC, trade_count DESC LIMIT ?"
    params.append(limit_val)

    conn = get_db_connection()
    try:
        cursor = conn.execute(query, params)
        res = []
        for row in cursor.fetchall():
            d = dict(row)
            ticker = d["ticker"]
            d["sector"] = get_sector_for_ticker(ticker)
            d["signal"] = d.get("calculated_recommendation") or get_investment_signal(
                d["buy_count"], d["sell_count"], d["avg_news_sentiment"]
            )
            d = calculate_long_short_signals(d)
            d.pop("intel_json", None)
            if not d.get("option_strategy"):
                d["option_strategy"] = calculate_option_recommendation(
                    ticker=ticker,
                    price=d.get("last_price") or 0.0,
                    recommendation=d["signal"],
                    sentiment_score=d.get("avg_news_sentiment"),
                    ref_date_str=None,
                )
            res.append(d)
        return res
    finally:
        conn.close()


def get_active_politician_tickers(limit: int = 10) -> List[str]:
    """Retrieves tickers actively bought by politicians recently."""
    init_db()
    try:
        limit_val = min(max(int(limit), 1), 50)
    except (ValueError, TypeError):
        limit_val = 10

    threshold_date_str = (datetime.now() - timedelta(days=60)).strftime("%Y-%m-%d")
    conn = get_db_connection()
    try:
        cursor = conn.execute(
            """
            SELECT ticker
            FROM politician_trades
            WHERE ticker IS NOT NULL AND ticker != '' AND transaction_type = 'Purchase' AND transaction_date >= ?
            GROUP BY ticker
            ORDER BY COUNT(*) DESC
            LIMIT ?
            """,
            (threshold_date_str, limit_val),
        )
        return [row["ticker"] for row in cursor.fetchall()]
    finally:
        conn.close()
