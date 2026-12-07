from collections.abc import Callable
from datetime import datetime, timedelta, timezone
import sys
import threading
from uuid import uuid4

from sqlalchemy import func, or_, select

from app.core.config import settings
from app.core.database import SessionLocal
from app.models.market_bar_daily import MarketBarDaily
from app.models.market_quote_cache import MarketQuoteCache
from app.models.market_symbol import MarketSymbol
from app.scripts.run_controls import app_control_results, persist_results
from app.services.control_evidence import backfill_missing_file_evidence
from app.services.exchange_calendar import expected_session_dates
from app.services.featured_market import INDEX_SYMBOLS, SECTOR_SYMBOLS
from app.services.market_cache_service import (
    latest_entitled_session, massive_key_is_set, refresh_quote_cache, refresh_scheduled_massive_quotes,
)
from app.services.market_history import _quote_census
from app.services.massive_ingestion import ingest_one_day, nyse_calendar_today
from app.services.research_valuation import refresh_wanted_references
from app.services.aml_cases import run_live_aml
from app.services.research_briefs import build_daily_briefs
from app.services.research_worker import process_pending_research_jobs
from app.services.forecast_worker import process_pending_forecast_jobs
from app.services.scheduler_lock import acquire_scheduler, release_scheduler
from app.services.surveillance_cases import run_live_surveillance
from app.services.yahoo_history import refresh_yahoo_history


def _log(message: str) -> None:
    print(f"scheduled-job {message}", file=sys.stderr, flush=True)


def _refresh_massive_market_caches(db) -> dict:
    today = nyse_calendar_today()
    target = latest_entitled_session(today)
    sessions = expected_session_dates(target - timedelta(days=7), target)
    active = select(MarketSymbol.symbol).where(MarketSymbol.is_active.is_(True), MarketSymbol.is_test.is_(False))
    stocks = active.where(MarketSymbol.is_etf.is_(False))
    proxies = [item["symbol"] for item in INDEX_SYMBOLS + SECTOR_SYMBOLS]
    symbols = list(db.scalars(active.where(MarketSymbol.is_etf.is_(False) | MarketSymbol.symbol.in_(proxies))))
    stored = set(db.scalars(select(MarketBarDaily.session_date).where(
        MarketBarDaily.session_date.in_(sessions), MarketBarDaily.provider == "massive",
        MarketBarDaily.adjustment_type == "split_adjusted",
        MarketBarDaily.quality_status.in_(("valid", "flagged")), MarketBarDaily.symbol.in_(stocks),
    ).distinct()))
    db.rollback()

    try:
        quotes = refresh_scheduled_massive_quotes(db, target)
    except Exception as exc:
        db.rollback()
        quotes = {"error": type(exc).__name__}

    history = {"sessions_written": 0, "rows_written": 0, "unavailable_sessions": [], "errors": {}}
    for day in sessions:
        if day in stored or not symbols:
            continue
        try:
            result = ingest_one_day(db, day, symbols, settings.massive_api_key.strip(),
                                    today=today, adjustment_type="split_adjusted")
            db.commit()
            written = result["written_valid"] + result["written_flagged"]
            history["rows_written"] += written
            if written:
                history["sessions_written"] += 1
            else:
                history["unavailable_sessions"].append(day.isoformat())
        except Exception as exc:
            db.rollback()
            history["errors"][day.isoformat()] = type(exc).__name__

    yahoo_quote = select(MarketQuoteCache.symbol).where(
        MarketQuoteCache.symbol == MarketSymbol.symbol, MarketQuoteCache.source == "yahoo",
    ).exists()
    yahoo_history = select(MarketBarDaily.symbol).where(
        MarketBarDaily.symbol == MarketSymbol.symbol, MarketBarDaily.provider == "yahoo",
        MarketBarDaily.adjustment_type == "split_adjusted",
    ).exists()
    current_massive_history = select(MarketBarDaily.symbol).where(
        MarketBarDaily.symbol == MarketSymbol.symbol, MarketBarDaily.provider == "massive",
        MarketBarDaily.adjustment_type == "split_adjusted", MarketBarDaily.session_date == target,
        MarketBarDaily.quality_status.in_(("valid", "flagged")),
    ).exists()
    yahoo_symbols = list(db.scalars(stocks.where(or_(yahoo_quote, yahoo_history & ~current_massive_history))))
    yahoo = {}
    if yahoo_symbols:
        try:
            result = refresh_yahoo_history(db, symbols=yahoo_symbols, today=today, refresh_quotes=True)
            yahoo = {**result, "errors": result["errors"][:5], "error_count": len(result["errors"])}
        except Exception as exc:
            db.rollback()
            yahoo = {"error": type(exc).__name__}

    census = _quote_census(db, datetime.now(timezone.utc).replace(tzinfo=None))
    chart_symbols = db.scalar(select(func.count(func.distinct(MarketBarDaily.symbol))).where(
        MarketBarDaily.symbol.in_(stocks), MarketBarDaily.session_date == target,
        MarketBarDaily.provider.in_(("massive", "yahoo")), MarketBarDaily.adjustment_type == "split_adjusted",
        MarketBarDaily.quality_status.in_(("valid", "flagged")),
    ))
    behind_target = db.scalar(select(func.count()).select_from(MarketQuoteCache).where(
        MarketQuoteCache.symbol.in_(stocks), MarketQuoteCache.price > 0,
        MarketQuoteCache.quote_at < datetime.combine(target, datetime.min.time()),
    ))
    coverage = {
        "target_session": target.isoformat(),
        "eligible_stocks": census["eligible_symbol_count"],
        "missing_quotes": census["missing_cache_rows"],
        "invalid_quotes": census["invalid_quote_rows"],
        "stale_quotes": census["status_counts"]["stale"],
        "quotes_behind_target": behind_target,
        "missing_daily_bars": census["eligible_symbol_count"] - chart_symbols,
    }
    return {"quotes": quotes, "history": history, "yahoo": yahoo, "coverage": coverage}


def refresh_market_caches(db) -> dict:
    summary = {}
    if settings.market_quote_source == "massive" and massive_key_is_set() and settings.scheduled_market_daily_limit:
        return _refresh_massive_market_caches(db)
    if not massive_key_is_set() and settings.scheduled_market_daily_limit:
        yahoo_quotes = settings.market_quote_source in {"massive", "eod"}
        history = refresh_yahoo_history(db, refresh_quotes=yahoo_quotes)
        # Keep scheduler logs bounded when a provider fails across the universe.
        summary["history"] = {**history, "errors": history["errors"][:5], "error_count": len(history["errors"])}
        if yahoo_quotes and history["rate_limited"]:
            return summary
    for tier, limit in (("hot", settings.scheduled_market_hot_limit), ("daily", settings.scheduled_market_daily_limit)):
        remaining = limit
        requested = 0
        refreshed = 0
        error_count = 0
        source = settings.market_quote_source
        # One grouped-daily call covers the tier when Massive is configured.
        # A missing key uses the Yahoo path, in batches of 50, and says so.
        one_batch = source == "massive" and massive_key_is_set()
        reported_source = source
        fallback_reason = None
        while remaining > 0:
            batch = remaining if one_batch else min(50, remaining)
            result = refresh_quote_cache(db, tier, batch, source=source)
            requested += result["requested"]
            refreshed += result["refreshed"]
            error_count += len(result["errors"])
            reported_source = result.get("source", source)
            if result.get("fallback_reason"):
                fallback_reason = result["fallback_reason"]
            if result["requested"] == 0 or result["refreshed"] == 0:
                break
            remaining -= result["requested"]
        summary[tier] = {
            "requested": requested,
            "refreshed": refreshed,
            "error_count": error_count,
            "source": reported_source,
        }
        if fallback_reason:
            summary[tier]["fallback_reason"] = fallback_reason
    return summary


def run_app_controls(db) -> list[dict]:
    return persist_results(db, app_control_results(db))


def run_scheduled_cycle() -> None:
    owner = f"{uuid4().hex}"
    with SessionLocal() as db:
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        stale_before = now - timedelta(hours=settings.scheduled_job_interval_hours)
        if not acquire_scheduler(db, owner, now, stale_before):
            _log("cycle skipped; another process holds the scheduler")
            return
        try:
            _run_scheduled_steps(db)
        finally:
            release_scheduler(db, owner)


def _run_scheduled_steps(db) -> None:
    try:
        refresh = refresh_market_caches(db)
    except Exception as exc:
        db.rollback()
        refresh = {"error": exc.__class__.__name__}
        _log(f"market refresh failed: {exc.__class__.__name__}")
    try:
        references = refresh_wanted_references(db)
    except Exception as exc:
        db.rollback()
        references = {"error": exc.__class__.__name__}
        _log(f"reference refresh failed: {exc.__class__.__name__}")
    try:
        results = run_app_controls(db)
    except Exception as exc:
        db.rollback()
        results = []
        _log(f"control run failed: {exc.__class__.__name__}")
    try:
        imported = backfill_missing_file_evidence(db)
    except Exception as exc:
        db.rollback()
        imported = []
        _log(f"evidence backfill failed: {exc.__class__.__name__}")
    try:
        surveillance = run_live_surveillance(db)
    except Exception as exc:
        db.rollback()
        surveillance = {"error": exc.__class__.__name__}
        _log(f"surveillance scan failed: {exc.__class__.__name__}")
    try:
        aml = run_live_aml(db)
    except Exception as exc:
        db.rollback()
        aml = {"error": exc.__class__.__name__}
        _log(f"aml scan failed: {exc.__class__.__name__}")
    try:
        research = process_pending_research_jobs(db, settings.scheduled_research_job_limit)
    except Exception as exc:
        db.rollback()
        research = {"error": exc.__class__.__name__}
        _log(f"research jobs failed: {exc.__class__.__name__}")
    try:
        briefs = build_daily_briefs(db, settings.scheduled_daily_brief_limit)
    except Exception as exc:
        db.rollback()
        briefs = {"error": exc.__class__.__name__}
        _log(f"daily briefs failed: {exc.__class__.__name__}")
    try:
        forecasts = process_pending_forecast_jobs(db, settings.scheduled_forecast_job_limit)
    except Exception as exc:
        db.rollback()
        forecasts = {"error": exc.__class__.__name__}
        _log(f"forecast jobs failed: {exc.__class__.__name__}")
    statuses = ",".join(f"{item['control_id']}={item['status']}" for item in results)
    _log(
        f"refresh={refresh} references={references} controls={statuses or 'none'} "
        f"imported={imported} surveillance={surveillance} aml={aml} research={research} "
        f"briefs={briefs} forecasts={forecasts}"
    )


def start_scheduled_jobs() -> Callable[[], None]:
    stop = threading.Event()

    def loop() -> None:
        if stop.wait(20):
            return
        while not stop.is_set():
            try:
                run_scheduled_cycle()
            except Exception as exc:
                _log(f"cycle failed: {exc.__class__.__name__}")
            if stop.wait(settings.scheduled_job_interval_hours * 3600):
                return

    threading.Thread(target=loop, name="scheduled-controls", daemon=True).start()
    return stop.set
